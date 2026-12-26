"""Consistent copies of the SQLite database, taken while the bot is running.

Everything the bot knows lives in one file, and some of it cannot be rebuilt
from the APIs: Discord links, officer notes, main/alt flags, the journey log.
``backup`` copies the file with SQLite's online backup API, which is safe
against a live writer (a plain file copy taken mid-write can be corrupt), then
prunes old copies.

``serve.py`` runs it once a day (``_backup_loop``), so every host gets backups
without a cron job; ``scripts/backup_db.py`` is the same function on the
command line. The copies sit next to the database, on the same disk: they
protect against a bad sync, a mistaken command or a corrupt file, not against
losing the disk. Copy them off the machine for that (see docs/deploy.md).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_PREFIX = "ftabot-"
_STAMP = "%Y%m%d-%H%M%S"

# How many daily copies the in-process backup keeps (two weeks).
KEEP = 14


def backup_dir(database_path: str) -> str:
    """Where the in-process backup writes: ``backups/`` next to the database."""
    return str(Path(database_path).parent / "backups")


def backup(source: str, dest_dir: str, *, keep: int = KEEP, now: datetime | None = None) -> Path:
    """Copy ``source`` into ``dest_dir`` and prune to the newest ``keep`` copies.

    Returns the path of the new backup. Raises ``FileNotFoundError`` when the
    source database does not exist (rather than backing up an empty new file).
    """
    if not Path(source).is_file():
        raise FileNotFoundError(f"no database at {source}")
    folder = Path(dest_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).strftime(_STAMP)
    target = folder / f"{_PREFIX}{stamp}.db"

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    # Names sort chronologically, so the oldest copies are the first ones.
    copies = sorted(folder.glob(f"{_PREFIX}*.db"))
    for old in copies[: max(0, len(copies) - max(1, keep))]:
        old.unlink()
    return target


def backup_due(dest_dir: str, now: datetime | None = None) -> bool:
    """True when ``dest_dir`` holds no backup stamped today (UTC).

    The day is read from the newest copy's name, so the answer survives a
    restart: a crash loop cannot churn out copies and prune the good ones away,
    and a host that also runs the nightly cron backup is not backed up twice.
    """
    today = (now or datetime.now(timezone.utc)).strftime("%Y%m%d")
    copies = sorted(Path(dest_dir).glob(f"{_PREFIX}*.db"))
    return not copies or copies[-1].name[len(_PREFIX):len(_PREFIX) + 8] != today
