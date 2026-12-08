#!/usr/bin/python3

import unittest
from datetime import datetime
from itertools import chain
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telegram import Chat, ChatMemberUpdated, Message, Update, User
from telegram.ext import Application, CommandHandler, ConversationHandler

from src.access import ADMIN_COMMANDS, USER_COMMANDS, AccessWatch
from src.bot import Bot
from src.faults import FaultKind
from test_conversation import in_group, message, press
from test_interaction import FakeFaults, FakeSend, fake_account_for

# The Beheerder, a Gebruiker of the fake user list (anna), and a Bezoeker
BEHEERDER, GEBRUIKER, BEZOEKER = 99, 555, 777


class AccessWatchTest(unittest.IsolatedAsyncioTestCase):
    """ The admin messages about a Bezoeker who uses the bot, an admin command without the right to it, and an
    unknown command """

    def setUp(self):
        self.telegram = MagicMock(send_admin_message=AsyncMock())
        self.faults = FakeFaults()
        self.access = AccessWatch([BEHEERDER], fake_account_for, self.telegram, self.faults)

    async def watch(self, update: Update) -> list[tuple[str, str]]:
        """ The admin messages after this update: the text and what it is about """
        await self.access.watch(update, MagicMock())
        return [call.args for call in self.telegram.send_admin_message.await_args_list]

    async def test_a_command_of_a_bezoeker(self):
        [(text, about)] = await self.watch(message("/start", BEZOEKER, "Sanne"))

        self.assertEqual(text, "*ℹ️ Bezoeker used the bot ℹ️*\nInput: command /start\nUsername: Sanne\nUser ID: 777")
        self.assertEqual(about, "Bezoeker used the bot: command /start")

    async def test_a_button_of_a_bezoeker(self):
        [(text, about)] = await self.watch(press("movie_request", BEZOEKER, "Sanne"))

        self.assertIn("\nInput: button 'movie_request'\n", text)
        self.assertEqual(about, "Bezoeker used the bot: button 'movie_request'")

    async def test_text_of_a_bezoeker_is_never_in_the_message(self):
        # It may be a password
        [(text, about)] = await self.watch(message("hunter2", BEZOEKER, "Sanne"))

        self.assertIn("\nInput: text\n", text)
        self.assertNotIn("hunter2", text + about)

    async def test_a_message_without_text_of_a_bezoeker(self):
        user = User(BEZOEKER, "Sanne", is_bot=False)
        update = Update(1, message=Message(1, datetime.now(), Chat(BEZOEKER, Chat.PRIVATE), from_user=user,
                                           sticker=MagicMock()))

        [(text, _)] = await self.watch(update)

        self.assertIn("\nInput: a message without text\n", text)

    async def test_an_unknown_command_of_a_bezoeker_is_only_a_bezoeker_who_used_the_bot(self):
        [(text, _)] = await self.watch(message("/foo secret words", BEZOEKER, "Sanne"))

        self.assertIn("Bezoeker used the bot", text)
        self.assertIn("\nInput: command /foo\n", text)
        self.assertNotIn("secret", text)

    async def test_every_gebruikersactie_of_a_bezoeker_gets_a_message(self):
        await self.watch(message("/start", BEZOEKER, "Sanne"))
        sent = await self.watch(message("/help", BEZOEKER, "Sanne"))

        self.assertEqual(len(sent), 2)

    async def test_an_admin_command_of_a_gebruiker(self):
        for command in sorted(ADMIN_COMMANDS):
            with self.subTest(command=command):
                self.telegram.send_admin_message.reset_mock()

                [(text, about)] = await self.watch(message(f"{command} wouter", GEBRUIKER, "Anna"))

                self.assertEqual(text, f"*⚠️ Admin command without permission ⚠️*\nCommand: {command}\n"
                                       "Gebruiker: anna\nUsername: Anna\nUser ID: 555")
                self.assertEqual(about, f"admin command without permission: {command}")

    async def test_an_admin_command_of_a_bezoeker_is_one_message_that_says_so(self):
        [(text, about)] = await self.watch(message("/log wouter", BEZOEKER, "Sanne"))

        self.assertEqual(text, "*⚠️ Admin command without permission ⚠️*\nCommand: /log\n"
                               "Gebruiker: none (Bezoeker)\nUsername: Sanne\nUser ID: 777")
        self.assertEqual(about, "admin command without permission: /log")

    async def test_an_admin_command_in_capitals_or_with_the_name_of_the_bot(self):
        # CommandHandler takes both too
        for text in ("/LOG wouter", "/log@plex_bot wouter"):
            with self.subTest(text=text):
                self.telegram.send_admin_message.reset_mock()

                [(sent, _)] = await self.watch(message(text, GEBRUIKER, "Anna"))

                self.assertIn("\nCommand: /log\n", sent)

    async def test_an_unknown_command_of_a_gebruiker(self):
        [(text, about)] = await self.watch(message("/foo secret words", GEBRUIKER, "Anna"))

        self.assertEqual(text, "*ℹ️ Unknown command ℹ️*\nCommand: /foo\nGebruiker: anna\nUsername: Anna\nUser ID: 555")
        self.assertEqual(about, "unknown command: /foo")

    async def test_what_a_gebruiker_may_do_gets_no_message(self):
        updates = [message(command, GEBRUIKER, "Anna") for command in sorted(USER_COMMANDS)]
        updates += [message("dune part two", GEBRUIKER, "Anna"), press("movie_request", GEBRUIKER, "Anna")]
        for update in updates:
            await self.watch(update)

        self.telegram.send_admin_message.assert_not_awaited()

    async def test_the_beheerder_never_gets_a_message_about_themself(self):
        # Also not about /log in a group, which the bot ignores, or when the Beheerder is not in the user list
        for update in (message("/log wouter", BEHEERDER), in_group("/log wouter", BEHEERDER),
                       message("/foo", BEHEERDER), message("/start", BEHEERDER), press("movie_request", BEHEERDER)):
            await self.watch(update)

        self.telegram.send_admin_message.assert_not_awaited()

    async def test_a_command_for_another_bot_gets_no_message(self):
        sent = await self.watch(in_group("/log@other_bot wouter", GEBRUIKER, "Anna"))
        sent += await self.watch(in_group("/start@other_bot", BEZOEKER, "Sanne"))

        self.assertEqual(sent, [])

    async def test_an_update_that_is_no_gebruikersactie_gets_no_message(self):
        # A Bezoeker who blocks the bot: an update with a user, but no message and no button
        user = User(BEZOEKER, "Sanne", is_bot=False)
        blocked = ChatMemberUpdated(Chat(BEZOEKER, Chat.PRIVATE), user, datetime.now(), MagicMock(), MagicMock())

        sent = await self.watch(Update(1, my_chat_member=blocked))

        self.assertEqual(sent, [])

    async def test_a_fout_goes_to_the_meldfunctie_and_never_to_the_sender(self):
        # The handlers after this one still take the update, so the sender must not get a Foutmelding about it
        self.telegram.send_admin_message.side_effect = ValueError("boom")

        await self.access.watch(message("/log", GEBRUIKER, "Anna"), MagicMock())

        [report] = self.faults.reports
        self.assertEqual(report.fault.kind, FaultKind.BUG)
        self.assertFalse(report.user_told)
        self.assertIsInstance(report.fault.__cause__, ValueError)


