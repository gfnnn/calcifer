"""The status report: what the running bot knows about itself, sent outbound.

The bot hosts no dashboard and no read API (see ``ingest.py``), and nothing on
the internet can reach it. So when a token is configured, ``serve.py`` pushes
one small JSON document every few minutes to a key-value store in the GM's own
Apify account, and whatever wants to show it reads it from there. Each push
replaces the last one; no history is kept outside our own database.

The report holds **counts and states only**: no character or Discord names, no
ids, no message text, no log text, no settings values that could be secret.
``tests/test_status.py`` guards that, so keep it true when adding a field.
"""

from __future__ import annotations

import logging
import time
from collections import Counter, deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from . import backup as backups
from . import metrics
from .boards.base import board_name
from .runtime_settings import effective_post_gate

if TYPE_CHECKING:
    import aiohttp

    from .config import Config
    from .db import Database

SCHEMA = 1
RECORD_KEY = "status"
API = "https://api.apify.com/v2/key-value-stores"

# Snapshots sent for the trend lines: a month at one sync every six hours.
HISTORY = 120
WARNING_WINDOW = timedelta(hours=24)


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds") if moment else None


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RunLog:
    """When each background loop last finished a pass, and how it went.

    In memory on purpose: after a restart "not run yet" is the truth.
    """

    def __init__(self, clock: Callable[[], datetime] = _now) -> None:
        self._clock = clock
        self._runs: dict[str, dict[str, Any]] = {}

    def _entry(self, name: str) -> dict[str, Any]:
        return self._runs.setdefault(
            name, {"last_ok": None, "last_failure": None, "failures": 0}
        )

    def ok(self, name: str) -> None:
        self._entry(name).update(last_ok=self._clock(), failures=0)

    def failed(self, name: str) -> None:
        entry = self._entry(name)
        entry["last_failure"] = self._clock()
        entry["failures"] += 1

    def get(self, name: str) -> dict[str, Any]:
        entry = self._runs.get(name) or {}
        return {
            "last_ok": _iso(entry.get("last_ok")),
            "last_failure": _iso(entry.get("last_failure")),
            "failures": entry.get("failures", 0),
        }


class WarningTally(logging.Handler):
    """Counts warnings and errors per logger over the last day.

    Keeps the logger's name, the level and the time, never the message: log
    lines can carry character names and upstream URLs.
    """

    def __init__(self, *, keep: int = 2000) -> None:
        super().__init__(level=logging.WARNING)
        self._seen: deque[tuple[float, str, str]] = deque(maxlen=keep)

    def emit(self, record: logging.LogRecord) -> None:
        self._seen.append((record.created, record.name, record.levelname))

    def summary(self, now: datetime) -> list[dict[str, Any]]:
        since = (now - WARNING_WINDOW).timestamp()
        recent = [row for row in self._seen if row[0] >= since]
        counts = Counter((name, level) for _, name, level in recent)
        last = {(name, level): at for at, name, level in recent}
        return [
            {
                "source": name,
                "level": level.lower(),
                "count": count,
                "last_at": _iso(datetime.fromtimestamp(last[(name, level)], timezone.utc)),
            }
            for (name, level), count in counts.most_common()
        ]


# One of each per process: the loops in ``serve.py`` write to them.
RUNS = RunLog()
WARNINGS = WarningTally()
_STARTED = time.time()


def _loops(config: "Config", runs: RunLog) -> list[dict[str, Any]]:
    """Every background job, whether it is on, and its last pass."""
    bot = bool(config.discord_token)
    jobs = (
        ("sync", "Roster sync", config.sync_interval_minutes > 0, config.sync_interval_minutes),
        ("boards", "Board refresh", bot and config.boards_enabled, config.board_refresh_minutes),
        ("scores", "Mythic+ scores", bot and config.scores_enabled, config.score_refresh_minutes),
        ("feeds", "News and alert feeds", bot and config.feeds_enabled, config.feed_poll_minutes),
        ("backup", "Database backup", config.backups_enabled, 24 * 60),
    )
    return [
        {"id": key, "name": name, "on": on, "every_minutes": every, **runs.get(key)}
        for key, name, on, every in jobs
    ]


def _features(config: "Config") -> list[dict[str, Any]]:
    """Optional parts and data sources, by whether they are switched on."""
    switches = (
        ("source", "Raider.IO", True),
        ("source", "WoW Audit", config.wowaudit_enabled),
        ("source", "Blizzard", config.blizzard_enabled),
        ("source", "Warcraft Logs", config.warcraftlogs_enabled),
        ("source", "Raid-Helper", bool(config.raidhelper_webhook_secret)),
        ("feature", "Joining journey", config.journey_enabled),
        ("feature", "Welcome cards", config.journey_cards_enabled),
        ("feature", "Daily nudge", config.journey_nudges_enabled),
        ("feature", "Storefront invites", config.storefront_invites_enabled),
        ("feature", "Milestone alerts", config.milestones_feed_enabled),
        ("feature", "Mythic+ key alerts", config.mplus_feed_enabled),
    )
    return [{"kind": kind, "name": name, "on": on} for kind, name, on in switches]


