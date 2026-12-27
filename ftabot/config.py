"""Runtime configuration, loaded from environment variables (and a .env file).

Nothing here talks to Discord or any API; it just gathers settings so the rest
of the code can stay free of ``os.environ`` lookups.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:  # python-dotenv is convenient but not strictly required at runtime.
    from dotenv import load_dotenv

    load_dotenv()
except ModuleNotFoundError:  # pragma: no cover - only hit without the dep
    pass


def _clean(value: str | None) -> str | None:
    """Return a stripped value, treating empty strings as "unset"."""
    if value is None:
        return None
    value = value.strip()
    return value or None


@dataclass(frozen=True)
class Config:
    """All tunable settings for the bot and the sync tooling."""

    # Discord
    discord_token: str | None = None
    discord_guild_id: int | None = None
    admin_role_name: str = "Officer"
    # The GM's Discord user id, so Calcifer can address the GM in their own register.
    gm_discord_id: int | None = None
    # Master switch for the bot's slash commands. Set BOT_COMMANDS_ENABLED=0 on
    # production to skip loading the command cogs and clear any commands already
    # registered with Discord (the bot still logs in and runs feeds/presence).
    bot_commands_enabled: bool = True

    # WoW guild identity (used as defaults for commands and sync)
    guild_name: str = "From the Ashes"
    guild_realm: str = "hellfire"
    guild_region: str = "eu"

    # Guild-management tuning.
    officer_rank_max: int = 2  # guild_rank <= this counts as an officer
    activity_window_days: int = 14  # "active" if seen within this many days

    # Sync performance: skip re-enriching members refreshed within this many
    # hours (0 = always enrich), and optionally cap how many stale non-raiders
    # are deep-enriched per run (0 = no cap; raiders are always enriched).
    enrich_max_age_hours: int = 12
    enrich_limit: int = 0
    # Concurrent enrichment requests. Kept low so a full sync stays gentle on
    # memory and the Raider.IO rate limit, even on a small host.
    enrich_concurrency: int = 2

    database_path: str = "ftabot.db"

    # Inbound ingest listener (healthz + Raid-Helper webhook + addon upload).
    web_host: str = "0.0.0.0"
    web_port: int = 8080

    # All-in-one runner: refresh the roster every N minutes (0 = never).
    sync_interval_minutes: int = 0

    # Shared secret for the desktop-addon upload endpoint that feeds the data
    # spine (RCLootCouncil loot + GRM identity SavedVariables). Unset = the
    # upload route is disabled.
    savedvars_upload_secret: str | None = None

    # WoW Audit API (primary source of truth when set)
    wowaudit_api_key: str | None = None
    wowaudit_base_url: str = "https://wowaudit.com/v1"

    # Blizzard API (optional)
    blizzard_client_id: str | None = None
    blizzard_client_secret: str | None = None

    # Warcraft Logs API (optional). The raid tier (zone) is auto-detected from
    # the API by default; warcraftlogs_zone_id only pins a specific tier.
    warcraftlogs_client_id: str | None = None
    warcraftlogs_client_secret: str | None = None
    warcraftlogs_zone_id: int | None = None
    # Tier zone ids (oldest → newest) the recruitment scout reads parse history
    # from; falls back to the single warcraftlogs_zone_id when unset.
    warcraftlogs_zone_ids: tuple[int, ...] = ()

    # Recruitment scout tuning.
    recruit_min_item_level: float = 275.0
    recruit_roles_open: tuple[str, ...] = ("TANK", "HEALER", "DPS")
    # Raider.IO season slugs (oldest → newest) for the M+ trajectory. These
    # change each expansion/tier — override with RECRUIT_SEASONS.
    recruit_seasons: tuple[str, ...] = ("season-tww-3", "season-mn-1")
    # A roster slot is "weak" (worth scouting) below this team percentile.
    recruit_weak_threshold: float = 0.4

    # --- Integration hub (Calcifer feeds) ----------------------------------
    # Poll external feeds every N minutes (0 = feeds off).
    feed_poll_minutes: int = 0
    # Channel that catches feed alerts with no specific routing rule.
    feed_default_channel_id: str | None = None
    # Calcifer's flavour intensity: "off" / "light" / "full".
    persona_tone: str = "light"
    # Wowhead news RSS (blue posts / patch notes / general WoW news).
    wowhead_rss_url: str = "https://www.wowhead.com/news/rss/all"
    wowhead_enabled: bool = True

    # Blizzard official news RSS: an optional second source for the News board,
    # archived alongside Wowhead. Off by default: as of Nov 2026 the old WoW news
    # RSS URL redirects to a 404 and Blizzard publishes no replacement feed.
    # Turn it on with a working BLIZZARD_NEWS_RSS_URL if one appears.
    blizzard_news_enabled: bool = False
    blizzard_news_rss_url: str = (
        "https://news.blizzard.com/en-us/world-of-warcraft/rss"
    )

    # Raider.IO Mythic+ feed (off by default — it polls many characters).
    mplus_feed_enabled: bool = False
    mplus_alert_min_level: int = 18  # only announce timed keys at/above this
    mplus_feed_member_cap: int = 40  # bound API calls (raiders first)

    # Raid-Helper webhook receiver (POST /webhooks/raidhelper).
    raidhelper_webhook_secret: str | None = None  # shared secret to verify pushes
    raidhelper_default_channel_id: str | None = None  # event mirror destination
    raidhelper_api_key: str | None = None  # for API backfill (optional)
    raidhelper_server_id: str | None = None

    # WoW Audit raid reminders (needs WOWAUDIT_API_KEY).
    raid_reminder_enabled: bool = False
    raid_reminder_window_hours: float = 6.0  # remind when a raid is this close
    # WoW Audit reports raid times in the team's local timezone; ``raid_tz`` is
    # that zone as an IANA name, so it tracks DST correctly across the CET<->CEST
    # switch (a fixed UTC offset would be an hour wrong for half the year).
    raid_tz: str = "Europe/Paris"

    # Warcraft Logs live-prog feed (the Wipefest role; needs WCL creds).
    prog_feed_enabled: bool = False
    prog_alert_threshold: float = 30.0  # only announce pulls at/under this boss%

    # Raider.IO affixes feed — announces this week's M+ rotation.
    affixes_feed_enabled: bool = False
    # Raider.IO realm progression feed — monitors raid standings on home realm.
    # realm_progress_raids is a tuple of Raider.IO raid slugs to track. Left
    # empty (the default) the feed follows whichever raids are open right now,
    # per Raider.IO's raid catalog, so it moves to a new tier by itself; set
    # REALM_PROGRESS_RAIDS only to pin specific slugs.
    realm_progress_feed_enabled: bool = False
    realm_progress_raids: tuple[str, ...] = ()
    realm_progress_difficulty: str = "mythic"

    # Guild milestones feed: new boss kills, Mythic+ score thresholds and
    # level-cap dings, detected from the data the sync already stores (no API
    # of its own). Off by default.
    milestones_feed_enabled: bool = False

    # YouTube channel uploads (keyless Atom feed per channel). Off until at least
    # one channel id is configured.
    youtube_feed_enabled: bool = False
    youtube_channel_ids: tuple[str, ...] = ()

    # WoWProgress guild-ranking feed (their JSON Data Export; no RSS exists).
    # Announces our guild's world/realm rank movement. Off by default.
    # wowprogress_rating optionally pins a tier/rating (e.g. "tier35"); unset =
    # the overall rank.
    wowprogress_feed_enabled: bool = False
    wowprogress_rating: str | None = None

    # --- Living boards ------------------------------------------------------
    # Re-render bot-owned board messages every N minutes (0 = boards off).
    board_refresh_minutes: int = 0
    # Recurring refresh of the active key-runners' M+ scores, then nudge the
    # boards. Bounded by mplus_feed_member_cap. 0 = off.
    score_refresh_minutes: int = 0

    # Digest flush interval (hours). Digest-mode rules buffer events until the
    # flush loop fires; 0 disables automatic flushing (manual /feed digest only).
    digest_flush_hours: int = 168  # default: once a week

    # --- Posting guardrail (deny-by-default; see posting.PostGate) ----------
    # "off" posts nothing; "test" redirects every post to test_channel_id;
    # "live" lets promoted surfaces reach their real channel.
    posting_mode: str = "off"
    # The confirmed sandbox channel that test/un-promoted posts land in.
    test_channel_id: str | None = None

    # --- Onboarding journey (People + the append-only events log) -----------
    # Master switch. On, the bot asks Discord for the Server Members intent
    # (which must also be switched on in the developer portal) and records
    # joins, leaves and role changes. Off (the default), nothing changes.
    journey_enabled: bool = False
    # Forget a person (and their events) this many days after they left.
    journey_retention_days: int = 180
    # Who may press the journey buttons and run /journey: these role names,
    # plus the GM (gm_discord_id).
    journey_staff_roles: tuple[str, ...] = ("Flamekeeper", "Officer", "GM")
    # The ONLY roles Calcifer may add or remove, by name. Anything else is
    # refused in code even where Discord's role order would allow it.
    journey_role_allowlist: tuple[str, ...] = ("Ashes", "Visitor")
    # Roles that mean "this person has been placed". A member holding none of
    # them is unplaced. The ones also on the allow-list get a "Set <role>" button.
    journey_rank_roles: tuple[str, ...] = ("Ashes", "Visitor")
    # Interest roles members pick for themselves (Discord Onboarding / Channels
    # & Roles). Shown as "Picked" on cards; empty until they exist.
    journey_interest_roles: tuple[str, ...] = ()
    # Friendly names for invite codes: (("storefront02", "Storefronts"), ...).
    journey_invite_labels: tuple[tuple[str, str], ...] = ()
    # The daily nudge: one staff post a day listing who has not been greeted,
    # placed or checked in on. The time is HH:MM on the UK clock (Europe/London).
    journey_nudge_enabled: bool = False
    journey_nudge_time: str = "18:00"
    # Welcome cards: one staff card per join, posted to the front-door channel.
    welcome_cards_enabled: bool = False
    # The private staff channel (#front-door) the journey's surfaces live in.
    front_door_channel_id: str | None = None
    # Boot stage of the front-door surfaces: "test" keeps them in the test
    # channel even when posting is live, until `/posting front-door` promotes
    # them. Deliberately not an env var: promotion is a person's decision.
    front_door_stage: str = "test"

    # Per-storefront invites (/invites): one permanent invite per place the
    # guild is listed, so a join can be traced to where it came from.
    storefront_invites_enabled: bool = False
    # The channel new invites land people in (#rules-and-info). Channel ID.
    invite_channel_id: str | None = None
    # One invite is made per label here.
    invite_storefronts: tuple[str, ...] = (
        "Raider.IO", "Warcraft Logs", "WoWProgress", "Guilds of WoW",
        "Linktree", "In game",
    )

    # Channels bridged to in-game chat (a post there echoes into /guild).
    # The posting guardrail refuses to send anything to these, in every mode.
    game_linked_channel_ids: tuple[str, ...] = ()

    # A daily copy of the database into ``backups/`` next to it (the newest 14
    # are kept). On by default: the file holds links, notes and the journey log,
    # which no API can rebuild.
    backups_enabled: bool = True

    # Status report (status.py): counts and states, pushed outbound to a
    # key-value store in the GM's own Apify account. Off until a token is set.
    status_push_token: str | None = None
    status_push_store: str = "calcifer-status"
    status_push_minutes: int = 5
    # The deployed commit, filled in by deploy.sh.
    version: str | None = None

    # Numeric settings that were set but could not be read as a number. The
    # value falls back to its default (or None), so record the name for the
    # deploy preflight instead of failing silently.
    unparsed_env: tuple[str, ...] = ()

    @property
    def wowaudit_enabled(self) -> bool:
        return bool(self.wowaudit_api_key)

    @property
    def blizzard_enabled(self) -> bool:
        return bool(self.blizzard_client_id and self.blizzard_client_secret)

    @property
    def warcraftlogs_enabled(self) -> bool:
        # The zone (raid tier) is auto-detected, so only credentials are needed.
        return bool(self.warcraftlogs_client_id and self.warcraftlogs_client_secret)

    @property
    def scout_credentials(self) -> bool:
        """The scout's parse-based discovery needs WCL creds + at least one zone."""
        return bool(
            self.warcraftlogs_client_id
            and self.warcraftlogs_client_secret
            and self.scout_zone_ids
        )

    @property
    def scout_zone_ids(self) -> tuple[int, ...]:
        """Tier zones for discovery + parse curve (newest is used for scanning)."""
        if self.warcraftlogs_zone_ids:
            return self.warcraftlogs_zone_ids
        return (self.warcraftlogs_zone_id,) if self.warcraftlogs_zone_id else ()

    @property
    def feeds_enabled(self) -> bool:
        """The feed loop runs only when polling is on and a destination exists."""
        return self.feed_poll_minutes > 0 and bool(self.feed_default_channel_id)

    @property
    def boards_enabled(self) -> bool:
        """The board refresh loop runs only when a refresh interval is set."""
        return self.board_refresh_minutes > 0

    @property
    def scores_enabled(self) -> bool:
        """The recurring M+ score refresh runs only when an interval is set."""
        return self.score_refresh_minutes > 0

    @property
    def status_push_enabled(self) -> bool:
        """The status report is sent only with a token and an interval."""
        return bool(self.status_push_token) and self.status_push_minutes > 0

    @property
    def journey_cards_enabled(self) -> bool:
        """Welcome cards need the journey itself (the listeners) to be on."""
        return self.journey_enabled and self.welcome_cards_enabled

    @property
    def journey_nudges_enabled(self) -> bool:
        """The nudge needs the journey itself (the log it reads) to be on."""
        return self.journey_enabled and self.journey_nudge_enabled

    @property
    def invite_labels(self) -> dict[str, str]:
        """Invite code -> friendly label."""
        return dict(self.journey_invite_labels)

    @property
    def journey_placement_roles(self) -> tuple[str, ...]:
        """The rank roles Calcifer is allowed to set: one button each."""
        allowed = {r.casefold() for r in self.journey_role_allowlist}
        return tuple(r for r in self.journey_rank_roles if r.casefold() in allowed)

    @property
    def raidhelper_channel(self) -> str | None:
        """Where Raid-Helper event mirrors go (its own channel or the default)."""
        return self.raidhelper_default_channel_id or self.feed_default_channel_id

    @property
    def raid_timezone(self) -> tzinfo:
        """The guild's server timezone for raid/event wall-clock times.

        Resolves the IANA zone name in ``raid_tz`` (Europe/Paris by default),
        which tracks DST correctly across the CET<->CEST switch, falling back to
        UTC only if the name is unknown. This is the single handle every
        time-anchored surface (raid reminders, and the Weekly Events /
        raid-night boards) resolves "this week" / "next raid" against, so
        nothing hardcodes an offset. A fixed offset, if ever wanted, is itself a
        zone name (e.g. ``Etc/GMT-2`` for UTC+2), so no separate knob is needed.
        """
        try:
            return ZoneInfo(self.raid_tz)
        except (ZoneInfoNotFoundError, ValueError):
            return timezone.utc

    @classmethod
    def from_env(cls) -> "Config":
        unparsed: list[str] = []

        def _int(name: str) -> int | None:
            raw = _clean(os.environ.get(name))
            if raw is None:
                return None
            try:
                return int(raw)
            except ValueError:
                if name not in unparsed:
                    unparsed.append(name)
                return None

        def _float(name: str) -> float | None:
            raw = _clean(os.environ.get(name))
            if raw is None:
                return None
            try:
                return float(raw)
            except ValueError:
                if name not in unparsed:
                    unparsed.append(name)
                return None

        def _int_or(name: str, default: int) -> int:
            """An integer setting where 0 is a real value: only *unset* (or
            unreadable) falls back to the default, unlike ``_int(name) or d``."""
            value = _int(name)
            return default if value is None else value

        def _str_list(name: str) -> tuple[str, ...]:
            raw = _clean(os.environ.get(name))
            if raw is None:
                return ()
            return tuple(p.strip() for p in raw.split(",") if p.strip())

        def _int_list(name: str) -> tuple[int, ...]:
            out: list[int] = []
            for part in _str_list(name):
                try:
                    out.append(int(part))
                except ValueError:
                    continue
            return tuple(out)

        def _pairs(name: str) -> tuple[tuple[str, str], ...]:
            """Parse ``KEY=Label,KEY2=Label two`` into pairs (bad parts skipped)."""
            out: list[tuple[str, str]] = []
            for part in _str_list(name):
                key, sep, label = part.partition("=")
                if sep and key.strip() and label.strip():
                    out.append((key.strip(), label.strip()))
            return tuple(out)

        def _bool(name: str, default: bool) -> bool:
            """Parse a boolean env var, case-insensitively (unset = default).

            Anything in the falsy set turns the flag off; everything else turns
            it on. Lowercasing matters: without it ``FALSE``/``No``/``Off`` would
            slip past the falsy set and read as *enabled*.
            """
            raw = _clean(os.environ.get(name))
            if raw is None:
                return default
            return raw.lower() not in {"0", "false", "no", "off"}

        return cls(
            discord_token=_clean(os.environ.get("DISCORD_TOKEN")),
            discord_guild_id=_int("DISCORD_GUILD_ID"),
            admin_role_name=_clean(os.environ.get("ADMIN_ROLE_NAME")) or "Officer",
            gm_discord_id=_int("GM_DISCORD_ID"),
            bot_commands_enabled=_bool("BOT_COMMANDS_ENABLED", True),
            guild_name=_clean(os.environ.get("GUILD_NAME")) or "From the Ashes",
            guild_realm=_clean(os.environ.get("GUILD_REALM")) or "hellfire",
            guild_region=(_clean(os.environ.get("GUILD_REGION")) or "eu").lower(),
            officer_rank_max=_int_or("OFFICER_RANK_MAX", 2),
            activity_window_days=_int("ACTIVITY_WINDOW_DAYS") or 14,
            enrich_max_age_hours=(
                _int("ENRICH_MAX_AGE_HOURS")
                if _int("ENRICH_MAX_AGE_HOURS") is not None
                else 12
            ),
            enrich_limit=_int("ENRICH_LIMIT") or 0,
            enrich_concurrency=_int("ENRICH_CONCURRENCY") or 2,
            database_path=_clean(os.environ.get("DATABASE_PATH")) or "ftabot.db",
            web_host=_clean(os.environ.get("WEB_HOST")) or "0.0.0.0",
            # Most hosts inject the port to bind via $PORT.
            web_port=_int("PORT") or _int("WEB_PORT") or 8080,
            sync_interval_minutes=_int("SYNC_INTERVAL_MINUTES") or 0,
            savedvars_upload_secret=_clean(os.environ.get("SAVEDVARS_UPLOAD_SECRET")),
            wowaudit_api_key=_clean(os.environ.get("WOWAUDIT_API_KEY")),
            wowaudit_base_url=(
                _clean(os.environ.get("WOWAUDIT_BASE_URL"))
                or "https://wowaudit.com/v1"
            ),
            blizzard_client_id=_clean(os.environ.get("BLIZZARD_CLIENT_ID")),
            blizzard_client_secret=_clean(os.environ.get("BLIZZARD_CLIENT_SECRET")),
            warcraftlogs_client_id=_clean(os.environ.get("WARCRAFTLOGS_CLIENT_ID")),
            warcraftlogs_client_secret=_clean(
                os.environ.get("WARCRAFTLOGS_CLIENT_SECRET")
            ),
            warcraftlogs_zone_id=_int("WARCRAFTLOGS_ZONE_ID"),
            warcraftlogs_zone_ids=_int_list("WARCRAFTLOGS_ZONE_IDS"),
            recruit_min_item_level=(
                _float("RECRUIT_MIN_ITEM_LEVEL")
                if _float("RECRUIT_MIN_ITEM_LEVEL") is not None
                else 275.0
            ),
            recruit_roles_open=(
                _str_list("RECRUIT_ROLES_OPEN") or ("TANK", "HEALER", "DPS")
            ),
            recruit_seasons=(
                _str_list("RECRUIT_SEASONS")
                or ("season-tww-3", "season-mn-1")
            ),
            recruit_weak_threshold=(
                _float("RECRUIT_WEAK_THRESHOLD")
                if _float("RECRUIT_WEAK_THRESHOLD") is not None
                else 0.4
            ),
            feed_poll_minutes=_int("FEED_POLL_MINUTES") or 0,
            feed_default_channel_id=_clean(os.environ.get("FEED_DEFAULT_CHANNEL_ID")),
            persona_tone=(_clean(os.environ.get("PERSONA_TONE")) or "light").lower(),
            wowhead_rss_url=(
                _clean(os.environ.get("WOWHEAD_RSS_URL"))
                or "https://www.wowhead.com/news/rss/all"
            ),
            wowhead_enabled=_bool("WOWHEAD_ENABLED", True),
            blizzard_news_enabled=_bool("BLIZZARD_NEWS_ENABLED", False),
            blizzard_news_rss_url=(
                _clean(os.environ.get("BLIZZARD_NEWS_RSS_URL"))
                or "https://news.blizzard.com/en-us/world-of-warcraft/rss"
            ),
            mplus_feed_enabled=_bool("MPLUS_FEED_ENABLED", False),
            mplus_alert_min_level=_int_or("MPLUS_ALERT_MIN_LEVEL", 18),
            mplus_feed_member_cap=_int("MPLUS_FEED_MEMBER_CAP") or 40,
            raidhelper_webhook_secret=_clean(os.environ.get("RAIDHELPER_WEBHOOK_SECRET")),
            raidhelper_default_channel_id=_clean(
                os.environ.get("RAIDHELPER_DEFAULT_CHANNEL_ID")
            ),
            raidhelper_api_key=_clean(os.environ.get("RAIDHELPER_API_KEY")),
            raidhelper_server_id=_clean(os.environ.get("RAIDHELPER_SERVER_ID")),
            raid_reminder_enabled=_bool("RAID_REMINDER_ENABLED", False),
            raid_reminder_window_hours=(
                _float("RAID_REMINDER_WINDOW_HOURS")
                if _float("RAID_REMINDER_WINDOW_HOURS") is not None
                else 6.0
            ),
            raid_tz=(_clean(os.environ.get("RAID_TZ")) or "Europe/Paris"),
            prog_feed_enabled=_bool("PROG_FEED_ENABLED", False),
            prog_alert_threshold=(
                _float("PROG_ALERT_THRESHOLD")
                if _float("PROG_ALERT_THRESHOLD") is not None
                else 30.0
            ),
            affixes_feed_enabled=_bool("AFFIXES_FEED_ENABLED", False),
            realm_progress_feed_enabled=_bool("REALM_PROGRESS_FEED_ENABLED", False),
            realm_progress_raids=_str_list("REALM_PROGRESS_RAIDS"),
            realm_progress_difficulty=(
                (_clean(os.environ.get("REALM_PROGRESS_DIFFICULTY")) or "mythic").lower()
            ),
            milestones_feed_enabled=_bool("MILESTONES_FEED_ENABLED", False),
            youtube_feed_enabled=_bool("YOUTUBE_FEED_ENABLED", False),
            youtube_channel_ids=_str_list("YOUTUBE_CHANNEL_IDS"),
            wowprogress_feed_enabled=_bool("WOWPROGRESS_FEED_ENABLED", False),
            wowprogress_rating=_clean(os.environ.get("WOWPROGRESS_RATING")),
            board_refresh_minutes=_int("BOARD_REFRESH_MINUTES") or 0,
            score_refresh_minutes=_int("SCORE_REFRESH_MINUTES") or 0,
            digest_flush_hours=(
                _int("DIGEST_FLUSH_HOURS")
                if _int("DIGEST_FLUSH_HOURS") is not None
                else 168
            ),
            posting_mode=(_clean(os.environ.get("POSTING_MODE")) or "off").lower(),
            test_channel_id=_clean(os.environ.get("TEST_CHANNEL_ID")),
            journey_enabled=_bool("JOURNEY_ENABLED", False),
            journey_retention_days=(
                _int("JOURNEY_RETENTION_DAYS")
                if _int("JOURNEY_RETENTION_DAYS") is not None
                else 180
            ),
            journey_staff_roles=(
                _str_list("JOURNEY_STAFF_ROLES") or ("Flamekeeper", "Officer", "GM")
            ),
            journey_role_allowlist=(
                _str_list("JOURNEY_ROLE_ALLOWLIST") or ("Ashes", "Visitor")
            ),
            journey_rank_roles=_str_list("JOURNEY_RANK_ROLES") or ("Ashes", "Visitor"),
            journey_interest_roles=_str_list("JOURNEY_INTEREST_ROLES"),
            journey_invite_labels=_pairs("JOURNEY_INVITE_LABELS"),
            journey_nudge_enabled=_bool("JOURNEY_NUDGE_ENABLED", False),
            journey_nudge_time=_clean(os.environ.get("JOURNEY_NUDGE_TIME")) or "18:00",
            welcome_cards_enabled=_bool("WELCOME_CARDS_ENABLED", False),
            front_door_channel_id=_clean(os.environ.get("FRONT_DOOR_CHANNEL_ID")),
            storefront_invites_enabled=_bool("STOREFRONT_INVITES_ENABLED", False),
            invite_channel_id=_clean(os.environ.get("INVITE_CHANNEL_ID")),
            invite_storefronts=(
                _str_list("INVITE_STOREFRONTS")
                or (
                    "Raider.IO", "Warcraft Logs", "WoWProgress", "Guilds of WoW",
                    "Linktree", "In game",
                )
            ),
            game_linked_channel_ids=_str_list("GAME_LINKED_CHANNEL_IDS"),
            backups_enabled=_bool("BACKUPS_ENABLED", True),
            status_push_token=_clean(os.environ.get("STATUS_PUSH_TOKEN")),
            status_push_store=(
                _clean(os.environ.get("STATUS_PUSH_STORE")) or "calcifer-status"
            ),
            status_push_minutes=_int_or("STATUS_PUSH_MINUTES", 5),
            version=_clean(os.environ.get("CALCIFER_VERSION")),
            unparsed_env=tuple(unparsed),
        )
