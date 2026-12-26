"""Finding the character a command names.

Most of the guild is not on the guild's own realm, so a name alone is looked
up across every realm: one match is the answer, and only a name that two
characters share needs the caller to say which realm. A command that gives a
realm still looks there and nowhere else.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import Config
    from ..db import Database
    from ..models import Member


async def find_character(
    db: "Database",
    config: "Config",
    name: str,
    realm: str | None = None,
    *,
    prefer: Callable[["Member"], bool] | None = None,
) -> tuple["Member | None", str | None]:
    """The roster character called ``name``, or ``(None, why_not)``.

    ``prefer`` breaks a tie between namesakes when exactly one of them passes
    it (the commands about the raid team prefer the one on the team).
    """
    if realm:
        member = await db.get_member(name, realm, config.guild_region)
        if member is None or member.id is None:
            return None, f"No member named **{name}** on **{realm}**."
        return member, None

    matches = [
        m for m in await db.members_named(name, config.guild_region) if m.id is not None
    ]
    if prefer is not None and len(matches) > 1:
        preferred = [m for m in matches if prefer(m)]
        if len(preferred) == 1:
            matches = preferred
    if not matches:
        return None, f"No member named **{name}**."
    if len(matches) > 1:
        realms = ", ".join(f"`{m.realm_slug}`" for m in matches)
        return None, (
            f"More than one character is called **{name}** (on {realms}). "
            "Add the `realm` option to say which one."
        )
    return matches[0], None