class RegisteredTest(unittest.TestCase):
    """ The bot registers the watch in front of its other handlers, and the watch knows every command of the bot """

    def bot(self, mode: str) -> Bot:
        bot = Bot.__new__(Bot)
        for name in ("start", "help", "message", "account", "movie", "serie", "subscribe", "maintenance", "privacy",
                     "function"):
            setattr(bot, name, MagicMock())
        bot.mode = mode
        bot.allowed_users = [BEHEERDER]
        bot.account_for = fake_account_for
        bot.application = Application.builder().token("123:ABC").build()
        bot.faults = FakeFaults()
        bot.telegram = SimpleNamespace(send=FakeSend())
        bot.log_command = MagicMock(handlers=MagicMock(return_value=[CommandHandler("log", AsyncMock())]))
        bot._register_handlers()
        return bot

    def commands(self, bot: Bot) -> set[str]:
        """ Every command that a handler of the bot takes, with its slash """
        handlers = []
        for handler in bot.application.handlers[0]:
            if isinstance(handler, ConversationHandler):
                handlers += [*handler.entry_points, *chain.from_iterable(handler.states.values()), *handler.fallbacks]
            else:
                handlers.append(handler)
        return {f"/{command}" for handler in handlers if isinstance(handler, CommandHandler)
                for command in handler.commands}

    def test_the_watch_sees_every_update_before_the_other_handlers(self):
        bot = self.bot("normal")

        # A group of its own: of the handlers in one group, only the first that takes the update gets it
        [handler] = bot.application.handlers[-1]
        self.assertEqual(handler.callback, bot.access.watch)
        self.assertTrue(handler.check_update(message("/start")))
        self.assertTrue(handler.check_update(press("movie_request")))

    def test_the_watch_knows_every_command_of_the_bot(self):
        for mode in ("normal", "maintenance"):
            with self.subTest(mode=mode):
                self.assertEqual(self.commands(self.bot(mode)), USER_COMMANDS | ADMIN_COMMANDS)


if __name__ == "__main__":
    unittest.main()
