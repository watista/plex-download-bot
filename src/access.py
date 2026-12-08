#!/usr/bin/python3

""" The watch on who uses the bot: an admin message about every Gebruikersactie of a Bezoeker, about an admin command
of someone who is not the Beheerder, and about an unknown command of a Gebruiker.

The sender never notices: the watch only tells the Beheerder, and the other handlers take the update as always.
"""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from telegram import Update, User
from telegram.ext import BaseHandler, CallbackContext, TypeHandler, filters

from src.faults import as_fault

if TYPE_CHECKING:
    from src.faults import FaultReporter
    from src.telegram_out import TelegramOut


# The commands of the bot for everyone, and those for the Beheerder only. A test holds them against the handlers.
USER_COMMANDS = frozenset({"/start", "/stop", "/help", "/privacy", "/aanmelden_serie", "/afmelden_serie",
                           "/aanmelden_updates", "/afmelden_updates"})
ADMIN_COMMANDS = frozenset({"/log", "/message", "/message_all", "/add_movie"})


class AccessWatch:
    """ Tells the Beheerder who uses the bot without being a Gebruiker, or a command without the right to it.

    admins are the user IDs of the Beheerder, who never gets a message about themself. account_for gives the account
    name of a user ID, None for a Bezoeker. telegram sends the admin messages, and faults, the meldfunctie, gets a Fout
    in the watch.
    """

    def __init__(self, admins: list[int], account_for: Callable[[int], Awaitable[str | None]],
                 telegram: "TelegramOut", faults: "FaultReporter"):
        self._admins = frozenset(admins)
        self._account_for = account_for
        self._telegram = telegram
        self._faults = faults

    def handlers(self) -> list[BaseHandler]:
        """ The handler of the watch, which takes every update: register it in a group of its own, in front of the
        other handlers, so they still get the update """
        return [TypeHandler(Update, self.watch)]

    async def watch(self, update: Update, context: CallbackContext) -> None:
        """ Sends the admin message that this update is due, if any.

        A Fout only goes to the meldfunctie. The wrapper of a handler would send the sender a Foutmelding, about an
        update that the other handlers go on to answer.
        """
        try:
            await self._watch(update)
        except Exception as error:
            await self._faults.report(as_fault(error, "The watch on who uses the bot failed"),
                                      continued="handled the update without the watch")

    async def _watch(self, update: Update) -> None:
        user = update.effective_user
        # Only a Gebruikersactie counts: not an update like a user who blocks the bot
        if user is None or user.id in self._admins or not (update.callback_query or update.effective_message):
            return
        command = _command(update)
        if command == "":
            return
        account = await self._account_for(user.id)

        if command in ADMIN_COMMANDS:
            await self._telegram.send_admin_message(
                f"*⚠️ Admin command without permission ⚠️*\nCommand: {command}\n"
                f"Gebruiker: {account or 'none (Bezoeker)'}\n{_who(user)}",
                f"admin command without permission: {command}")
        elif account is None:
            what = _input(update, command)
            await self._telegram.send_admin_message(f"*ℹ️ Bezoeker used the bot ℹ️*\nInput: {what}\n{_who(user)}",
                                                    f"Bezoeker used the bot: {what}")
        elif command is not None and command not in USER_COMMANDS:
            await self._telegram.send_admin_message(
                f"*ℹ️ Unknown command ℹ️*\nCommand: {command}\nGebruiker: {account}\n{_who(user)}",
                f"unknown command: {command}")


def _command(update: Update) -> str | None:
    """ The command of an update as a handler matches it: in lower case, without the name of the bot and without its
    arguments. None when the update is no command, and empty for a command for another bot. """
    message = update.effective_message
    if update.callback_query or not (message and message.text and filters.COMMAND.check_update(update)):
        return None
    command, _, bot_name = message.text.split()[0].lower().partition("@")
    if bot_name and bot_name != message.get_bot().username.lower():
        return ""
    return command


def _input(update: Update, command: str | None) -> str:
    """ What a Bezoeker sent. Never the text: it may be a password. """
    if update.callback_query:
        return f"button '{update.callback_query.data}'"
    if command:
        return f"command {command}"
    return "text" if update.effective_message.text else "a message without text"


def _who(user: User) -> str:
    """ The Telegram name and user ID of the sender, as the other admin messages give them """
    return f"Username: {user.first_name}\nUser ID: {user.id}"
