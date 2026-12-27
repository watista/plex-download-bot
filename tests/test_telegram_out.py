#!/usr/bin/python3

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs

import httpx
from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import ExtBot

from src.faults import Fault, FaultKind
from src.functions import Functions
from src.interaction import guard_job
from src.log import setup_logging
from src.telegram_out import Delivery, TelegramOut, TelegramRequest, answer_button
from test_conversation import press
from test_interaction import FakeFaults
from test_log import DEBUG, MAIN, SECRETS, LogFolder


ADMIN_CHAT = "-1001234"

# What Telegram answers to the answer of a press that came in too late
TOO_OLD = "Query is too old and response timeout expired or query id is invalid"

# The user list of data.json: user ID to account name
ACCOUNTS = {555: "anna"}


async def fake_account_for(user_id: int) -> str | None:
    """ account_for on a fake user list """
    return ACCOUNTS.get(user_id)


class FakeBot:
    """ The PTB bot as far as the verzendfunctie uses it: records every attempt, and answers like Telegram would.

    answers holds per attempt the exception Telegram answers with, or None when it delivers the message.
    """

    def __init__(self, *answers: Exception | None):
        self.attempts = []
        self._answers = list(answers)

    async def send_message(self, chat_id, text, parse_mode=None, disable_notification=None, reply_markup=None,
                           **kwargs):
        self.attempts.append(SimpleNamespace(chat_id=chat_id, text=text, parse_mode=parse_mode,
                                             silent=disable_notification, markup=reply_markup, edit=None))
        self._answer()

    async def edit_message_text(self, text, chat_id, message_id, parse_mode=None, reply_markup=None, **kwargs):
        self.attempts.append(SimpleNamespace(chat_id=chat_id, text=text, parse_mode=parse_mode, silent=None,
                                             markup=reply_markup, edit=message_id))
        self._answer()

    def _answer(self) -> None:
        answer = self._answers.pop(0) if self._answers else None
        if answer is not None:
            raise answer


