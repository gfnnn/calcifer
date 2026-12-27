"""All-in-one entry point for cloud hosting.

Runs the Discord bot, its posting loops, a periodic roster sync, and the small
inbound ingest listener in a single process, so a host only needs one service.
Each piece turns itself on based on configuration:

  * ingest listener — always (binds $PORT / WEB_PORT): /healthz for the host,
                      plus the Raid-Helper webhook and the SavedVariables upload
  * Discord bot    — only if DISCORD_TOKEN is set
  * periodic sync  — only if SYNC_INTERVAL_MINUTES > 0
  * daily backup   — unless BACKUPS_ENABLED=0
  * status report  — only if STATUS_PUSH_TOKEN is set

Run with:  python -m ftabot.serve
"""

from __future__ import annotations

import asyncio
import logging

import discord

from .config import Config
from .db import Database
from .ingest import Ingest
from .posting import PostBlocked
from .runtime_settings import effective_post_gate
from .services._http import new_session
from .status import RUNS, WARNINGS, StatusPusher, collect
from .sync import sync_guild

log = logging.getLogger("ftabot.serve")

# Consecutive-failure backoff for the long-running loops. A loop waits its normal
# interval after a success; after N consecutive failures it waits up to
# _MAX_BACKOFF_FACTOR x that interval, so a degraded upstream is polled
# progressively less often instead of every interval — the loop can't spiral into
# a self-inflicted rate-limit / Cloudflare ban. The count resets on first success.
_MAX_BACKOFF_FACTOR = 8


def _retry_delay(interval: float, failures: int) -> float:
    """Seconds to sleep before a loop's next attempt given consecutive failures.

    ``failures == 0`` returns the plain interval; each consecutive failure doubles
    the wait, capped at ``_MAX_BACKOFF_FACTOR`` x the interval.
    """
    return interval * min(2 ** max(failures, 0), _MAX_BACKOFF_FACTOR)


def _make_sender(bot, config: Config):
    """A coroutine (channel_id, embed) -> None that posts via the bot.

    Every feed alert passes through the posting gate first: it is dropped while
    the guardrail is off, redirected to the confirmed test channel in test mode,
    and only reaches its real channel when posting is live. The gate is resolved
    *per send* from the live settings overlay, so a `/posting mode` change
    takes effect immediately (no loop restart).
    """

    async def _send(channel_id: str, embed, content: str | None = None) -> None:
        async with Database(config.database_path) as db:
            gate = await effective_post_gate(db, config)
        destination = gate.resolve(channel_id, promoted=True)
        if destination is None:
            log.debug("posting guardrail (%s): dropped alert for %s", gate.mode.value, channel_id)
            # Signal "blocked, not sent" so the caller leaves the event queued /
            # unseen rather than consuming it — it posts once the gate opens.
            raise PostBlocked(channel_id)
        channel = bot.get_channel(int(destination))
        if channel is None:
            channel = await bot.fetch_channel(int(destination))
        # Feed alerts intentionally ping opted-in /alerts subscribers and the
        # officer-configured role, but must never @everyone/@here — guard so a
        # mistyped `ping: "@everyone"` rule can't blast the server.
        await channel.send(
            content=content,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=True, roles=True
            ),
        )

    return _send


async def _wire_webhook_sender(ingest: Ingest, config: Config, bot) -> None:
    """Once the bot is ready, let the ingest webhook receiver post instantly.

    Also drains anything that queued in feed_outbox before the bot came up.
    """
    from .feeds.runner import drain_outbox

    await bot.wait_until_ready()
    send = _make_sender(bot, config)
    ingest.feed_sender = send
    try:
        async with Database(config.database_path) as db:
            await drain_outbox(db, config, send)
    except Exception as exc:  # noqa: BLE001 - best-effort backlog flush
        log.warning("outbox flush on startup failed: %s", exc)


async def _feed_loop(config: Config, bot, sources) -> None:
    """Poll the integration-hub feeds and post alerts through the bot."""
    from .boards.news import NEWS_TYPE
    from .feeds.runner import poll_once
    from .scores import refresh_boards

    await bot.wait_until_ready()
    await asyncio.sleep(5)  # let slash-command sync settle first
    send = _make_sender(bot, config)

    # The Wowhead poll is the moment new items land in the news archive, so the
    # News board is nudged right here (diff-before-edit: an unchanged page costs
    # no Discord traffic) instead of waiting for the slower board tick.
    nudge_news = any(getattr(s, "name", "") == "wowhead" for s in sources)

    interval = config.feed_poll_minutes * 60
    failures = 0
    async with new_session({"User-Agent": "ftabot-calcifer/1.0"}) as session:
        while True:
            try:
                async with Database(config.database_path) as db:
                    posted = await poll_once(db, config, sources, session, send)
                    if nudge_news:
                        await refresh_boards(db, config, bot, only_type=NEWS_TYPE)
                if posted:
                    log.info("feeds: posted %d alert(s)", posted)
                failures = 0
                RUNS.ok("feeds")
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                failures += 1
                RUNS.failed("feeds")
                log.warning("feed loop error (failure %d): %s", failures, exc)
            await asyncio.sleep(_retry_delay(interval, failures))


