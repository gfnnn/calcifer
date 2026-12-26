"""An unexpected failure in a command or a button is logged and answered.

Without a handler discord.py only writes the traceback to stderr, and the
person who ran the command sees Discord's bare "The application did not
respond".
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from discord import app_commands

from ftabot.bot import FtaBot
from ftabot.cogs import _persistent
from ftabot.config import Config

from .test_cogs import _Interaction


def _failed(command="member"):
    it = _Interaction()
    it.command = SimpleNamespace(qualified_name=command)
    return it


async def test_a_crashing_command_is_logged_and_answered_privately(tmp_path, caplog):
    bot = FtaBot(Config(database_path=str(tmp_path / "b.db")))
    try:
        it = _failed()
        with caplog.at_level(logging.ERROR, logger="ftabot"):
            await bot.tree.on_error(it, app_commands.AppCommandError("boom"))
        assert it.response.ephemeral is True
        assert "went wrong" in it.response.content
        assert "/member" in caplog.text and "boom" in caplog.text
    finally:
        await bot.close()


async def test_a_crash_after_the_reply_started_uses_a_follow_up(tmp_path):
    bot = FtaBot(Config(database_path=str(tmp_path / "b.db")))
    try:
        it = _failed("sync")
        await it.response.defer()
        await bot.tree.on_error(it, app_commands.AppCommandError("boom"))
        assert it.followup.ephemeral is True and "went wrong" in it.followup.content
    finally:
        await bot.close()


async def test_a_crashing_button_is_logged_and_answered_privately(caplog):
    async def _handler(interaction, *args):
        raise RuntimeError("button boom")

    _persistent.HANDLERS[("errtest", "go")] = _handler
    try:
        it = _Interaction()
        with caplog.at_level(logging.ERROR, logger="ftabot"):
            await _persistent.dispatch(it, "errtest", "go", [])
        assert it.response.ephemeral is True and "went wrong" in it.response.content
        assert "errtest:go" in caplog.text and "button boom" in caplog.text
    finally:
        del _persistent.HANDLERS[("errtest", "go")]


async def test_a_refused_check_is_not_reported_as_a_crash(tmp_path, caplog):
    # A gate that said no has already replied; it is not a failure to log.
    bot = FtaBot(Config(database_path=str(tmp_path / "b.db")))
    try:
        it = _failed()
        with caplog.at_level(logging.ERROR, logger="ftabot"):
            await bot.tree.on_error(it, app_commands.CheckFailure("no"))
        assert it.response.sent is False and caplog.text == ""
    finally:
        await bot.close()


async def test_an_expired_interaction_still_leaves_the_log_line(caplog):
    import discord

    from ftabot.cogs._errors import report_failure

    class _Gone(discord.HTTPException):
        def __init__(self):
            pass

    it = _failed()

    async def _expired(*a, **kw):
        raise _Gone()

    it.response.send_message = _expired
    with caplog.at_level(logging.ERROR, logger="ftabot"):
        await report_failure(it, "/member", RuntimeError("boom"))  # does not raise
    assert "/member failed: boom" in caplog.text