class SendTest(LogFolder, unittest.IsolatedAsyncioTestCase):
    """ send: the one way a message of the bot itself goes to Telegram """

    def setUp(self):
        super().setUp()
        setup_logging("dev", "INFO", str(self.folder), False)
        self.enterContext(self.at("2026-11-03T14:05:12+01:00"))

    def telegram(self, *answers: Exception | None) -> TelegramOut:
        self.bot = FakeBot(*answers)
        return TelegramOut(self.bot, ADMIN_CHAT, fake_account_for)

    async def test_secrets_are_masked(self):
        telegram = self.telegram()

        await telegram.send(555, f"token {SECRETS['BOT_TOKEN']} and key {SECRETS['RADARR_API']}", "HTML")

        [attempt] = self.bot.attempts
        self.assertEqual(attempt.text, "token *** and key ***")
        self.assertEqual((attempt.chat_id, attempt.parse_mode, attempt.silent), (555, "HTML", False))

    async def test_a_message_is_cut_at_4096_characters(self):
        telegram = self.telegram()

        await telegram.send(555, "a" * 4096, None)
        await telegram.send(555, "b" * 4097, None)

        self.assertEqual([len(attempt.text) for attempt in self.bot.attempts], [4096, 4096])
        self.assertEqual(self.bot.attempts[1].text, "b" * 4096)

    async def test_the_4096_characters_are_counted_as_telegram_does_in_utf_16(self):
        telegram = self.telegram()

        # An emoji is two characters for Telegram, and is never cut in half
        await telegram.send(555, "a" + "😀" * 2048, None)

        self.assertEqual(self.bot.attempts[0].text, "a" + "😀" * 2047)

    async def test_with_buttons_and_in_place_of_a_message(self):
        telegram = self.telegram()
        buttons = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Earlier", callback_data="earlier")]])

        await telegram.send(555, "<b>page 1</b>", "HTML", markup=buttons)
        await telegram.send(555, "<b>page 2</b>", "HTML", markup=buttons, edit=7)

        sent, edited = self.bot.attempts
        self.assertEqual((sent.text, sent.markup, sent.edit), ("<b>page 1</b>", buttons, None))
        self.assertEqual((edited.chat_id, edited.text, edited.markup, edited.edit), (555, "<b>page 2</b>", buttons, 7))

    async def test_rejected_html_in_place_of_a_message_goes_again_in_its_place(self):
        buttons = InlineKeyboardMarkup([[InlineKeyboardButton("Later ➡️", callback_data="later")]])
        telegram = self.telegram(BadRequest("Can't parse entities: can't find end tag"), None)

        await telegram.send(555, "<b>page 2", "HTML", markup=buttons, edit=7)

        html, plain = self.bot.attempts
        self.assertEqual((plain.parse_mode, plain.markup, plain.edit), (None, buttons, 7))

    async def test_rejected_html_goes_again_as_plain_text_with_a_bug_line(self):
        rejection = "Can't parse entities: unsupported start tag \"x\" at byte offset 0"
        telegram = self.telegram(BadRequest(rejection), None)

        delivery = await telegram.send(ADMIN_CHAT, "🐞 <b>Bug</b> · Radarr &amp; Sonarr <x>", "HTML", silent=True)

        self.assertTrue(delivery.delivered)
        html, plain = self.bot.attempts
        self.assertEqual(html.parse_mode, "HTML")
        self.assertEqual(plain.text, f"⚠️ Telegram rejected the formatting: {rejection}\n\n🐞 Bug · Radarr & Sonarr ")
        self.assertEqual((plain.chat_id, plain.parse_mode, plain.silent), (ADMIN_CHAT, None, True))
        [line] = self.read(MAIN)
        self.assertEqual((line["level"], line["fault"], line["service"]), ("ERROR", "bug", "telegram"))
        self.assertEqual((line["reason"], line["exc_type"]), (rejection, "BadRequest"))
        self.assertIn("exc", line)

    async def test_rejected_markdown_goes_again_without_its_escapes(self):
        telegram = self.telegram(BadRequest("Can't parse entities: character '!' is reserved"), None)

        await telegram.send(ADMIN_CHAT, "✅ *Bot gestart* \\(live\\) om 03\\-11\\-2026!", "MarkdownV2")

        self.assertEqual(self.bot.attempts[1].text.split("\n\n", 1)[1], "✅ *Bot gestart* (live) om 03-11-2026!")

    async def test_when_telegram_also_rejects_the_plain_text_it_stays_with_the_line(self):
        telegram = self.telegram(BadRequest("Can't parse entities: can't find end tag"), BadRequest("Message is too long"))

        delivery = await telegram.send(555, "<b>Goed nieuws", "HTML")

        self.assertFalse(delivery.delivered)
        self.assertEqual(delivery.reason, "Message is too long")
        self.assertEqual(len(self.bot.attempts), 2)
        [line] = self.read(MAIN)
        self.assertEqual((line["level"], line["fault"]), ("ERROR", "bug"))

    async def test_telegram_not_responding_is_a_disruption(self):
        for error in NetworkError("httpx.ConnectError: [Errno -3] Try again"), TimedOut(), RetryAfter(30):
            with self.subTest(error=type(error).__name__):
                telegram = self.telegram(error)

                with self.assertRaises(Fault) as caught:
                    await telegram.send(555, "Goed nieuws", None)

                fault = caught.exception
                self.assertEqual((fault.kind, fault.service), (FaultKind.DISRUPTION, "telegram"))
                self.assertEqual((fault.what, fault.reason), ("Telegram is not responding", str(error)))
                self.assertIs(fault.__cause__, error)

        # The wrapper writes the line of a Fault, not send
        self.assertEqual(self.read(MAIN), [])

    async def test_forbidden_gives_not_delivered_with_the_reason(self):
        telegram = self.telegram(Forbidden("Forbidden: bot was blocked by the user"))

        delivery = await telegram.send(555, "Goed nieuws", None)

        self.assertFalse(delivery.delivered)
        self.assertEqual(delivery.reason, "Forbidden: bot was blocked by the user")
        self.assertEqual(self.read(MAIN), [])

    async def test_another_bad_request_falls_through_without_a_second_attempt(self):
        telegram = self.telegram(BadRequest("Chat not found"))

        with self.assertRaises(BadRequest):
            await telegram.send(555, "<b>Goed nieuws</b>", "HTML")

        self.assertEqual(len(self.bot.attempts), 1)


