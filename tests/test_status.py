"""The status report: what is in it, what must never be, and how it is sent."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from ftabot import serve, status
from ftabot.config import Config
from ftabot.db import Database
from ftabot.models import Member

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


class _Bot:
    latency = 0.115

    def is_ready(self):
        return True

    def is_closed(self):
        return False


def _cfg(tmp_path, **over):
    return Config(**{"database_path": str(tmp_path / "test.db"), "discord_token": "secret-token", **over})


async def _seed(db: Database) -> None:
    await db.upsert_synced(Member(
        character_name="Zugmaster", realm_slug="hellfire", region="eu", class_name="Warrior",
        role="TANK", item_level=280.0, last_login=(NOW - timedelta(days=1)).isoformat(),
    ))
    await db.upsert_synced(Member(
        character_name="Sleepyhead", realm_slug="hellfire", region="eu", class_name="Mage",
        role="DPS", last_login=(NOW - timedelta(days=90)).isoformat(),
    ))
    for day, count in ((3, 10), (2, 11)):
        await db.add_snapshot({
            "taken_at": (NOW - timedelta(days=day)).isoformat(), "member_count": count,
            "active_count": 4, "avg_item_level": 270.0, "health_score": 61.0,
        })
    board = await db.add_board("hot20", "123456789012345678")
    await db.set_board_message(board, "998877665544332211", "hash", "123456789012345678")


async def test_report_describes_the_bot_and_the_guild(db, tmp_path):
    await _seed(db)
    runs = status.RunLog(clock=lambda: NOW)
    runs.ok("sync")
    runs.failed("feeds")
    runs.failed("feeds")
    cfg = _cfg(tmp_path, sync_interval_minutes=360, posting_mode="test", version="abc1234",
               test_channel_id="123456789012345678")

    report = await status.collect(db, cfg, bot=_Bot(), runs=runs, now=NOW,
                                  warnings=status.WarningTally())

    assert report["discord"] == {"ready": True, "latency_ms": 115}
    assert report["posting"] == {"mode": "test", "test_channel_set": True}
    assert report["version"] == "abc1234"
    loops = {loop["id"]: loop for loop in report["loops"]}
    assert loops["sync"]["on"] and loops["sync"]["last_ok"] == "2026-12-01T12:00:00+00:00"
    assert not loops["feeds"]["on"] and loops["feeds"]["failures"] == 2
    guild = report["guild"]
    assert (guild["members"], guild["active"], guild["with_gear_data"]) == (2, 1, 1)
    assert [row["members"] for row in guild["history"]] == [10, 11]  # oldest first
    assert report["boards"][0]["name"] == "Calcifer's Hot 20"
    assert report["boards"][0]["posted"] and not report["boards"][0]["promoted"]
    assert report["storage"]["database_bytes"] > 0
    assert report["storage"]["last_backup_at"] is None
    assert report["journey"] is None


async def test_report_never_carries_names_ids_or_secrets(db, tmp_path):
    await _seed(db)
    await db.insert_baseline_people([("445566778899001122", "Visible Name", NOW.isoformat())])
    tally = status.WarningTally()
    tally.handle(logging.LogRecord(
        "ftabot.sync", logging.WARNING, "x", 1, "Zugmaster failed at https://x/?key=hunter2", (), None
    ))
    cfg = _cfg(tmp_path, journey_enabled=True, status_push_token="push-secret",
               wowaudit_api_key="audit-secret", test_channel_id="123456789012345678")

    text = json.dumps(await status.collect(db, cfg, bot=_Bot(), warnings=tally))

    assert '"windows"' in text  # the journey section was really built
    assert "ftabot.sync" in text
    for private in ("Zugmaster", "Sleepyhead", "Visible Name", "hunter2", "secret",
                    "123456789012345678", "998877665544332211", "445566778899001122"):
        assert private not in text


async def test_report_without_a_bot_or_data(db, tmp_path):
    report = await status.collect(db, _cfg(tmp_path, discord_token=None))
    assert report["discord"] == {"ready": False, "latency_ms": None}
    assert report["guild"]["avg_item_level"] is None
    assert report["guild"]["history"] == []


async def test_newest_backup_is_reported(db, tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "ftabot-20261130-041500.db").write_bytes(b"x" * 10)
    storage = (await status.collect(db, _cfg(tmp_path)))["storage"]
    assert storage["backups"] == 1
    assert storage["last_backup_bytes"] == 10
    assert storage["last_backup_at"]


def test_warnings_are_counted_per_source_for_a_day():
    tally = status.WarningTally()
    for age_hours, name in ((30, "old"), (2, "ftabot.sync"), (1, "ftabot.sync")):
        record = logging.LogRecord(name, logging.WARNING, "x", 1, "m", (), None)
        record.created = (NOW - timedelta(hours=age_hours)).timestamp()
        tally.handle(record)
    assert tally.summary(NOW) == [{
        "source": "ftabot.sync", "level": "warning", "count": 2,
        "last_at": "2026-12-01T11:00:00+00:00",
    }]


@pytest.fixture()
async def store(monkeypatch):
    """A local stand-in for the key-value store API."""
    calls: list[tuple] = []
    state = {"put_status": 201}

    async def create(request):
        calls.append(("create", request.query["name"], request.headers["Authorization"]))
        return web.json_response({"data": {"id": "store1"}}, status=201)

    async def put(request):
        calls.append(("put", request.match_info["store"], await request.json()))
        return web.json_response({}, status=state["put_status"])

    app = web.Application()
    app.router.add_post("/kv", create)
    app.router.add_put("/kv/{store}/records/status", put)
    async with TestServer(app) as server:
        monkeypatch.setattr(status, "API", str(server.make_url("/kv")))
        yield calls, state


async def test_push_creates_the_store_once_then_overwrites(store):
    calls, _ = store
    async with ClientSession() as session:
        pusher = status.StatusPusher(session, "tok", "calcifer-status")
        await pusher.push({"n": 1})
        await pusher.push({"n": 2})
    assert calls == [
        ("create", "calcifer-status", "Bearer tok"),
        ("put", "store1", {"n": 1}),
        ("put", "store1", {"n": 2}),
    ]


async def test_push_recreates_a_deleted_store(store):
    calls, state = store
    async with ClientSession() as session:
        pusher = status.StatusPusher(session, "tok", "calcifer-status")
        state["put_status"] = 404
        with pytest.raises(Exception, match="404"):
            await pusher.push({"n": 1})
        state["put_status"] = 201
        await pusher.push({"n": 2})
    assert [c[0] for c in calls] == ["create", "put", "create", "put"]


async def test_status_loop_sends_and_survives_a_failure(tmp_path, monkeypatch, caplog):
    sent = []

    async def push(self, report):
        sent.append(report)
        if len(sent) == 1:
            raise RuntimeError("https://api.example/?token=tok")

    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(status.StatusPusher, "push", push)
    monkeypatch.setattr(serve.asyncio, "sleep", sleep)
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        await serve._status_loop(_cfg(tmp_path, status_push_token="tok"), _Bot())

    assert len(sent) == 2 and sent[1]["discord"]["ready"]
    assert sleeps == [30, 600, 300]  # settle, back off after the failure, normal
    assert "RuntimeError" in caplog.text and "token=" not in caplog.text


def test_config_is_off_without_a_token(monkeypatch):
    monkeypatch.delenv("STATUS_PUSH_TOKEN", raising=False)
    assert not Config.from_env().status_push_enabled
    monkeypatch.setenv("STATUS_PUSH_TOKEN", "t")
    cfg = Config.from_env()
    assert cfg.status_push_enabled and cfg.status_push_store == "calcifer-status"
    monkeypatch.setenv("STATUS_PUSH_MINUTES", "0")
    assert not Config.from_env().status_push_enabled
