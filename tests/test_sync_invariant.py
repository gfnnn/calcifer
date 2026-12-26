"""End-to-end tests for ``sync_guild`` against a real temp-file database.

These cover the orchestration the old ``test_sync.py`` skipped (it only tested
the pure ``_build_snapshot`` helper). The headline guarantee verified here is
the codebase's central invariant: **a roster sync never overwrites
human-entered fields** (discord_id, is_main, notes, raid_team, officer_role).

Network is faked — ``ftabot.sync.RaiderIOClient`` is swapped for an in-memory
fake, and the optional WoW Audit / Blizzard / Warcraft Logs overlays stay off
because the default ``Config`` leaves their credentials unset.
"""

from __future__ import annotations

import copy

from ftabot import sync
from ftabot.config import Config
from ftabot.models import Member, WishlistItem
from ftabot.services.raiderio import RaiderIOError
from ftabot.sync import sync_guild


def _make_fake_rio(roster: list[Member], enrich_map: dict | None = None):
    """Build a drop-in ``RaiderIOClient`` replacement serving a fixed roster.

    ``sync_guild`` instantiates the client twice (roster fetch + enrichment),
    so the behaviour is encapsulated on the class rather than per-instance.
    """
    enrich_map = enrich_map or {}

    class _FakeRio:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def guild_members(self, name, realm, region):
            # Hand back deep copies so a sync run can't mutate the test's roster.
            return [copy.deepcopy(m) for m in roster]

        async def enrich_all(self, members, *, concurrency=3, on_batch=None):
            for m in members:
                for key, val in (enrich_map.get(m.character_name.lower()) or {}).items():
                    setattr(m, key, val)
            return members

    return _FakeRio


def _raising_rio(exc: Exception):
    class _BrokenRio:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *e):
            return False

        async def guild_members(self, name, realm, region):
            raise exc

    return _BrokenRio


def _roster() -> list[Member]:
    return [
        Member("Alpha", realm_slug="hellfire", region="eu", role="TANK",
               class_name="Warrior", item_level=600.0, mythic_plus_score=2500.0),
        Member("Bravo", realm_slug="hellfire", region="eu", role="HEALER",
               class_name="Priest", item_level=610.0, mythic_plus_score=2600.0),
    ]


async def test_sync_inserts_roster_and_snapshots(db, monkeypatch):
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(_roster()))
    result = await sync_guild(db, Config())

    assert result.error is None
    assert result.fetched == 2
    assert result.upserted == 2
    assert result.pruned == 0
    assert "Raider.IO" in result.sources
    assert result.health_score is not None  # a snapshot was computed + stored

    stored = {m.character_name: m for m in await db.all_members()}
    assert set(stored) == {"Alpha", "Bravo"}
    assert stored["Alpha"].item_level == 600.0
    assert stored["Alpha"].role == "TANK"


async def test_sync_preserves_manual_fields(db, monkeypatch):
    """The core invariant: re-syncing updates API fields but not human ones."""
    roster = _roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    await sync_guild(db, Config())

    alpha = await db.get_member("Alpha", "hellfire", "eu")
    bravo = await db.get_member("Bravo", "hellfire", "eu")
    # An officer hand-edits Alpha: links Discord, notes, raid team, makes it an
    # alt of Bravo, and assigns an officer responsibility.
    await db.set_discord_link(alpha.id, "discord-123")
    await db.set_note(alpha.id, "Reliable off-tank")
    await db.set_raid_team(alpha.id, "Team Cinder")
    await db.set_officer_role(alpha.id, "Loot")
    await db.set_main_alt(alpha.id, is_main=False, main_character_id=bravo.id)

    # A later roster sync brings fresh API stats for Alpha.
    roster[0].item_level = 655.0
    roster[0].mythic_plus_score = 3100.0
    await sync_guild(db, Config())

    refreshed = await db.get_member("Alpha", "hellfire", "eu")
    # API-owned fields updated...
    assert refreshed.item_level == 655.0
    assert refreshed.mythic_plus_score == 3100.0
    # ...human-owned fields untouched.
    assert refreshed.discord_id == "discord-123"
    assert refreshed.notes == "Reliable off-tank"
    assert refreshed.raid_team == "Team Cinder"
    assert refreshed.officer_role == "Loot"
    assert refreshed.is_main is False
    assert refreshed.main_character_id == bravo.id


