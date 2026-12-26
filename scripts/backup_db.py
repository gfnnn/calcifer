#!/usr/bin/env python3
"""Take a consistent copy of the SQLite database while the bot is running.

Everything the bot knows lives in one file, so this is the whole backup story.
It uses SQLite's online backup API, which is safe against a live writer (a plain
file copy taken mid-write can be corrupt), then prunes old copies. The work is
`ftabot.backup.backup`; the running bot calls the same function once a day.

Usage:
    python -m scripts.backup_db                        # -> backups/ftabot-<stamp>.db
    python -m scripts.backup_db --dest /data/backups   # choose the folder
    python -m scripts.backup_db --keep 30              # keep the newest 30 (default 14)

With Docker Compose, write into the mounted data folder so the copy lands on
the host, then copy it somewhere else (another machine, cloud storage):
    docker compose exec calcifer python -m scripts.backup_db --dest /data/backups
"""

from __future__ import annotations

import argparse

from ftabot.backup import backup
from ftabot.config import Config

__all__ = ["backup", "main"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Back up the bot's SQLite database.")
    parser.add_argument("--dest", default="backups", help="Folder to write the copy to")
    parser.add_argument("--keep", type=int, default=14, help="How many copies to keep")
    args = parser.parse_args()
    target = backup(Config.from_env().database_path, args.dest, keep=args.keep)
    print(f"Backed up to {target} ({target.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":  # pragma: no cover
    main()
