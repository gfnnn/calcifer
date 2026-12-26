"""Calcifer is a one-server bot: its database is one guild's data.

Officer checks trust "Manage Server", which anyone holds in a server of their
own. So an interaction is only served in the home server: the configured
``DISCORD_GUILD_ID``, or, with none configured, the single server the bot is in.
"""

from __future__ import annotations

from types import SimpleNamespace

from ftabot.bot import FtaBot
from ftabot.cogs import _persistent
from ftabot.cogs._guards import in_home_guild
from ftabot.config import Config

from .test_cogs import _Interaction

HOME, ELSEWHERE = 111, 222


def _it(guild_id, *, config, guilds=(HOME,)):
    it = _Interaction()
    it.guild_id = guild_id
    it.client = SimpleNamespace(config=config, guilds=[object() for _ in guilds])
    return it


def test_the_configured_server_is_home_and_nowhere_else_is():
    cfg = Config(discord_guild_id=HOME)
    assert in_home_guild(_it(HOME, config=cfg), cfg) is True
    assert in_home_guild(_it(ELSEWHERE, config=cfg), cfg) is False
    assert in_home_guild(_it(None, config=cfg), cfg) is False  # a DM


def test_without_a_configured_server_only_a_single_server_bot_is_home():
    cfg = Config(discord_guild_id=None)
    assert in_home_guild(_it(ELSEWHERE, config=cfg, guilds=(ELSEWHERE,)), cfg) is True
    assert in_home_guild(_it(ELSEWHERE, config=cfg, guilds=(HOME, ELSEWHERE)), cfg) is False


async def test_slash_commands_are_refused_outside_the_home_server(tmp_path):
    cfg = Config(discord_guild_id=HOME, database_path=str(tmp_path / "b.db"))
    bot = FtaBot(cfg)
    try:
        inside, outside = _it(HOME, config=cfg), _it(ELSEWHERE, config=cfg)
        assert await bot.tree.interaction_check(inside) is True
        assert inside.response.sent is False
        assert await bot.tree.interaction_check(outside) is False
        assert outside.response.ephemeral is True
        assert "home server" in outside.response.content
    finally:
        await bot.close()


async def test_buttons_are_refused_outside_the_home_server():
    cfg = Config(discord_guild_id=HOME)
    calls: list = []

    async def _handler(interaction, *args):
        calls.append(args)

    _persistent.HANDLERS[("hometest", "go")] = _handler
    try:
        outside = _it(ELSEWHERE, config=cfg)
        await _persistent.dispatch(outside, "hometest", "go", ["1"])
        assert calls == [] and outside.response.ephemeral is True

        await _persistent.dispatch(_it(HOME, config=cfg), "hometest", "go", ["1"])
        assert calls == [("1",)]
    finally:
        del _persistent.HANDLERS[("hometest", "go")]


async def test_autocomplete_outside_home_is_refused_without_a_reply(tmp_path):
    # An autocomplete interaction cannot be answered with a message, so the
    # refusal there is silent (trying to send one raises inside discord.py).
    import discord

    cfg = Config(discord_guild_id=HOME, database_path=str(tmp_path / "b.db"))
    bot = FtaBot(cfg)
    try:
        typing = _it(ELSEWHERE, config=cfg)
        typing.type = discord.InteractionType.autocomplete
        assert await bot.tree.interaction_check(typing) is False
        assert typing.response.sent is False
    finally:
        await bot.close()