async def test_sync_prunes_members_who_left(db, monkeypatch):
    roster = _roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    await sync_guild(db, Config())
    assert await db.count() == 2

    # Bravo leaves the guild — next roster only has Alpha.
    roster.pop()  # drop Bravo
    result = await sync_guild(db, Config())

    assert result.pruned == 1
    remaining = {m.character_name for m in await db.all_members()}
    assert remaining == {"Alpha"}


async def test_sync_no_prune_keeps_departed_members(db, monkeypatch):
    roster = _roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    await sync_guild(db, Config())

    roster.pop()  # Bravo leaves
    result = await sync_guild(db, Config(), prune=False)

    assert result.pruned == 0
    assert {m.character_name for m in await db.all_members()} == {"Alpha", "Bravo"}


async def test_empty_roster_fetch_does_not_wipe_table(db, monkeypatch):
    """A successful-but-empty roster fetch must never prune the whole table.

    Regression: if an upstream hiccup returns 0 members (a 200 with no usable
    ``members`` array, schema drift, a renamed guild), ``prune_missing([])``
    would delete every row, manual fields and all. The sync must protect the
    existing roster instead and recover on the next good fetch.
    """
    roster = _roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    await sync_guild(db, Config())
    alpha = await db.get_member("Alpha", "hellfire", "eu")
    await db.set_note(alpha.id, "do not lose me")
    assert await db.count() == 2

    # The upstream now returns an empty roster (no exception raised).
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio([]))
    result = await sync_guild(db, Config())  # prune defaults to True

    assert result.fetched == 0
    assert result.pruned == 0
    # The roster (and the human-entered note) survives the bad fetch.
    assert await db.count() == 2
    preserved = await db.get_member("Alpha", "hellfire", "eu")
    assert preserved.notes == "do not lose me"


async def test_sync_roster_failure_returns_error_without_writing(db, monkeypatch):
    monkeypatch.setattr(
        sync, "RaiderIOClient", _raising_rio(RaiderIOError("roster down"))
    )
    result = await sync_guild(db, Config())

    assert result.error is not None
    assert "roster down" in result.error
    assert result.summary().startswith("Sync failed")
    # A failed roster fetch is fatal before any persistence happens.
    assert await db.count() == 0


async def test_sync_enriches_when_roster_lacks_stats(db, monkeypatch):
    """A bare roster (name/class only) is filled in by the enrichment step."""
    bare = [Member("Cinder", realm_slug="hellfire", region="eu", class_name="Mage")]
    enrich_map = {"cinder": {"item_level": 640.0, "mythic_plus_score": 2900.0,
                             "role": "DPS"}}
    monkeypatch.setattr(
        sync, "RaiderIOClient", _make_fake_rio(bare, enrich_map=enrich_map)
    )
    # enrich_max_age_hours=0 => always enrich (no freshness skip).
    result = await sync_guild(db, Config(enrich_max_age_hours=0))

    assert result.enriched == 1
    stored = await db.get_member("Cinder", "hellfire", "eu")
    assert stored.item_level == 640.0
    assert stored.role == "DPS"


# --- full overlay path (WoW Audit + Blizzard + Warcraft Logs) ---------------


def _fake_wowaudit():
    class _FakeWA:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            return "Team Cinder"

        async def characters(self):
            return [Member("Alpha", realm_slug="hellfire", region="eu")]

        async def vault_slots(self):
            return {"alpha": 5}

        async def wishlists(self):
            return [WishlistItem("Alpha", realm_slug="hellfire", region="eu",
                                 item_id=1, item_name="Ashen Blade", is_bis=True)]

        async def recent_attendance(self):
            return [{"date": "2026-06-01", "instance": "Palace",
                     "difficulty": "Mythic",
                     "signups": [("Alpha", "present"), ("Bravo", "absent")]}]

        async def upcoming_raid_signups(self, *, tz=None, now=None):
            return {"date": "2026-06-10", "time": "20:00", "start": None,
                    "instance": "The Voidspire", "difficulty": "Mythic",
                    "signups": [("Alpha", "present"), ("Bravo", "tentative")]}

    return _FakeWA


def _fake_blizzard():
    class _FakeBZ:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def guild_roster(self, name, realm):
            return [("Alpha", "hellfire", 80, 1)]

        async def enrich_character(self, member):
            member.race = "Human"
            return member

    return _FakeBZ