async def _board_loop(config: Config, bot) -> None:
    """Re-render the living boards (and placed sticky pages) on an interval."""
    from .boards import REGISTRY, BotBoardMessenger, guild_emoji_map, refresh_board
    from .pages import PAGES, refresh_page

    await bot.wait_until_ready()
    await asyncio.sleep(8)  # let slash-command sync + feeds settle first
    messenger = BotBoardMessenger(bot)
    interval = config.board_refresh_minutes * 60
    failures = 0
    while True:
        try:
            async with Database(config.database_path) as db:
                # Resolved each tick so a `/posting mode` change is honoured.
                gate = await effective_post_gate(db, config)
                emoji = guild_emoji_map(bot)  # re-read so new uploads are picked up
                for row in await db.boards(enabled_only=True):
                    board = REGISTRY.get(row["board_type"])
                    if board is None:
                        continue
                    try:
                        await refresh_board(db, config, board, row, messenger, gate, emoji)
                    except Exception as exc:  # noqa: BLE001 - one board never kills the loop
                        log.warning("board %s failed: %s", row["board_type"], exc)
                    await asyncio.sleep(1)  # stagger edits across channels
                # Sticky pages ride the same tick, so their live {tokens} stay
                # current without an officer command.
                for row in await db.sticky_pages():
                    page = PAGES.get(row["page_name"])
                    if page is None:
                        continue
                    try:
                        await refresh_page(db, config, page, row, messenger, gate)
                    except Exception as exc:  # noqa: BLE001 - one page never kills the loop
                        log.warning("page %s failed: %s", row["page_name"], exc)
                    await asyncio.sleep(1)
            failures = 0
            RUNS.ok("boards")
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            failures += 1
            RUNS.failed("boards")
            log.warning("board loop error (failure %d): %s", failures, exc)
        await asyncio.sleep(_retry_delay(interval, failures))


async def _score_loop(config: Config, bot) -> None:
    """Refresh the active key-runners' M+ scores on an interval, then nudge the
    boards. Covers solo grinders and pushers without polling the whole roster."""
    from .scores import refresh_boards, refresh_scores, select_active

    await bot.wait_until_ready()
    await asyncio.sleep(12)  # let startup + the first board render settle
    interval = config.score_refresh_minutes * 60
    failures = 0
    async with new_session({"Accept": "application/json"}) as session:
        while True:
            try:
                async with Database(config.database_path) as db:
                    members = await db.all_members(order_by="mythic_plus_score")
                    active = select_active(members, config)
                    changed = await refresh_scores(db, config, active, session=session)
                    if changed:
                        await refresh_boards(db, config, bot)
                        log.info("scores: %d updated, boards refreshed", len(changed))
                failures = 0
                RUNS.ok("scores")
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                failures += 1
                RUNS.failed("scores")
                log.warning("score loop error (failure %d): %s", failures, exc)
            await asyncio.sleep(_retry_delay(interval, failures))


async def _digest_loop(config: Config, bot) -> None:
    """Flush digest-mode feed queues on a configured interval."""
    from .feeds.runner import flush_digests

    await bot.wait_until_ready()
    await asyncio.sleep(10)
    send = _make_sender(bot, config)
    interval = config.digest_flush_hours * 3600
    failures = 0
    while True:
        # Wait first: digests should accumulate before the first flush.
        await asyncio.sleep(_retry_delay(interval, failures))
        try:
            async with Database(config.database_path) as db:
                n = await flush_digests(db, config, send)
            if n:
                log.info("digest: flushed %d group(s)", n)
            failures = 0
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            failures += 1
            log.warning("digest loop error (failure %d): %s", failures, exc)