class SendAdminMessageTest(LogFolder, unittest.IsolatedAsyncioTestCase):
    """ send_admin_message: the other messages to the Beheerder, which keep their content and MarkdownV2 """

    def setUp(self):
        super().setUp()
        setup_logging("dev", "INFO", str(self.folder), False)
        self.enterContext(self.at("2026-11-03T14:30:00+01:00"))

    async def test_an_admin_message_is_escaped_for_markdown_except_its_bold(self):
        bot = FakeBot()

        delivery = await TelegramOut(bot, ADMIN_CHAT, fake_account_for).send_admin_message(
            "*ℹ️ User notified: The film Dune (438631) is online ℹ️*\nUser ID: 555\nGebruiker: anna_b", "user notified")

        self.assertTrue(delivery.delivered)
        [attempt] = bot.attempts
        self.assertEqual((attempt.chat_id, attempt.parse_mode, attempt.silent), (ADMIN_CHAT, "MarkdownV2", False))
        self.assertEqual(attempt.text,
                         "*ℹ️ User notified: The film Dune \\(438631\\) is online ℹ️*\nUser ID: 555\nGebruiker: anna\\_b")

    async def test_an_admin_message_writes_what_it_was_about_but_not_its_text(self):
        await TelegramOut(FakeBot(), ADMIN_CHAT, fake_account_for).send_admin_message(
            "✅ Bot gestart (live) om 03-11-2026 14:30:00.", "bot started")

        [line] = self.read(MAIN)
        self.assertEqual((line["level"], line["event"]), ("INFO", "admin_message_sent"))
        self.assertIn("bot started", line["msg"])
        self.assertNotIn("fault", line)
        self.assertNotIn("gestart", self.raw(MAIN))

    async def test_an_admin_message_that_does_not_arrive_is_a_warning(self):
        bot = FakeBot(Forbidden("Forbidden: bot was kicked from the group chat"))

        delivery = await TelegramOut(bot, ADMIN_CHAT, fake_account_for).send_admin_message("✅ Bot gestart", "bot started")

        self.assertFalse(delivery.delivered)
        [line] = self.read(MAIN)
        self.assertEqual((line["level"], line["reason"]), ("WARNING", "Forbidden: bot was kicked from the group chat"))
        self.assertNotIn("event", line)


class SendUserMessageTest(LogFolder, unittest.IsolatedAsyncioTestCase):
    """ send_user_message: every Gebruikersbericht with a line user_message about its receiver """

    DUNE = {"title": "Dune", "year": 2021, "tmdbId": 438631, "path": "/films/Dune (2021)"}

    def setUp(self):
        super().setUp()
        setup_logging("dev", "INFO", str(self.folder), False)
        self.enterContext(self.at("2026-11-03T14:30:00+01:00"))

    async def in_a_run(self, telegram: TelegramOut, user_id, kind: str, text: str, media=None) -> Delivery:
        """ send_user_message in a run of check_notify_list """
        return await self.as_a_run(lambda context: telegram.send_user_message(user_id, kind, text, media))

    @staticmethod
    async def as_a_run(callback):
        """ callback as a run of check_notify_list, a job without user fields of its own """
        guarded = guard_job(callback, FakeFaults())
        return await asyncio.create_task(guarded(SimpleNamespace(job=SimpleNamespace(name="check_notify_list"))))

    async def test_a_user_message_gets_a_line_with_its_receiver_and_the_media(self):
        bot = FakeBot()

        # A user ID as data.json has it
        delivery = await self.in_a_run(TelegramOut(bot, ADMIN_CHAT, fake_account_for), "555", "online",
                                       "Goed nieuws! 🎉 <b>Dune</b> staat nu online op Plęx.", self.DUNE)

        self.assertTrue(delivery.delivered)
        [attempt] = bot.attempts
        self.assertEqual((attempt.chat_id, attempt.parse_mode), (555, "HTML"))
        [line] = self.lines("user_message")
        self.assertEqual(list(line), ["ts", "level", "user_id", "account", "event", "msg", "kind", "media_title",
                                      "media_year", "tmdb_id", "interaction_id", "job", "logger", "src"])
        self.assertEqual((line["level"], line["user_id"], line["account"]), ("INFO", 555, "anna"))
        self.assertEqual((line["event"], line["kind"], line["job"]), ("user_message", "online", "check_notify_list"))
        self.assertEqual((line["media_title"], line["media_year"], line["tmdb_id"]), ("Dune", 2021, 438631))

    async def test_a_user_message_that_does_not_arrive_is_a_warning_with_the_reason(self):
        bot = FakeBot(Forbidden("Forbidden: bot was blocked by the user"))

        delivery = await self.in_a_run(TelegramOut(bot, ADMIN_CHAT, fake_account_for), 555, "broadcast",
                                       "Plex is vanavond even offline")

        self.assertFalse(delivery.delivered)
        [line] = self.lines("user_message")
        self.assertEqual((line["level"], line["event"], line["kind"]), ("WARNING", "user_message", "broadcast"))
        self.assertEqual((line["user_id"], line["account"]), (555, "anna"))
        self.assertEqual(line["reason"], "Forbidden: bot was blocked by the user")
        self.assertNotIn("fault", line)
        # The text of a broadcast is in the line admin_command of the Beheerder already
        self.assertNotIn("offline", self.raw(MAIN))

    async def test_a_receiver_outside_the_user_list_has_no_account(self):
        await self.in_a_run(TelegramOut(FakeBot(), ADMIN_CHAT, fake_account_for), 777, "message", "Hoi")

        [line] = self.lines("user_message")
        self.assertEqual(line["user_id"], 777)
        self.assertFalse({"account", "tg_name"} & line.keys())

    async def test_the_run_counts_the_user_messages_sent_and_not_delivered(self):
        telegram = TelegramOut(FakeBot(None, Forbidden("Forbidden: bot was blocked by the user"), None), ADMIN_CHAT,
                               fake_account_for)

        async def send_three(context) -> None:
            for user_id in (555, 666, 777):
                await telegram.send_user_message(user_id, "online", "Goed nieuws!", self.DUNE)

        await self.as_a_run(send_three)

        [finished] = self.lines("job_finished")
        self.assertEqual((finished["sent"], finished["not_delivered"]), (2, 1))

    async def test_a_fault_of_telegram_counts_as_neither(self):
        telegram = TelegramOut(FakeBot(TimedOut()), ADMIN_CHAT, fake_account_for)

        await self.as_a_run(lambda context: telegram.send_user_message(555, "online", "Goed nieuws!", self.DUNE))

        [finished] = self.lines("job_finished")
        self.assertEqual(finished["outcome"], "stopped")
        self.assertFalse({"sent", "not_delivered"} & finished.keys())