def _fake_wcl():
    class _FakeWCL:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def enrich_character(self, member):
            member.best_parse_avg = 95.0
            return member

    return _FakeWCL


async def test_sync_full_overlay_persists_everything(db, monkeypatch):
    """Enable every optional source and verify the overlay data all lands."""
    roster = [Member("Alpha", realm_slug="hellfire", region="eu", role="TANK",
                      class_name="Warrior", item_level=600.0),
              Member("Bravo", realm_slug="hellfire", region="eu", role="DPS",
                     class_name="Rogue", item_level=610.0)]
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    monkeypatch.setattr(sync, "WowAuditClient", _fake_wowaudit())
    monkeypatch.setattr(sync, "BlizzardClient", _fake_blizzard())
    monkeypatch.setattr(sync, "WarcraftLogsClient", _fake_wcl())

    cfg = Config(
        wowaudit_api_key="k",
        blizzard_client_id="i", blizzard_client_secret="s",
        warcraftlogs_client_id="i", warcraftlogs_client_secret="s",
        enrich_max_age_hours=0,
    )
    result = await sync_guild(db, cfg)

    assert set(result.sources) == {
        "Raider.IO", "WoW Audit", "Blizzard", "Warcraft Logs"
    }
    assert result.raiders == 1
    assert result.wishlist_items == 1
    assert result.attendance_events == 1

    alpha = await db.get_member("Alpha", "hellfire", "eu")
    # raid_team is a *manual* column, so the sync never writes it; the WoW Audit
    # team lands in the sync-owned wowaudit_team and drives the effective team.
    assert alpha.raid_team is None
    assert alpha.wowaudit_team == "Team Cinder"
    assert alpha.effective_team == "Team Cinder"
    assert alpha.vault_slots_filled == 5       # WoW Audit vault overlay
    assert alpha.race == "Human"               # Blizzard enrichment
    assert alpha.best_parse_avg == 95.0        # Warcraft Logs enrichment
    assert alpha.guild_rank == 1               # Blizzard roster rank

    wishlist = await db.get_wishlist("Alpha")
    assert [w.item_name for w in wishlist] == ["Ashen Blade"]

    # The next raid's sign-ups are stored for the team-chemistry roster view.
    state = await db.roster_signups()
    assert state["raid"]["instance"] == "The Voidspire"
    assert {s["name"] for s in state["signups"]} == {"Alpha", "Bravo"}


async def test_sync_wowaudit_overlay_failure_is_non_fatal(db, monkeypatch):
    """A broken WoW Audit overlay is logged and skipped, not fatal."""
    roster = _roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))

    class _BrokenWA:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            raise RuntimeError("wowaudit down")

    monkeypatch.setattr(sync, "WowAuditClient", _BrokenWA)
    result = await sync_guild(db, Config(wowaudit_api_key="k"))

    # The roster still syncs from Raider.IO; WoW Audit just drops out.
    assert result.error is None
    assert result.sources == ("Raider.IO",)
    assert await db.count() == 2


async def test_sync_wowaudit_partial_failure_keeps_working_endpoints(db, monkeypatch):
    """One failing WoW Audit endpoint must not drop the others (no cascade)."""
    roster = [Member("Alpha", realm_slug="hellfire", region="eu")]
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))

    class _PartialWA:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            return "Team Cinder"

        async def characters(self):
            return [Member("Alpha", realm_slug="hellfire", region="eu")]

        async def vault_slots(self):
            return {"alpha": 3}

        async def wishlists(self):
            raise RuntimeError("subscription tier has no wishlists")

        async def recent_attendance(self):
            return [{"date": "2026-06-01", "instance": "Palace",
                     "difficulty": "Mythic", "signups": [("Alpha", "present")]}]

        async def upcoming_raid_signups(self, *, tz=None, now=None):
            return None

    monkeypatch.setattr(sync, "WowAuditClient", _PartialWA)
    result = await sync_guild(db, Config(wowaudit_api_key="k", enrich_max_age_hours=0))

    assert result.error is None
    assert "WoW Audit" in result.sources       # it still answered
    assert result.raiders == 1                  # characters survived
    assert result.attendance_events == 1        # attendance survived
    assert result.wishlist_items == 0           # only wishlists dropped
    assert any("wishlists" in w for w in result.warnings)
    alpha = await db.get_member("Alpha", "hellfire", "eu")
    assert alpha.vault_slots_filled == 3        # vault survived