async def _journey_retention_loop(config: Config) -> None:
    """The journey's daily housekeeping: forget people who left longer ago than
    the retention window, and mark scouted leads who have since joined."""
    from .journey import prune, reconcile_scout_leads

    await asyncio.sleep(60)  # stay out of the way of startup
    while True:
        try:
            async with Database(config.database_path) as db:
                forgotten = await prune(db, config.journey_retention_days)
                joined = await reconcile_scout_leads(db)
            if joined:
                log.info("journey: %d scout lead(s) marked as joined", joined)
            if forgotten:
                log.info("journey retention: forgot %d departed member(s)", forgotten)
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log.warning("journey retention error: %s", exc)
        await asyncio.sleep(24 * 3600)


async def _journey_nudge_loop(config: Config, bot) -> None:
    """Post the front-door nudge once a day at the configured UK time.

    Checks the clock every minute instead of sleeping until the hour, so a DST
    change or a restart cannot make it early, late or double: the date of the
    last nudge is stored, and "due" is a pure function of the UK wall clock.
    A quiet day (or a closed posting gate) still counts as today's nudge.
    """
    from datetime import datetime, timezone

    from .journey import NUDGE_LAST_SETTING, nudge_due, parse_nudge_time

    await bot.wait_until_ready()
    at = parse_nudge_time(config.journey_nudge_time)
    while True:
        try:
            async with Database(config.database_path) as db:
                last = await db.get_setting(NUDGE_LAST_SETTING)
                today = nudge_due(datetime.now(timezone.utc), at, last)
                if today is not None:
                    await db.set_setting(NUDGE_LAST_SETTING, today.isoformat())
            if today is not None:
                cog = bot.get_cog("JourneyCog")
                if cog is not None and await cog.post_nudge():
                    log.info("journey: daily nudge posted")
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log.warning("journey nudge error: %s", type(exc).__name__)
        await asyncio.sleep(60)


async def _backup_loop(config: Config) -> None:
    """Keep one consistent copy of the database per day, next to the database.

    Checked hourly, and "due" is read from the newest copy's name instead of a
    timer, so a restart neither skips a day nor takes a second copy.
    """
    from . import backup as backups

    dest = backups.backup_dir(config.database_path)
    await asyncio.sleep(120)  # stay out of the way of startup
    while True:
        try:
            if backups.backup_due(dest):
                # sqlite3's backup blocks, so it runs off the event loop.
                target = await asyncio.to_thread(
                    backups.backup, config.database_path, dest
                )
                log.info("backup: wrote %s", target.name)
            RUNS.ok("backup")
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            RUNS.failed("backup")
            log.warning("backup failed: %s", exc)
        await asyncio.sleep(3600)


async def _status_loop(config: Config, bot) -> None:
    """Send the status report (counts and states only) on an interval."""
    await asyncio.sleep(30)  # let the bot connect, so the first report is useful
    interval = config.status_push_minutes * 60
    failures = 0
    async with new_session() as session:
        pusher = StatusPusher(session, config.status_push_token, config.status_push_store)
        while True:
            try:
                async with Database(config.database_path) as db:
                    report = await collect(db, config, bot=bot)
                await pusher.push(report)
                failures = 0
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                failures += 1
                # The type (and HTTP status) only: never a URL or a header.
                log.warning(
                    "status report not sent (failure %d): %s %s",
                    failures, type(exc).__name__, getattr(exc, "status", ""),
                )
            await asyncio.sleep(_retry_delay(interval, failures))


async def _periodic_sync(config: Config) -> None:
    """Refresh the roster on an interval, each run on its own connection."""
    interval = config.sync_interval_minutes * 60
    # Let the bot fully settle (gateway connect, command sync, first board
    # render) before the first heavy sync, so a restart can't immediately stack
    # a sync on top of a still-starting process.
    await asyncio.sleep(45)
    failures = 0
    while True:
        try:
            async with Database(config.database_path) as db:
                result = await sync_guild(db, config)
            log.info("scheduled sync: %s", result.summary())
            failures = 0
            RUNS.ok("sync")
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            failures += 1
            RUNS.failed("sync")
            log.warning("scheduled sync failed (failure %d): %s", failures, exc)
        await asyncio.sleep(_retry_delay(interval, failures))


async def _supervise(
    watch: list[asyncio.Task], background: list[asyncio.Task]
) -> None:
    """Run until a long-running ``watch`` task ends, then cancel everything.

    One-shot ``background`` tasks (e.g. the webhook-sender setup) finishing
    normally must NOT bring the process down — only a long-running task dying
    means something is wrong and the host should restart us.
    """
    done, pending = await asyncio.wait(watch, return_when=asyncio.FIRST_COMPLETED)
    for task in (*pending, *background):
        task.cancel()
    # Drain the cancelled/finished tasks so their exceptions are retrieved (no
    # "task exception was never retrieved" noise) and a real failure in a
    # one-shot setup task is surfaced in the log rather than silently swallowed.
    for task in (*pending, *background):
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - report, don't mask the trigger below
            log.warning("background task %r ended with error: %s", task.get_name(), exc)
    for task in done:
        exc = task.exception()
        if exc:
            raise exc


