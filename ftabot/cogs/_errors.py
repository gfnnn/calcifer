"""One place that deals with a command or button that crashed.

discord.py's default is to write the traceback to stderr and leave the person
who ran it looking at Discord's bare "The application did not respond". Here
the failure is logged with what was being run (never who ran it: the log is
not the database) and answered with a short private note.
"""

from __future__ import annotations

import logging

import discord

log = logging.getLogger("ftabot.commands")

FAILED = (
    "Something went wrong on my side and it has been logged. "
    "Try again in a moment, and tell an officer if it keeps happening."
)


async def report_failure(
    interaction: discord.Interaction, what: str, error: BaseException
) -> None:
    """Log ``error`` against ``what`` and tell the caller, privately."""
    log.error("%s failed: %s", what, error, exc_info=error)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(FAILED, ephemeral=True)
        else:
            await interaction.response.send_message(FAILED, ephemeral=True)
    except discord.HTTPException:
        # The interaction itself has expired; the log line above is the record.
        pass