async def test_sync_wowaudit_empty_roster_is_flagged(db, monkeypatch):
    """A connected key that returns no characters is warned about, not silent —
    and crucially must NOT wipe existing tags (the wrong-key scenario)."""
    await db.upsert_synced(Member("Alpha", realm_slug="hellfire", region="eu",
                                  wowaudit_team="Progression"))
    roster = [Member("Alpha", realm_slug="hellfire", region="eu")]
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))

    class _EmptyWA:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            return "Wrong Team"

        async def characters(self):
            return []

        async def vault_slots(self):
            return {}

        async def wishlists(self):
            return []

        async def recent_attendance(self):
            return []

        async def upcoming_raid_signups(self, *, tz=None, now=None):
            return None

    monkeypatch.setattr(sync, "WowAuditClient", _EmptyWA)
    result = await sync_guild(db, Config(wowaudit_api_key="k"))

    assert result.raiders == 0
    assert "WoW Audit" in result.sources        # it answered, just empty
    assert any("0 characters" in w for w in result.warnings)
    # An empty roster must not nuke existing team tags.
    alpha = await db.get_member("Alpha", "hellfire", "eu")
    assert alpha.wowaudit_team == "Progression"


async def test_sync_wowaudit_characters_failure_not_mislabeled_empty(db, monkeypatch):
    """If /characters itself errors, warn about that — not a misleading '0 characters'."""
    roster = [Member("Alpha", realm_slug="hellfire", region="eu")]
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))

    class _CharsBrokenWA:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            return "Team Cinder"

        async def characters(self):
            raise RuntimeError("characters endpoint 500")

        async def vault_slots(self):
            return {}

        async def wishlists(self):
            return []

        async def recent_attendance(self):
            return []

        async def upcoming_raid_signups(self, *, tz=None, now=None):
            return None

    monkeypatch.setattr(sync, "WowAuditClient", _CharsBrokenWA)
    result = await sync_guild(db, Config(wowaudit_api_key="k"))

    assert result.raiders == 0
    assert "WoW Audit" in result.sources                 # team_name answered
    assert any("characters unavailable" in w for w in result.warnings)
    assert not any("0 characters" in w for w in result.warnings)


def _wa_roster(names):
    """A fake WoW Audit client whose /characters returns the given names."""
    class _WA:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            return "Progression"

        async def characters(self):
            return [Member(n, realm_slug="hellfire", region="eu") for n in names]

        async def vault_slots(self):
            return {}

        async def wishlists(self):
            return []

        async def recent_attendance(self):
            return []

        async def upcoming_raid_signups(self, *, tz=None, now=None):
            return None

    return _WA


async def test_sync_wowaudit_clears_dropped_team_member(db, monkeypatch):
    """A character dropped from the WoW Audit roster loses its stale team tag."""
    # Former raider already tagged in the DB, still in the guild roster.
    await db.upsert_synced(Member("Exraider", realm_slug="hellfire", region="eu",
                                  wowaudit_team="Progression"))
    roster = [Member("Exraider", realm_slug="hellfire", region="eu"),
              Member("Current", realm_slug="hellfire", region="eu")]
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    monkeypatch.setattr(sync, "WowAuditClient", _wa_roster(["Current"]))

    await sync_guild(db, Config(wowaudit_api_key="k"))

    ex = await db.get_member("Exraider", "hellfire", "eu")
    cur = await db.get_member("Current", "hellfire", "eu")
    assert ex.wowaudit_team is None             # stale tag reconciled away
    assert cur.wowaudit_team == "Progression"   # current raider keeps it


async def test_sync_wowaudit_keeps_tags_when_characters_fails(db, monkeypatch):
    """A failed /characters fetch must never wipe existing team tags."""
    await db.upsert_synced(Member("Exraider", realm_slug="hellfire", region="eu",
                                  wowaudit_team="Progression"))
    roster = [Member("Exraider", realm_slug="hellfire", region="eu")]
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))

    class _CharsBrokenWA:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            return "Progression"

        async def characters(self):
            raise RuntimeError("characters endpoint 500")

        async def vault_slots(self):
            return {}

        async def wishlists(self):
            return []

        async def recent_attendance(self):
            return []

        async def upcoming_raid_signups(self, *, tz=None, now=None):
            return None

    monkeypatch.setattr(sync, "WowAuditClient", _CharsBrokenWA)
    await sync_guild(db, Config(wowaudit_api_key="k"))

    ex = await db.get_member("Exraider", "hellfire", "eu")
    assert ex.wowaudit_team == "Progression"   # not cleared on a failed fetch