# The token of the bot in the tests of TelegramRequest
TOKEN = "123456:secret-token"

# The message that Telegram gives back for a message it delivered
SENT = {"message_id": 2, "date": 0, "chat": {"id": 555, "type": "private"}, "text": "hunter2"}


def answer(status: int, result=None, description: str | None = None):
    """ What Telegram answers to a request: the result of a successful one, or the description of a failed one """
    if 200 <= status < 300:
        return lambda request: httpx.Response(status, json={"ok": True, "result": result})
    return lambda request: httpx.Response(status, json={"ok": False, "error_code": status, "description": description})


def unreachable(request: httpx.Request) -> httpx.Response:
    """ Telegram cannot be reached at all """
    raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution", request=request)


def pressed(answer: Exception | None = None) -> CallbackQuery:
    """ A press on the button movie_request, whose answer Telegram answers with this exception, if any """
    query = press("movie_request").callback_query
    query.set_bot(MagicMock(answer_callback_query=AsyncMock(side_effect=answer)))
    return query


class AnswerButtonTest(LogFolder, unittest.IsolatedAsyncioTestCase):
    """ answer_button: the answer to a press on a button, which stops the spinner on it """

    def setUp(self):
        super().setUp()
        setup_logging("dev", "INFO", str(self.folder), False)
        self.enterContext(self.at("2026-11-03T14:05:12+01:00"))

    async def test_a_press_is_answered_without_a_line(self):
        query = pressed()

        await answer_button(query)

        query.get_bot().answer_callback_query.assert_awaited_once()
        self.assertEqual(self.read(MAIN), [])

    async def test_a_press_that_came_in_too_late_is_only_a_line(self):
        # The press waited behind an update with a Radarr that did not respond, and Telegram no longer takes the answer
        await answer_button(pressed(BadRequest(TOO_OLD)))

        [line] = self.lines("button_answered_late")
        self.assertEqual(line["msg"], "answered button 'movie_request' too late: Telegram no longer takes the answer")
        self.assertEqual((line["level"], line["button"], line["reason"], line["exc_type"]),
                         ("WARNING", "movie_request", TOO_OLD, "BadRequest"))
        self.assertNotIn("fault", line)
        # The line is of the handler that answers, not of answer_button
        self.assertTrue(line["src"].endswith(" in test_a_press_that_came_in_too_late_is_only_a_line"), line["src"])

    async def test_any_other_bad_request_goes_through_to_the_wrapper(self):
        with self.assertRaises(BadRequest):
            await answer_button(pressed(BadRequest("Chat not found")))

        self.assertEqual(self.read(MAIN), [])


