#!/usr/bin/python3

import html
import re
import asyncio
from pathlib import Path
from telegram.error import BadRequest, RetryAfter

from src.log import get_logger
from src.telegram_out import image_not_fetched


log = get_logger(__name__)

class Functions:
    """ Helpers of the commands, like the answers of the bot in a Gesprek. The text of an answer never gets into a
    log line, as it can hold what someone typed. """

    # Send standard text message
    async def send_message(self, text: str, update, context, reply_markup=None, parse_mode='MarkdownV2', regular=True) -> None:

        # Check if the user_id is regular or special
        chat_id = update.effective_chat.id if regular else update

        # Split all words on spaces
        words = text.split(' ')
        messages = []
        current_chunk = ""

        # Loop through all words to create chunks
        for word in words:
            if len(current_chunk) + len(word) + 1 > 1024:
                messages.append(current_chunk)
                # Start a new chunk
                current_chunk = word
            else:
                # Append word to current chunk
                current_chunk += (" " if current_chunk else "") + word

        # Add last chunk if not empty
        if current_chunk:
            messages.append(current_chunk)

        for message in messages:
            while True:
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=self.escape_markdown(message, parse_mode),
                        parse_mode=parse_mode,
                        reply_markup=reply_markup,
                        disable_web_page_preview=True
                    )
                    break
                except RetryAfter as e:
                    await asyncio.sleep(e.retry_after)
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=self.escape_markdown(message, parse_mode),
                        parse_mode=parse_mode,
                        reply_markup=reply_markup,
                        disable_web_page_preview=True
                    )


    # Send message with GIF
    async def send_gif(self, caption: str, animation, update, context, reply_markup=None, parse_mode='MarkdownV2') -> None:
        try:
            await context.bot.send_animation(
                chat_id=update.effective_chat.id,
                caption=self.escape_markdown(caption, parse_mode)[:1024],
                animation=animation,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
            await context.bot.send_animation(
                chat_id=update.effective_chat.id,
                caption=self.escape_markdown(caption, parse_mode)[:1024],
                animation=animation,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )


    # Send message with image
    async def send_image(self, caption: str, photo, update, context, reply_markup=None, parse_mode='MarkdownV2') -> None:
        """ Telegram fetches the image at a url itself. When it cannot, like a poster that is gone, the caption goes
        out as a message without the image, so the Gesprek goes on. """

        async def send() -> None:
            await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                caption=self.escape_markdown(caption, parse_mode)[:1024],
                photo=photo,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )

        try:
            try:
                await send()
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after)
                await send()
        except BadRequest as e:
            if not image_not_fetched(e):
                raise
            log.warning("Telegram could not fetch the image of a message: sent it without the image",
                        event="image_not_fetched", url=str(photo), reason=e.message, exc_type="BadRequest")
            await self.send_message(caption, update, context, reply_markup, parse_mode)


    # Escape reserverd characters for Markdown V2
    def escape_markdown(self, text: str, parse_mode: str) -> str:
        if parse_mode == "MarkdownV2":
            special_chars = r'\[\]()~`>#+-=|{}.!'
            return re.sub(f"([{re.escape(special_chars)}])", r"\\\1", text)
        else:
            return text

    @staticmethod
    def format_admin_broadcast_html(text: str) -> str:
        """
        For /message and /message_all: paired _segments_ become HTML italic.
        Segments cannot contain underscores or newlines (same practical rule as Telegram Markdown).
        Everything else is HTML-escaped so snake_case and < > & stay safe/literal.
        """
        if not text:
            return ""
        pattern = re.compile(r"_([^_\n]+)_")
        out: list[str] = []
        pos = 0
        for m in pattern.finditer(text):
            out.append(html.escape(text[pos : m.start()]))
            out.append("<i>")
            out.append(html.escape(m.group(1)))
            out.append("</i>")
            pos = m.end()
        out.append(html.escape(text[pos:]))
        return "".join(out)


    # Sanitize text and remove _ and *
    def sanitize_text(self, text: str) -> str:
        text = str(text)
        return text.replace("*", "").replace("_", "")


    def episodes_present_in_folder(self, media_folder: Path) -> set[str]:
        """
        Returns a set like {"S01E01", "S01E02", "S02E01"}
        """
        ep_re = re.compile(r"(S\d{2}E\d{2})", re.IGNORECASE)
        found = set()

        for p in media_folder.rglob("*"):
            if not p.is_file():
                continue

            m = ep_re.search(p.name)
            if m:
                found.add(m.group(1).upper())

        return found