# --- prune guard: a bad fetch must never delete officer-entered data ---------


def _big_roster(n: int = 40) -> list[Member]:
    return [
        Member(f"Member{i:02d}", realm_slug="hellfire", region="eu", role="DPS",
               class_name="Mage")
        for i in range(n)
    ]


def _wa_with(characters: list[Member] | None):
    """A WoW Audit fake whose roster is ``characters`` (``None`` = it is down)."""

    class _WA:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def team_name(self):
            return "Cinder"

        async def characters(self):
            if characters is None:
                raise RuntimeError("wowaudit down")
            return [copy.deepcopy(m) for m in characters]

        async def vault_slots(self):
            return {}

        async def wishlists(self):
            return []

        async def recent_attendance(self):
            return []

        async def upcoming_raid_signups(self, *, tz=None, now=None):
            return None

    return _WA


async def test_partial_roster_does_not_prune_most_of_the_guild(db, monkeypatch):
    roster = _big_roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    await sync_guild(db, Config())
    noted = await db.get_member("Member30", "hellfire", "eu")
    await db.set_note(noted.id, "officer note")
    await db.set_discord_link(noted.id, "555")

    del roster[3:]  # Raider.IO hands back 3 of 40
    result = await sync_guild(db, Config())

    assert result.pruned == 0
    assert await db.count() == 40
    survivor = await db.get_member("Member30", "hellfire", "eu")
    assert (survivor.notes, survivor.discord_id) == ("officer note", "555")
    assert any("37 of 40" in w for w in result.warnings)


async def test_force_prune_removes_a_large_share_on_request(db, monkeypatch):
    roster = _big_roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    await sync_guild(db, Config())

    del roster[3:]
    result = await sync_guild(db, Config(), force_prune=True)

    assert result.pruned == 37
    assert await db.count() == 3


async def test_a_few_departures_from_a_large_guild_are_still_pruned(db, monkeypatch):
    roster = _big_roster()
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(roster))
    await sync_guild(db, Config())

    del roster[36:]  # four people left
    result = await sync_guild(db, Config())

    assert result.pruned == 4
    assert await db.count() == 36
    assert result.warnings == ()


async def test_wowaudit_outage_keeps_its_cross_realm_raiders(db, monkeypatch):
    # A raider WoW Audit knows but Raider.IO's guild roster does not (cross
    # realm) only reaches the sync through WoW Audit. One failed WoW Audit
    # call must not delete them, and their manual fields, as "left the guild".
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(_roster()))
    cross = [Member("Crossrealm", class_name="Mage", role="DPS")]
    cfg = Config(wowaudit_api_key="k")

    monkeypatch.setattr(sync, "WowAuditClient", _wa_with(cross))
    await sync_guild(db, cfg)
    raider = await db.get_member("Crossrealm", "hellfire", "eu")
    await db.set_note(raider.id, "trial ends 1 Feb")

    monkeypatch.setattr(sync, "WowAuditClient", _wa_with(None))
    result = await sync_guild(db, cfg)

    assert result.pruned == 0
    kept = await db.get_member("Crossrealm", "hellfire", "eu")
    assert kept is not None and kept.notes == "trial ends 1 Feb"


async def test_raider_dropped_from_wowaudit_is_pruned_once_it_answers(db, monkeypatch):
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(_roster()))
    cfg = Config(wowaudit_api_key="k")
    monkeypatch.setattr(
        sync, "WowAuditClient",
        _wa_with([Member("Alpha"), Member("Crossrealm", class_name="Mage")]),
    )
    await sync_guild(db, cfg)
    assert await db.get_member("Crossrealm", "hellfire", "eu") is not None

    # WoW Audit answers with a real roster that no longer has the raider.
    monkeypatch.setattr(sync, "WowAuditClient", _wa_with([Member("Alpha")]))
    result = await sync_guild(db, cfg)

    assert result.pruned == 1
    assert await db.get_member("Crossrealm", "hellfire", "eu") is None


