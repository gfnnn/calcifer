"""Discord bot entry point.

Run with:  python -m ftabot.bot
Requires DISCORD_TOKEN to be set (see .env.example).
"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from .cogs._errors import report_failure
from .cogs._guards import in_home_guild, require_home_guild
from .config import Config
from .db import Database

log = logging.getLogger("ftabot")


class HomeGuildTree(app_commands.CommandTree):
    """The command tree, serving slash commands in the home server only.

    The officer gates trust *Manage Server*, which anyone holds in a server of
    their own, so every command is refused anywhere but home (see
    ``_guards.in_home_guild``).
    """

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        config = self.client.config
        if getattr(interaction, "type", None) is discord.InteractionType.autocomplete:
            # Autocomplete cannot be answered with a message: refuse silently.
            return in_home_guild(interaction, config)
        return await require_home_guild(interaction, config)

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        """A command raised: log it and tell the caller (see ``_errors``)."""
        if isinstance(error, app_commands.CheckFailure):
            return  # a gate said no and has already replied
        command = getattr(interaction.command, "qualified_name", None)
        await report_failure(
            interaction,
            f"/{command}" if command else "a command",
            getattr(error, "original", error),
        )


class FtaBot(commands.Bot):
    """The guild-database bot. Holds the shared Config and Database."""

    def __init__(self, config: Config):
        intents = discord.Intents.default()
        # Slash commands need no privileged intent. The onboarding journey needs
        # one: Server Members (joins, leaves, role changes), requested only when
        # JOURNEY_ENABLED is on. Message Content is never requested.
        intents.members = config.journey_enabled
        super().__init__(
            command_prefix="!fta ", intents=intents, tree_cls=HomeGuildTree
        )
        self.config = config
        self.db = Database(config.database_path)

    async def setup_hook(self) -> None:
        await self.db.connect()

        # The journey listeners are not commands, so they load before (and
        # regardless of) the command switch below.
        if self.config.journey_enabled:
            from .cogs import _persistent
            from .cogs.journey import JourneyCog

            await self.add_cog(JourneyCog(self))
            # Re-arm every button already sitting in a channel (restart-proof).
            _persistent.register(self)

        if not self.config.bot_commands_enabled:
            # Commands disabled (e.g. on production): don't load the command cogs
            # and push an empty tree so any previously registered commands are
            # removed from Discord. The bot still logs in and runs presence/feeds.
            if self.config.discord_guild_id:
                guild = discord.Object(id=self.config.discord_guild_id)
                self.tree.clear_commands(guild=guild)
                await self.tree.sync(guild=guild)
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            log.warning("Bot commands are disabled; cleared registered commands")
            return

        # Load cogs.
        from .cogs.admin import AdminCog
        from .cogs.alerts import AlertsCog
        from .cogs.boards import BoardsCog
        from .cogs.feeds import FeedsCog
        from .cogs.members import MembersCog
        from .cogs.pages import PagesCog
        from .cogs.posting import PostingCog
        from .cogs.recruit import RecruitCog
        from .cogs.reports import ReportsCog
        from .cogs.scores import ScoresCog

        await self.add_cog(MembersCog(self))
        await self.add_cog(AdminCog(self))
        await self.add_cog(ReportsCog(self))
        await self.add_cog(RecruitCog(self))
        await self.add_cog(FeedsCog(self))
        await self.add_cog(BoardsCog(self))
        await self.add_cog(PagesCog(self))
        await self.add_cog(PostingCog(self))
        await self.add_cog(ScoresCog(self))
        await self.add_cog(AlertsCog(self))
        if self.config.storefront_invites_enabled:
            from .cogs.invites import InvitesCog

            await self.add_cog(InvitesCog(self))

        # Sync slash commands. Scoping to a guild makes them appear instantly.
        if self.config.discord_guild_id:
            guild = discord.Object(id=self.config.discord_guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Slash commands synced to guild %s", self.config.discord_guild_id)
        else:
            await self.tree.sync()
            log.info("Slash commands synced globally (may take up to 1h to appear)")
            log.warning(
                "DISCORD_GUILD_ID is not set: commands are registered globally. "
                "They are served while the bot is in exactly one server; set "
                "DISCORD_GUILD_ID to pin its home server."
            )

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s members in DB)", self.user, await self.db.count())
        # Calcifer tends the hearth (the guild's Discord) in the GM's name.
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching, name="the hearth of From the Ashes"
            )
        )

    async def close(self) -> None:
        await self.db.close()
        await super().close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    if not config.discord_token:
        raise SystemExit(
            "DISCORD_TOKEN is not set. Copy .env.example to .env and fill it in."
        )
    bot = FtaBot(config)
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":  # pragma: no cover
    main()