async def _run(config: Config) -> None:
    # Long-running tasks whose completion means "bring the process down so the
    # host restarts us cleanly". One-shot setup tasks go in ``background``.
    tasks: list[asyncio.Task] = []
    background: list[asyncio.Task] = []

    # Inbound ingest listener (healthz + Raid-Helper webhook + addon upload).
    ingest = Ingest(config)
    bot = None
    tasks.append(asyncio.create_task(ingest.serve(), name="ingest"))
    log.info("ingest listener on %s:%s", config.web_host, config.web_port)

    # Discord bot (optional).
    if config.discord_token:
        from .bot import FtaBot

        bot = FtaBot(config)
        # Expose the bot to the listener so /healthz can report gateway liveness.
        ingest.bot = bot
        tasks.append(asyncio.create_task(bot.start(config.discord_token), name="bot"))
        log.info("Discord bot starting")

        # Let the ingest webhook receiver (Raid-Helper) post through the bot.
        # This is a ONE-SHOT setup task (wires the sender, drains the outbox, then
        # returns), so it must not count toward the shutdown trigger below — else
        # the whole process tears down the moment the bot becomes ready.
        background.append(
            asyncio.create_task(
                _wire_webhook_sender(ingest, config, bot), name="webhook-sender"
            )
        )

        # Integration hub: poll feeds and post through the bot (needs a channel).
        if config.feeds_enabled:
            from .feeds.runner import build_sources

            sources = build_sources(config)
            if sources:
                tasks.append(
                    asyncio.create_task(_feed_loop(config, bot, sources), name="feeds")
                )
                log.info(
                    "feed loop every %d min (%d source(s))",
                    config.feed_poll_minutes,
                    len(sources),
                )

        # Digest flush: post weekly roundups for buffered digest-mode events.
        if config.feeds_enabled and config.digest_flush_hours > 0:
            tasks.append(asyncio.create_task(_digest_loop(config, bot), name="digest"))
            log.info("digest flush every %d h", config.digest_flush_hours)

        # Living boards: re-render bot-owned messages in place (needs a board).
        if config.boards_enabled:
            tasks.append(asyncio.create_task(_board_loop(config, bot), name="boards"))
            log.info("board loop every %d min", config.board_refresh_minutes)

        # Recurring M+ score refresh for the active set, then nudge the boards.
        if config.scores_enabled:
            tasks.append(asyncio.create_task(_score_loop(config, bot), name="scores"))
            log.info("score refresh every %d min", config.score_refresh_minutes)

        # Onboarding journey: the listeners live on the bot; this is its daily
        # retention sweep.
        if config.journey_enabled:
            tasks.append(
                asyncio.create_task(
                    _journey_retention_loop(config), name="journey-retention"
                )
            )
            log.info(
                "journey on (retention %d days)", config.journey_retention_days
            )
        if config.journey_nudges_enabled:
            tasks.append(
                asyncio.create_task(
                    _journey_nudge_loop(config, bot), name="journey-nudge"
                )
            )
            log.info("journey nudge daily at %s UK time", config.journey_nudge_time)
    else:
        log.info("DISCORD_TOKEN not set — running ingest (+ sync) only")

    # Daily database backup (on unless BACKUPS_ENABLED=0).
    if config.backups_enabled:
        tasks.append(asyncio.create_task(_backup_loop(config), name="backup"))
        log.info("daily database backup on")

    # Status report for the GM's dashboard (off until a token is set).
    if config.status_push_enabled:
        tasks.append(asyncio.create_task(_status_loop(config, bot), name="status"))
        log.info("status report every %d min", config.status_push_minutes)

    # Periodic sync (optional).
    if config.sync_interval_minutes > 0:
        tasks.append(asyncio.create_task(_periodic_sync(config), name="sync"))
        log.info("scheduled sync every %d min", config.sync_interval_minutes)

    # Run until a long-running task dies; a one-shot background task finishing
    # (e.g. the webhook-sender setup) must never trigger a shutdown.
    await _supervise(tasks, background)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger().addHandler(WARNINGS)
    config = Config.from_env()
    asyncio.run(_run(config))


if __name__ == "__main__":  # pragma: no cover
    main()