# --- same name on two connected realms ---------------------------------------


def _namesakes() -> list[Member]:
    """Two guild members called Ember, on two connected realms."""
    return [
        Member("Ember", realm_slug="hellfire", region="eu", role="DPS", class_name="Mage"),
        Member("Ember", realm_slug="arathor", region="eu", role="TANK",
               class_name="Warrior"),
    ]


async def test_wowaudit_team_tag_lands_on_the_right_namesake(db, monkeypatch):
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(_namesakes()))
    raider = [Member("Ember", realm_slug="hellfire", region="eu")]
    monkeypatch.setattr(sync, "WowAuditClient", _wa_with(raider))

    result = await sync_guild(db, Config(wowaudit_api_key="k"))

    assert result.fetched == 2  # matched to the roster row, not added again
    assert (await db.get_member("Ember", "hellfire", "eu")).wowaudit_team == "Cinder"
    assert (await db.get_member("Ember", "arathor", "eu")).wowaudit_team is None


async def test_blizzard_rank_goes_to_each_namesake(db, monkeypatch):
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(_namesakes()))

    class _BZ:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def guild_roster(self, name, realm):
            return [("Ember", "hellfire", 80, 1), ("Ember", "arathor", 70, 5)]

        async def enrich_character(self, member):
            return None

    monkeypatch.setattr(sync, "BlizzardClient", _BZ)
    await sync_guild(
        db, Config(blizzard_client_id="id", blizzard_client_secret="secret")
    )

    officer = await db.get_member("Ember", "hellfire", "eu")
    alt = await db.get_member("Ember", "arathor", "eu")
    assert (officer.guild_rank, officer.level) == (1, 80)
    assert (alt.guild_rank, alt.level) == (5, 70)


async def test_a_new_namesake_is_enriched_even_when_the_other_is_fresh(db, monkeypatch):
    enriched: list[tuple[str, str]] = []

    def _rio(roster):
        base = _make_fake_rio(roster)

        class _Recording(base):
            async def enrich_all(self, members, *, concurrency=3, on_batch=None):
                for m in members:
                    enriched.append((m.character_name, m.realm_slug))
                    m.item_level = 600.0
                if on_batch:
                    await on_batch(list(members), len(members), len(members))
                return members

        return _Recording

    roster = _namesakes()
    monkeypatch.setattr(sync, "RaiderIOClient", _rio(roster[:1]))
    await sync_guild(db, Config())  # Ember-Hellfire is now freshly enriched
    enriched.clear()

    monkeypatch.setattr(sync, "RaiderIOClient", _rio(roster))
    await sync_guild(db, Config())

    assert enriched == [("Ember", "arathor")]


async def test_a_wowaudit_realm_spelled_differently_still_matches_by_name(db, monkeypatch):
    # The fallback that keeps today's behaviour: when a name is unique on the
    # roster, a realm the sources spell differently must not split one
    # character into two rows.
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(_roster()))
    raider = [Member("Alpha", realm_slug="Hellfire (EU)", region="eu")]
    monkeypatch.setattr(sync, "WowAuditClient", _wa_with(raider))

    result = await sync_guild(db, Config(wowaudit_api_key="k"))

    assert result.fetched == 2 and await db.count() == 2
    assert (await db.get_member("Alpha", "hellfire", "eu")).wowaudit_team == "Cinder"


async def test_a_stale_team_tag_on_a_namesake_is_cleared(db, monkeypatch):
    # Only Ember-Hellfire is on the WoW Audit team. A tag left on her namesake
    # must not survive just because the two share a name.
    await db.upsert_synced(
        Member("Ember", realm_slug="arathor", region="eu", wowaudit_team="Cinder")
    )
    monkeypatch.setattr(sync, "RaiderIOClient", _make_fake_rio(_namesakes()))
    raider = [Member("Ember", realm_slug="hellfire", region="eu")]
    monkeypatch.setattr(sync, "WowAuditClient", _wa_with(raider))

    await sync_guild(db, Config(wowaudit_api_key="k"))

    assert (await db.get_member("Ember", "hellfire", "eu")).wowaudit_team == "Cinder"
    assert (await db.get_member("Ember", "arathor", "eu")).wowaudit_team is None
