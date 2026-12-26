"""Roster synchronisation: pull from the data sources, write to SQLite.

The flow is:
  1. Fetch the guild roster from Raider.IO (no auth needed).
  2. Enrich each character with Raider.IO M+ score / ilvl / raid progress.
  3. Optionally enrich with Blizzard (rank/race/level/ilvl) and Warcraft Logs.
  4. Upsert every character (sync fields only) and prune anyone who left.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import aiohttp

from . import metrics, raids
from .config import Config
from .db import Database
from .models import Member, effective_role
from .services.blizzard import BlizzardClient
from .services.raiderio import RaiderIOClient, RaiderIOError
from .services.warcraftlogs import WarcraftLogsClient
from .services.wowaudit import WowAuditClient

log = logging.getLogger("ftabot.sync")

# The prune guard. A roster fetch can succeed and still be wrong (a truncated
# response, a stale crawl), and pruning deletes a character together with the
# officer-entered fields on it. So a single sync refuses to remove more than
# this share of the stored roster, unless only a handful of rows are involved.
# Real departures come a few at a time; anything larger needs `force_prune`.
PRUNE_GUARD_SHARE = 0.2
PRUNE_GUARD_MIN_ROWS = 5


def _key(m: Member) -> tuple[str, str]:
    """A character's identity inside one region: (name, realm), lowercased.

    A name alone is not unique. Guild members on connected realms can share
    one, and matching them by name gave one the other's rank, team and stats.
    """
    return (m.character_name.lower(), (m.realm_slug or "").lower())


class _Roster:
    """The fetched roster, looked up by (name, realm) with a name-only fallback.

    The sources do not always spell a realm the same way, so an exact
    (name, realm) match is tried first and a bare name is accepted only when
    exactly one roster character has it. Two namesakes are never guessed at.
    """

    def __init__(self, members: list[Member]):
        self._by_key: dict[tuple[str, str], Member] = {}
        self._by_name: dict[str, list[Member]] = defaultdict(list)
        for m in members:
            self.add(m)

    def add(self, m: Member) -> None:
        self._by_key[_key(m)] = m
        self._by_name[m.character_name.lower()].append(m)

    def find(self, name: str, realm: str | None = None) -> Member | None:
        hit = self._by_key.get((name.lower(), (realm or "").lower()))
        if hit is not None:
            return hit
        same_name = self._by_name.get(name.lower()) or []
        return same_name[0] if len(same_name) == 1 else None


def _prune_blocked(stale: int, stored: int) -> bool:
    """True when removing ``stale`` of ``stored`` rows looks like a bad fetch."""
    return stale > max(PRUNE_GUARD_MIN_ROWS, PRUNE_GUARD_SHARE * stored)


@dataclass
class SyncResult:
    fetched: int = 0
    upserted: int = 0
    pruned: int = 0
    enriched: int = 0
    raiders: int = 0
    wishlist_items: int = 0
    attendance_events: int = 0
    health_score: float | None = None
    sources: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    error: str | None = None

    def summary(self) -> str:
        if self.error:
            return f"Sync failed: {self.error}"
        src = ", ".join(self.sources) if self.sources else "none"
        extras = ""
        if self.raiders or self.wishlist_items:
            extras = (
                f" Raid team: {self.raiders} raider(s), "
                f"{self.wishlist_items} wishlist item(s), "
                f"{self.attendance_events} raid night(s)."
            )
        health = (
            f" Guild health: {self.health_score:.0f}/100."
            if self.health_score is not None
            else ""
        )
        warn = f" ⚠ {'; '.join(self.warnings)}." if self.warnings else ""
        return (
            f"Synced {self.upserted} member(s) from {self.fetched} on the roster "
            f"(enriched {self.enriched}, pruned {self.pruned}). "
            f"Sources: {src}.{extras}{health}{warn}"
        )


async def sync_guild(
    db: Database,
    config: Config,
    *,
    name: str | None = None,
    realm: str | None = None,
    region: str | None = None,
    prune: bool = True,
    force_prune: bool = False,
) -> SyncResult:
    """Run a full roster sync into ``db``. Safe to call repeatedly.

    ``force_prune`` overrides the prune guard (see ``PRUNE_GUARD_SHARE``) for
    the rare real case of a large share of the guild leaving at once.
    """
    name = name or config.guild_name
    realm = realm or config.guild_realm
    region = region or config.guild_region
    sources: list[str] = []

    # 1: Raider.IO roster of record for the WHOLE guild (lean — class/spec/rank;
    #    per-character stats come from the enrichment step below).
    guild_raid_rows: list[dict] = []
    async with RaiderIOClient() as rio:
        try:
            members = await rio.guild_members(name, realm, region)
        except RaiderIOError as exc:
            return SyncResult(error=f"Raider.IO roster: {exc}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # Raider.IO unreachable (DNS, proxy, outage): report it like any
            # other failed roster fetch instead of raising out of /sync.
            return SyncResult(error=f"Raider.IO unreachable: {exc}")
        sources.append("Raider.IO")

        # 1b: the guild's own raid progress + standings, labelled against the
        #     raid catalog (which raids are open, and their real names). Feeds
        #     the Raid Progress board and the milestones feed. Best-effort: a
        #     failure here must not cost the roster sync.
        try:
            catalog = await rio.raid_catalog(region)
            overview = await rio.guild_overview(name, realm, region)
            guild_raid_rows = raids.guild_raid_rows(overview, catalog)
        except Exception as exc:  # noqa: BLE001 - raid progress is best-effort
            log.warning("Raider.IO guild raid progress skipped: %s", exc)

    roster = _Roster(members)

    # 2: WoW Audit overlay — team tag, Great Vault, wishlists, attendance. Also
    #    identifies the raiders so we can prioritise their enrichment. Each fetch
    #    is independently best-effort: one failing endpoint (e.g. a subscription
    #    tier without /wishlists) must not drop the others, and any failure is
    #    surfaced as a warning instead of silently leaving a green source.
    wishlists: list = []
    attendance: list = []
    roster_state: dict | None = None
    raiders = 0
    raider_names: set[str] = set()
    raider_keys: set[tuple[str, str]] = set()
    warnings: list[str] = []
    wa_roster_synced = False  # True once /characters fetched OK (gates reconcile)
    if config.wowaudit_enabled:
        team: str | None = None
        wa_members: list[Member] = []
        vault: dict[str, int] = {}
        ok: set[str] = set()

        async def _fetch(label, coro, default):
            """Await one WoW Audit call, recording (not raising) any failure."""
            try:
                value = await coro
            except Exception as exc:  # noqa: BLE001 - each fetch is best-effort
                msg = f"WoW Audit {label} unavailable: {exc}"
                log.warning("%s", msg)
                warnings.append(msg)
                return default
            ok.add(label)
            return value

        try:
            async with WowAuditClient(
                config.wowaudit_api_key,  # type: ignore[arg-type]
                base_url=config.wowaudit_base_url,
                default_region=region,
                default_realm=realm,
            ) as wa:
                team = await _fetch("team", wa.team_name(), None)
                wa_members = await _fetch("characters", wa.characters(), [])
                vault = await _fetch("vault", wa.vault_slots(), {})
                wishlists = await _fetch("wishlists", wa.wishlists(), [])
                attendance = await _fetch("attendance", wa.recent_attendance(), [])
                roster_state = await _fetch(
                    "raid sign-ups",
                    wa.upcoming_raid_signups(tz=config.raid_timezone),
                    None,
                )
        except Exception as exc:  # noqa: BLE001 - connection-level failure
            msg = f"WoW Audit connection failed: {exc}"
            log.warning("%s", msg)
            warnings.append(msg)

        # Only credit WoW Audit as a source if it actually answered. A *successful*
        # characters call that comes back empty is almost always a key pointed at
        # the wrong (or empty) team, so call that out explicitly — but don't if
        # the call itself failed (its own warning already covers that).
        if ok:
            sources.append("WoW Audit")
        wa_roster_synced = "characters" in ok
        if wa_roster_synced and not wa_members:
            msg = "WoW Audit returned 0 characters — check the API key's team"
            log.warning("%s", msg)
            warnings.append(msg)

        raiders = len(wa_members)
        raider_by_name: dict[str, Member] = {}
        for wm in wa_members:
            raider_names.add(wm.character_name.lower())
            existing = roster.find(wm.character_name, wm.realm_slug)
            if existing is not None:
                # wowaudit_team is sync-owned, so upsert_synced persists it; a
                # manual raid_team (if any) still wins via Member.effective_team.
                existing.wowaudit_team = team
            else:
                # A raider not in the Raider.IO guild roster (e.g. cross-realm).
                wm.wowaudit_team = team
                members.append(wm)
                roster.add(wm)
                existing = wm
            raider_keys.add(_key(existing))
            raider_by_name[wm.character_name.lower()] = existing
        for lname, slots in vault.items():
            # The vault report carries names only: it is about the raid team,
            # so a name resolves to the raider first, then to a unique roster name.
            m = raider_by_name.get(lname) or roster.find(lname)
            if m is not None:
                m.vault_slots_filled = slots

    # 2.5: incremental + prioritised enrichment. Skip members whose stored stats
    #      are still fresh (so repeat syncs are fast), always enrich raiders, and
    #      cap the rest if configured (the long tail refreshes oldest-first over
    #      successive runs).
    stored_before = await db.all_members()
    existing_by_key = {_key(m): m for m in stored_before}
    to_enrich = _select_for_enrichment(
        members,
        existing_by_key,
        raider_keys,
        max_age_hours=config.enrich_max_age_hours,
        limit=config.enrich_limit,
        key=_key,
    )

    # 2.6: land brand-new characters right away with their Raider.IO roster
    #      basics, so a first sync fills the table in seconds rather than only
    #      after every profile is enriched (that takes tens of minutes for a big
    #      guild). Existing rows are left alone here so an interrupted run never
    #      marks a stale row as freshly enriched.
    new_members = [m for m in members if _key(m) not in existing_by_key]
    for m in new_members:
        m.id = await _persist(db, m)
    log.info(
        "sync: %d on the roster (%d new), enriching %d via Raider.IO",
        len(members),
        len(new_members),
        len(to_enrich),
    )

    async def _save_batch(batch: list[Member], done: int, total: int) -> None:
        """Persist one enriched chunk and report progress."""
        for m in batch:
            m.id = await _persist(db, m)
        log.info("sync: enriched %d/%d", done, total)

    if to_enrich:
        try:
            async with RaiderIOClient() as rio:
                await rio.enrich_all(
                    to_enrich,
                    concurrency=config.enrich_concurrency,
                    on_batch=_save_batch,
                )
        except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
            # A transient network error (aiohttp.ClientError / TimeoutError) is
            # not wrapped as RaiderIOError, so catch broadly like the Blizzard
            # and Warcraft Logs blocks below — a blip must not abort the sync.
            log.warning("Raider.IO enrichment skipped: %s", exc)
    enriched = len(to_enrich)

    # 3a: Blizzard enrichment (authoritative rank/level/race), if configured.
    if config.blizzard_enabled:
        try:
            async with BlizzardClient(
                config.blizzard_client_id,  # type: ignore[arg-type]
                config.blizzard_client_secret,  # type: ignore[arg-type]
                region=region,
            ) as bz:
                # Blizzard's roster carries each character's realm, so ranks
                # are matched by (name, realm); a bare name is used only when
                # one character on Blizzard's roster has it.
                ranks: dict[tuple[str, str], tuple] = {}
                by_bare_name: dict[str, list[tuple]] = defaultdict(list)
                for nm, rlm, level, rank in await bz.guild_roster(name, realm):
                    ranks[(nm.lower(), (rlm or "").lower())] = (level, rank)
                    by_bare_name[nm.lower()].append((level, rank))
                for m in members:
                    info = ranks.get(_key(m))
                    if info is None:
                        same_name = by_bare_name.get(m.character_name.lower()) or []
                        info = same_name[0] if len(same_name) == 1 else None
                    if info:
                        m.level, m.guild_rank = info[0] or m.level, info[1]
                    await bz.enrich_character(m)
            sources.append("Blizzard")
        except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
            log.warning("Blizzard enrichment skipped: %s", exc)

    # 3b: Warcraft Logs parse averages, if configured.
    if config.warcraftlogs_enabled:
        try:
            async with WarcraftLogsClient(
                config.warcraftlogs_client_id,  # type: ignore[arg-type]
                config.warcraftlogs_client_secret,  # type: ignore[arg-type]
                config.warcraftlogs_zone_id,  # None => auto-detect current tier
            ) as wcl:
                for m in members:
                    await wcl.enrich_character(m)
            sources.append("Warcraft Logs")
        except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
            log.warning("Warcraft Logs enrichment skipped: %s", exc)

    # 3c: persist the guild's raid progress (an empty fetch keeps the old rows).
    await db.replace_guild_raids(guild_raid_rows)

    # 4: persist members.
    present_ids: list[int] = []
    for m in members:
        m.id = await _persist(db, m)
        present_ids.append(m.id)

    # 4b: reconcile the WoW Audit team tag. upsert_synced skips None on update,
    #     so a character dropped from the team would keep a stale wowaudit_team;
    #     clear it for anyone no longer on the roster. Requires a *non-empty*
    #     successful /characters fetch: a failed or empty roster (e.g. a key
    #     pointed at the wrong team) must never wipe every good tag.
    if wa_roster_synced and raider_names:
        await db.clear_wowaudit_team_except(raider_names, keys=raider_keys)

    # Protect the core invariant: never let a successful-but-empty roster fetch
    # wipe the table. An empty `members` means the upstream returned nothing
    # usable (a transient 200, schema drift, a renamed/transferred guild), and
    # pruning against [] would delete every row, manually-entered fields and all.
    # Skip the prune and warn instead, so the roster (and the human data on it)
    # survives a bad fetch and recovers on the next good sync.
    pruned = 0
    if prune and not members:
        log.warning(
            "Roster fetch returned 0 members; skipping prune to protect the table."
        )
    elif prune:
        keep = set(present_ids)
        # A raider WoW Audit knows but the Raider.IO guild roster does not
        # (cross realm) only reaches `members` through WoW Audit. When WoW
        # Audit did not answer with a roster this run, their absence says
        # nothing, so they are kept rather than pruned as "left the guild".
        if config.wowaudit_enabled and not (wa_roster_synced and raider_names):
            keep.update(
                m.id for m in stored_before if m.id is not None and m.wowaudit_team
            )
        stored_ids = {m.id for m in stored_before if m.id is not None}
        stale = len(stored_ids - keep)
        if not force_prune and _prune_blocked(stale, len(stored_ids)):
            msg = (
                f"Prune skipped: {stale} of {len(stored_ids)} stored members "
                "were missing from the roster, which looks like a bad fetch. "
                "Nothing was removed. If they really left, run `/sync` with "
                "`force` on"
            )
            log.warning("%s", msg)
            warnings.append(msg)
        else:
            pruned = await db.prune_missing(keep)

    # 5: persist the wishlists gathered from WoW Audit, refresh completion %.
    wishlist_items = 0
    if wishlists:
        grouped: dict[str, list] = defaultdict(list)
        for w in wishlists:
            grouped[w.character_name].append(w)
        for character, items in grouped.items():
            wishlist_items += await db.replace_wishlist(character, items)
        for m in members:
            _got, total, pct = await db.wishlist_progress(m.character_name)
            if m.id is not None and total:
                await db.set_wishlist_pct(m.id, pct)

    # 5b: persist raid attendance from WoW Audit (recent past raids).
    attendance_events = 0
    for event in attendance:
        event_id = await db.add_raid_event(
            started_at=event.get("date"),
            instance=event.get("instance"),
            difficulty=event.get("difficulty"),
            source="wowaudit",
        )
        for char_name, status in event.get("signups", []):
            await db.add_attendance(event_id, char_name, status=status or "present")
        attendance_events += 1

    # 5c: persist the next raid's sign-ups (the team-chemistry roster source).
    if roster_state is not None:
        await db.set_roster_signups(
            {
                "raid": {
                    "date": roster_state.get("date"),
                    "time": roster_state.get("time"),
                    "start": roster_state.get("start"),
                    "instance": roster_state.get("instance"),
                    "difficulty": roster_state.get("difficulty"),
                },
                "signups": [
                    {"name": name, "status": status}
                    for name, status in roster_state.get("signups", [])
                ],
            }
        )

    # 6: snapshot the guild for trend lines. Pass the previous snapshot's member
    #    count so the stored health_score carries the retention component the live
    #    GM view also computes (so the GM page's health delta compares like for
    #    like instead of a retention-weighted score against one without it).
    stored = await db.all_members()
    prev_snaps = await db.snapshots(limit=1)
    prev_count = prev_snaps[0]["member_count"] if prev_snaps else None
    snapshot = _build_snapshot(stored, config, prev_member_count=prev_count)
    await db.add_snapshot(snapshot)

    return SyncResult(
        fetched=len(members),
        upserted=len(present_ids),
        pruned=pruned,
        enriched=enriched,
        raiders=raiders,
        wishlist_items=wishlist_items,
        attendance_events=attendance_events,
        health_score=snapshot.get("health_score"),
        sources=tuple(sources),
        warnings=tuple(warnings),
    )


async def _persist(db: Database, m: Member) -> int:
    """Upsert one member's sync-owned fields: the single write chokepoint.

    The role is canonicalised here (after every source + enrichment has had its
    say), recovering it from the spec when a source left it empty or in its own
    spelling. Stored canonical, so the role filter, raid-board grouping and role
    counts all agree.
    """
    m.role = effective_role(m.role, m.active_spec)
    return await db.upsert_synced(m)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _select_for_enrichment(
    members: list[Member],
    existing_by_name: dict[str, Member],
    raider_names: set[str],
    *,
    max_age_hours: int,
    limit: int,
    now: datetime | None = None,
    key=lambda m: m.character_name.lower(),
) -> list[Member]:
    """Pick which members to deep-enrich this run.

    ``existing_by_name`` and ``raider_names`` are keyed by ``key(member)``:
    the bare name by default, and ``(name, realm)`` from ``sync_guild`` so two
    namesakes on connected realms are told apart.

    A member is skipped only if its stored row was enriched (has an item level)
    within ``max_age_hours``. Raiders are always (re)enriched when stale; other
    stale members are taken oldest-first and capped by ``limit`` (0 = no cap).
    """
    now = now or datetime.now(timezone.utc)
    cutoff = timedelta(hours=max_age_hours) if max_age_hours > 0 else None

    raiders_due: list[Member] = []
    others_due: list[Member] = []
    for m in members:
        ex = existing_by_name.get(key(m))
        fresh = (
            cutoff is not None
            and ex is not None
            and ex.item_level is not None
            and (dt := _parse_iso(ex.last_synced)) is not None
            and (now - dt) <= cutoff
        )
        if fresh:
            continue
        if key(m) in raider_names:
            raiders_due.append(m)
        else:
            others_due.append(m)

    def _last_synced(m: Member) -> str:
        ex = existing_by_name.get(key(m))
        return (ex.last_synced if ex and ex.last_synced else "")

    others_due.sort(key=_last_synced)  # oldest (or never-synced) first
    if limit and limit > 0:
        others_due = others_due[:limit]
    return raiders_due + others_due


def _build_snapshot(
    members: list[Member], config: Config, *, prev_member_count: int | None = None
) -> dict:
    """Compute a guild-wide snapshot row (used for trends + health history).

    ``prev_member_count`` (the prior snapshot's member count) feeds the health
    score's retention component, matching how the live GM view computes health,
    so the two stay on the same scale.
    """
    ilvls = [m.item_level for m in members if m.item_level is not None]
    scores = [m.mythic_plus_score for m in members if m.mythic_plus_score is not None]
    summary, _ = metrics.guild_progression(members)
    health = metrics.guild_health(
        members,
        window_days=config.activity_window_days,
        prev_member_count=prev_member_count,
    )
    active = metrics.activity_rate(members, window_days=config.activity_window_days)
    return {
        "taken_at": None,  # filled in by the DB layer
        "member_count": len(members),
        "active_count": int(round((active or 0) * len(members))),
        "avg_item_level": (sum(ilvls) / len(ilvls)) if ilvls else None,
        "avg_mythic_plus": (sum(scores) / len(scores)) if scores else None,
        "progression_summary": summary,
        "role_counts": metrics.role_counts(members),
        "class_counts": metrics.class_counts(members),
        "health_score": health.score,
    }