class SendImageTest(LogFolder, unittest.IsolatedAsyncioTestCase):
    """ send_image of Functions: an answer in a Gesprek with an image that Telegram fetches at a url """

    POSTER = "https://artworks.example.com/posters/1.jpg"

    def setUp(self):
        super().setUp()
        setup_logging("dev", "INFO", str(self.folder), False)
        self.enterContext(self.at("2026-11-03T14:05:12+01:00"))
        self.update = SimpleNamespace(effective_chat=SimpleNamespace(id=777))

    def context(self, *outcomes):
        return SimpleNamespace(bot=MagicMock(send_photo=AsyncMock(side_effect=outcomes), send_message=AsyncMock()))

    async def test_an_image_that_telegram_cannot_fetch_goes_out_as_text(self):
        context = self.context(BadRequest("Failed to get http url content"))

        await Functions().send_image("*Optie 6 - Dune (2021)*", self.POSTER, self.update, context)

        # The caption is sent without the image, so the options still count up
        context.bot.send_message.assert_awaited_once()
        self.assertEqual(context.bot.send_message.await_args.kwargs["text"], "*Optie 6 \\- Dune \\(2021\\)*")
        [line] = self.lines("image_not_fetched")
        self.assertEqual((line["level"], line["url"], line["reason"], line["exc_type"]),
                         ("WARNING", self.POSTER, "Failed to get http url content", "BadRequest"))
        self.assertNotIn("fault", line)
        self.assertNotIn("Dune", self.raw(MAIN))

    async def test_any_other_bad_request_goes_through_to_the_wrapper(self):
        context = self.context(BadRequest("Can't parse entities: character '!' is reserved"))

        with self.assertRaises(BadRequest):
            await Functions().send_image("*Dune* (2021)", self.POSTER, self.update, context)

        context.bot.send_message.assert_not_awaited()
        self.assertEqual(self.read(MAIN), [])