def _files(database_path: str) -> dict[str, Any]:
    """Database size (with its WAL files) and the state of the daily copies."""
    size = sum(
        path.stat().st_size
        for path in (Path(database_path + suffix) for suffix in ("", "-wal", "-shm"))
        if path.is_file()
    )
    copies = sorted(
        Path(backups.backup_dir(database_path)).glob("*.db"), key=lambda p: p.stat().st_mtime
    )
    newest = copies[-1].stat() if copies else None
    return {
        "database_bytes": size,
        "backups": len(copies),
        "last_backup_at": (
            _iso(datetime.fromtimestamp(newest.st_mtime, timezone.utc)) if newest else None
        ),
        "last_backup_bytes": newest.st_size if newest else None,
    }


async def _guild(db: "Database", config: "Config", now: datetime) -> dict[str, Any]:
    members = await db.all_members()
    history = await db.snapshots(limit=HISTORY)  # newest first
    latest = history[0] if history else {}
    ilvls = [m.item_level for m in members if m.item_level is not None]
    window = config.activity_window_days
    return {
        "members": len(members),
        "active": sum(1 for m in members if metrics.is_active(m, window_days=window, now=now)),
        "active_window_days": window,
        "with_gear_data": len(ilvls),
        "avg_item_level": round(sum(ilvls) / len(ilvls), 1) if ilvls else None,
        "health_score": latest.get("health_score"),
        "last_sync_at": latest.get("taken_at"),
        "roles": metrics.role_counts(members),
        "classes": metrics.class_counts(members),
        "history": [
            {
                "at": row["taken_at"],
                "members": row["member_count"],
                "active": row["active_count"],
                "avg_item_level": row["avg_item_level"],
                "health_score": row["health_score"],
            }
            for row in reversed(history)
        ],
    }


async def _journey(db: "Database", config: "Config", now: datetime) -> dict[str, Any] | None:
    """The front door in numbers, or ``None`` while the journey is off."""
    if not config.journey_enabled:
        return None
    from .journey import front_door, nudge_for

    door = front_door(
        await db.journey_events(), now, labels={}, rank_roles=config.journey_rank_roles
    )
    waiting = await nudge_for(db, config, now)
    return {
        "windows": [
            {
                "days": w.days,
                "joins": w.joins,
                "leavers": w.leavers,
                "greeted": w.greeted.done,
                "greet_due": w.greeted.of,
                "placed": w.placed.done,
                "place_due": w.placed.of,
            }
            for w in door.windows
        ],
        "waiting": {
            "greeting": len(waiting.not_greeted),
            "placing": len(waiting.not_placed),
            "check_in": len(waiting.check_in),
        },
    }


async def collect(
    db: "Database",
    config: "Config",
    *,
    bot=None,
    runs: RunLog = RUNS,
    warnings: WarningTally = WARNINGS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the report. Reads only: the database, the disk and this process."""
    now = now or _now()
    gate = await effective_post_gate(db, config)
    latency = bot.latency if bot is not None else None  # seconds; nan before a heartbeat
    return {
        "schema": SCHEMA,
        "generated_at": _iso(now),
        "every_minutes": config.status_push_minutes,
        "started_at": _iso(datetime.fromtimestamp(_STARTED, timezone.utc)),
        "version": config.version,
        "discord": {
            "ready": bool(bot is not None and bot.is_ready() and not bot.is_closed()),
            "latency_ms": (
                round(latency * 1000) if latency is not None and latency == latency else None
            ),
        },
        "posting": {
            "mode": gate.mode.value,
            "test_channel_set": bool(gate.test_channel_id),
        },
        "loops": _loops(config, runs),
        "features": _features(config),
        "boards": [
            {
                "name": board_name(row["board_type"]),
                "enabled": bool(row["enabled"]),
                "promoted": bool(row["promoted"]),
                "posted": bool(row["message_id"]),
                "last_changed": row["updated_at"],
            }
            for row in await db.boards(enabled_only=False)
        ],
        "alerts": {
            "waiting": len(await db.pending_outbox()),
            "muted_sources": len(await db.muted_sources()),
        },
        "storage": _files(config.database_path),
        "guild": await _guild(db, config, now),
        "raids": [
            {
                "name": raid["name"],
                "bosses": raid["total_bosses"],
                "normal": raid["normal_killed"],
                "heroic": raid["heroic_killed"],
                "mythic": raid["mythic_killed"],
                "current": raid["is_current"],
            }
            for raid in await db.guild_raids()
        ],
        "journey": await _journey(db, config, now),
        "warnings": warnings.summary(now),
    }


class StatusPusher:
    """Writes the report to a named key-value store, creating it on first use.

    The token needs only Apify's account-level *Create* permission on key-value
    stores: a token always has full access to what it created and, with nothing
    else ticked, to nothing else in the account.
    """

    def __init__(self, session: "aiohttp.ClientSession", token: str, store: str) -> None:
        self._session = session
        self._headers = {"Authorization": f"Bearer {token}"}
        self._store = store
        self._store_id: str | None = None

    async def push(self, report: dict[str, Any]) -> None:
        if self._store_id is None:
            async with self._session.post(
                API, params={"name": self._store}, headers=self._headers
            ) as resp:
                resp.raise_for_status()
                self._store_id = (await resp.json())["data"]["id"]
        url = f"{API}/{quote(self._store_id, safe='')}/records/{RECORD_KEY}"
        async with self._session.put(url, json=report, headers=self._headers) as resp:
            if resp.status == 404:
                self._store_id = None  # deleted by hand: made again next time
            resp.raise_for_status()