class TelegramRequestTest(LogFolder, unittest.IsolatedAsyncioTestCase):
    """ TelegramRequest: the requests of a bot to Telegram, on a fake network, with a fake meldfunctie """

    def setUp(self):
        super().setUp()
        setup_logging("dev", "INFO", str(self.folder), False)
        self.enterContext(self.at("2026-11-03T14:05:12+01:00"))
        self.faults = FakeFaults()

    def bot(self, *answers) -> ExtBot:
        """ A bot whose requests get these answers of Telegram one by one, for messages and for polling alike """
        answers = list(answers)
        transport = httpx.MockTransport(lambda request: answers.pop(0)(request))
        requests = [TelegramRequest(httpx_kwargs={"transport": transport}) for _ in range(2)]
        for request in requests:
            # The meldfunctie is given after the bot is built
            request.faults = self.faults
        return ExtBot(TOKEN, request=requests[0], get_updates_request=requests[1])

    async def test_every_successful_answer_ends_a_disruption_of_telegram_also_one_to_polling(self):
        bot = self.bot(answer(200, SENT), answer(200, []))

        await bot.send_message(555, "hunter2")
        self.assertEqual(self.faults.oks, ["telegram"])
        await bot.get_updates()
        self.assertEqual(self.faults.oks, ["telegram", "telegram"])

    async def test_a_failed_attempt_is_not_counted_here_and_reaches_ptb_as_it_was(self):
        bot = self.bot(answer(502, description="Bad Gateway"), unreachable, answer(400, description="Bad Request: "
                                                                                     "chat not found"))

        with self.assertRaisesRegex(NetworkError, "^Bad Gateway$"):
            await bot.get_updates()
        with self.assertRaisesRegex(NetworkError, "^httpx.ConnectError: "):
            await bot.send_message(555, "hunter2")
        # Telegram did answer, but not with success
        with self.assertRaises(BadRequest):
            await bot.send_message(1, "hunter2")

        self.assertEqual((self.faults.oks, self.faults.reports), ([], []))

    async def test_every_request_but_polling_gets_an_http_call_without_the_text_or_the_token(self):
        setup_logging("dev", "DEBUG", str(self.folder), False)
        bot = self.bot(answer(200, []), answer(200, SENT), answer(502, description="Bad Gateway"), unreachable)

        await bot.get_updates()
        await bot.send_message(555, "hunter2")
        for _ in range(2):
            with self.assertRaises(NetworkError):
                await bot.send_message(555, "hunter2")

        calls = [line for line in self.read(DEBUG) if line.get("event") == "http_call"]
        self.assertEqual([(line["level"], line["service"], line["method"], line["url"], line.get("http_status"),
                           line.get("exc_type")) for line in calls], [
            ("DEBUG", "telegram", "POST", "https://api.telegram.org/bot***/sendMessage", 200, None),
            ("DEBUG", "telegram", "POST", "https://api.telegram.org/bot***/sendMessage", 502, None),
            ("DEBUG", "telegram", "POST", "https://api.telegram.org/bot***/sendMessage", None, "NetworkError"),
        ])
        self.assertRegex(calls[0]["msg"], r"^telegram sendMessage: POST https://api\.telegram\.org/bot\*\*\*/"
                                          r"sendMessage: HTTP 200 in \d+ ms$")
        self.assertRegex(calls[2]["msg"], r": NetworkError: httpx\.ConnectError: \[Errno -3\] Temporary failure "
                                          r"in name resolution in \d+ ms$")
        self.assertIsInstance(calls[0]["duration_ms"], int)
        self.assertFalse({"request", "response"} & calls[0].keys())
        self.assertNotIn("hunter2", self.raw(DEBUG))
        # Without the token, also when it is not one of the secrets of dot-env, which every line has masked
        self.assertNotIn(TOKEN, str(calls))
        self.assertEqual(self.read(MAIN), [])

    async def test_a_fout_in_ending_the_disruption_is_a_bug_and_ptb_still_gets_the_answer(self):
        # PTB would make a NetworkError of it: a Storing of Telegram that no successful answer could end
        error = PermissionError("faults.json")
        self.faults = FakeFaults(ok_error=error)
        bot = self.bot(answer(200, SENT))

        message = await bot.send_message(555, "hunter2")

        self.assertEqual(message.message_id, 2)
        [report] = self.faults.reports
        self.assertEqual((report.fault.kind, report.fault.what, report.continued),
                         (FaultKind.BUG, "Ending the Storing of Telegram failed", "gave PTB the answer of Telegram"))
        self.assertIs(report.fault.__cause__, error)

    async def test_before_the_meldfunctie_is_given_an_answer_only_goes_to_ptb(self):
        request = TelegramRequest(httpx_kwargs={"transport": httpx.MockTransport(answer(200, SENT))})

        message = await ExtBot(TOKEN, request=request).send_message(555, "hunter2")

        self.assertEqual(message.message_id, 2)


class OnNewBotTest(LogFolder, unittest.IsolatedAsyncioTestCase):
    """ TelegramOut.on_new_bot: the verzendfunctie on a new Bot, for the report of a crash """

    async def test_it_sends_on_a_new_bot_that_waits_5_seconds_and_is_closed_after(self):
        setup_logging("dev", "INFO", str(self.folder), False)
        sent = []
        made = []

        def telegram(request: httpx.Request) -> httpx.Response:
            sent.append((request.url.path, parse_qs(request.content.decode())))
            return answer(200, {**SENT, "chat": {"id": -1001234, "type": "group"}})(request)

        def new_request(**timeouts) -> TelegramRequest:
            made.append((timeouts, TelegramRequest(httpx_kwargs={"transport": httpx.MockTransport(telegram)},
                                                   **timeouts)))
            return made[-1][1]

        with patch("src.telegram_out.TelegramRequest", new_request):
            async with TelegramOut.on_new_bot(TOKEN, ADMIN_CHAT, fake_account_for) as send:
                delivery = await send(ADMIN_CHAT, f"🐞 <b>Bug</b> · The bot crashed: {SECRETS['BOT_TOKEN']}", "HTML")

        self.assertTrue(delivery.delivered)
        [(path, fields)] = sent
        self.assertEqual(path, f"/bot{TOKEN}/sendMessage")
        self.assertEqual((fields["chat_id"], fields["text"], fields["parse_mode"]),
                         ([ADMIN_CHAT], ["🐞 <b>Bug</b> · The bot crashed: ***"], ["HTML"]))
        [(timeouts, request)] = made
        self.assertEqual(timeouts, {"connect_timeout": 5, "read_timeout": 5, "write_timeout": 5, "pool_timeout": 5})
        with self.assertRaisesRegex(RuntimeError, "not initialized"):
            await request.do_request(f"https://api.telegram.org/bot{TOKEN}/getMe", "POST")


if __name__ == "__main__":
    unittest.main()
