"""awgather engine: create, RSVP, sync both ways, the clock (reminders, start,
attendance, recap), cancel -- against in-memory Discord and calendar fakes."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from awgather import aitherium  # noqa: E402
from awgather._selftest import Clock, FakeDiscord, run  # noqa: E402
from awgather.discord_events import ACTIVE, CANCELED, COMPLETED, voice_event_body  # noqa: E402
from awgather.engine import Gather, local_time  # noqa: E402
from awgather.model import Event, EventStore, Rsvp, utc_iso  # noqa: E402

START = datetime(2026, 11, 21, 20, tzinfo=timezone.utc)


class FakeCalendar:
    configured = True
    calendar_id = "cal_0123456789abcdef"

    def __init__(self):
        self.rows = {}
        self.n = 0

    def create(self, title, start, end, description, location=""):
        self.n += 1
        eid = f"ev_{self.n:016x}"
        self.rows[eid] = {"id": eid, "title": title, "start_at": start, "end_at": end,
                          "description": description, "calendar_id": self.calendar_id}
        return self.rows[eid]

    def update(self, eid, **fields):
        self.rows[eid].update(fields)
        return self.rows[eid]

    def delete(self, eid):
        self.rows.pop(eid, None)

    def events(self, start, end):
        return list(self.rows.values())


class Links:
    def account_for(self, discord_id):
        return "acct_" + discord_id if discord_id == "linked" else ""


@pytest.fixture()
def world(tmp_path):
    clock = Clock(datetime(2026, 11, 15, 12, tzinfo=timezone.utc))
    d, cal = FakeDiscord(), FakeCalendar()
    dms, posts = [], []
    g = Gather(EventStore(tmp_path / "events.json"), discord=d, calendar=cal,
               accounts=Links(), dm=lambda u, p: dms.append((u, p)) or True,
               post=lambda c, p: posts.append((c, p)) or {"id": "recap1"},
               optout_button=lambda eid: {"type": 2, "custom_id": f"optout:{eid}"},
               default_channel="vc", calendar_guild="g", clock=clock)
    return g, d, cal, clock, dms, posts


def _make(g):
    return g.create("Community Hangout", utc_iso(START), utc_iso(START + timedelta(hours=2)),
                    guild="g", channel="vc", description="Come hang out.",
                    tz="America/Los_Angeles", announce_channel="ann")


def test_self_test_passes():
    assert run() == 0


def test_voice_body_is_guild_only_voice():
    body = voice_event_body("x" * 200, "d", "2026-11-21T20:00:00Z", "2026-11-21T22:00:00Z", "9")
    assert body["entity_type"] == 2 and body["privacy_level"] == 2
    assert len(body["name"]) == 100 and body["channel_id"] == "9"
    with pytest.raises(ValueError):
        voice_event_body("n", "d", "a", "b", "")


def test_create_appears_in_discord_and_calendar(world):
    g, d, cal, *_ = world
    ev = _make(g)
    assert ev.discord_event_id in d.events and ev.calendar_event_id in cal.rows
    desc = cal.rows[ev.calendar_event_id]["description"]
    assert aitherium.tagged_id(desc) == ev.id and g.link(ev) in desc
    assert ev.sync_errors == {}


def test_create_refuses_past_and_backwards(world):
    g = world[0]
    with pytest.raises(ValueError):
        g.create("t", "2026-11-01T00:00:00Z", "2026-11-01T01:00:00Z", guild="g", channel="v")
    with pytest.raises(ValueError):
        g.create("t", utc_iso(START), utc_iso(START - timedelta(hours=1)), guild="g",
                 channel="v")


def test_a_failing_surface_is_recorded_and_retried_by_sync(world):
    g, d, cal, *_ = world
    real = cal.create

    def boom(*a, **k):
        raise RuntimeError("genesis down")
    cal.create = boom
    ev = _make(g)
    assert "calendar" in ev.sync_errors and not ev.calendar_event_id
    cal.create = real
    g.sync("g")
    ev = g.store.get(ev.id)
    assert ev.calendar_event_id and "calendar" not in ev.sync_errors


def test_rsvp_links_an_aitherium_account(world):
    g = world[0]
    ev = _make(g)
    ev = g.rsvp(ev.id, "linked")
    assert ev.rsvps["linked"].account == "acct_linked"
    assert g.rsvp(ev.id, "anon").rsvps["anon"].account == ""
    with pytest.raises(ValueError):
        g.rsvp(ev.id, "x", "perhaps")


def test_calendar_is_the_source_of_truth_for_time(world):
    g, d, cal, *_ = world
    ev = _make(g)
    new_start = START + timedelta(hours=1)
    cal.update(ev.calendar_event_id, start_at=utc_iso(new_start),
               end_at=utc_iso(new_start + timedelta(hours=2)))
    moved = g.sync("g")
    assert ev.id in moved["updated"]
    assert d.events[ev.discord_event_id]["scheduled_start_time"] == utc_iso(new_start)


def test_deleted_from_calendar_cancels_everywhere(world):
    g, d, cal, _, dms, _ = world
    ev = _make(g)
    g.rsvp(ev.id, "u1")
    cal.delete(ev.calendar_event_id)
    g.sync("g")
    assert g.store.get(ev.id).status == "cancelled"
    assert d.events[ev.discord_event_id]["status"] == CANCELED
    assert [u for u, _ in dms] == ["u1"]


def test_discord_created_event_is_adopted_into_the_calendar(world):
    g, d, cal, *_ = world
    made = d.create("g", voice_event_body("Game night", "", utc_iso(START),
                                          utc_iso(START + timedelta(hours=1)), "vc"))
    moved = g.sync("g")
    ev = g.store.find(discord_event_id=made["id"])
    assert ev is not None and ev.id in moved["imported"] and ev.source == "discord"
    assert ev.calendar_event_id in cal.rows


def test_tagged_calendar_event_is_adopted_into_discord(world):
    g, d, cal, *_ = world
    row = cal.create("Office hours", utc_iso(START), utc_iso(START + timedelta(hours=1)),
                     "Bring questions #gather")
    g.sync("g")
    ev = g.store.find(calendar_event_id=row["id"])
    assert ev is not None and ev.discord_event_id in d.events and ev.channel == "vc"
    assert aitherium.tagged_id(cal.rows[row["id"]]["description"]) == ev.id
    g.sync("other-guild")                      # never adopted twice, never elsewhere
    assert len([e for e in g.store.all() if e.source == "calendar"]) == 1


def test_clock_reminds_starts_tracks_and_recaps(world):
    g, d, cal, clock, dms, posts = world
    ev = _make(g)
    g.rsvp(ev.id, "u1")
    g.rsvp(ev.id, "u2", "maybe")
    g.rsvp(ev.id, "u3", "no")
    g.set_reminders(ev.id, "u2", False)
    clock.now = START - timedelta(hours=20)
    g.tick()
    g.tick()
    assert [u for u, _ in dms] == ["u1"]
    assert dms[0][1]["components"][0]["components"][0]["custom_id"] == f"optout:{ev.id}"
    assert "tomorrow" in dms[0][1]["content"] and "PST" in dms[0][1]["content"]
    clock.now = START - timedelta(minutes=10)
    g.tick()
    assert len(dms) == 2 and "15 minutes" in dms[1][1]["content"]
    clock.now = START + timedelta(minutes=1)
    d.voice.update({"u1": "vc", "u2": "elsewhere"})
    g.tick()
    assert d.events[ev.discord_event_id]["status"] == ACTIVE
    assert list(g.store.get(ev.id).attendance) == ["u1"]
    clock.now = START + timedelta(hours=2, minutes=1)
    g.tick()
    g.tick()
    ev = g.store.get(ev.id)
    assert ev.status == "completed" and d.events[ev.discord_event_id]["status"] == COMPLETED
    assert len(posts) == 1 and posts[0][0] == "ann" and "<@u1>" in posts[0][1]["content"]
    assert posts[0][1]["allowed_mentions"] == {"parse": []}
    assert ev.recap_message_id == "recap1"


def test_moving_an_event_rearms_its_reminders(world):
    g, d, cal, clock, dms, _ = world
    ev = _make(g)
    g.rsvp(ev.id, "u1")
    clock.now = START - timedelta(hours=20)
    g.tick()
    later = START + timedelta(days=7)
    cal.update(ev.calendar_event_id, start_at=utc_iso(later),
               end_at=utc_iso(later + timedelta(hours=2)))
    g.sync("g")
    clock.now = later - timedelta(hours=20)
    g.tick()
    assert len(dms) == 2


def test_local_time_shows_the_event_zone():
    shown = local_time("2026-11-21T20:00:00Z", "America/Los_Angeles")
    assert shown.startswith("Sat Nov 21, 12:00 PM") or shown.endswith("UTC")
    assert local_time("2026-11-21T20:00:00Z", "Not/AZone").endswith("UTC")


def test_store_refuses_to_overwrite_corrupt_json(tmp_path):
    p = tmp_path / "events.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError):
        EventStore(p).all()


def _rsvp_many(path: str, prefix: str, n: int) -> None:
    store = EventStore(Path(path))
    for i in range(n):
        def fn(e, uid=f"{prefix}{i}"):
            e.rsvps[uid] = Rsvp(discord_id=uid)
        store.update("gth_000000000001", fn)


def test_two_processes_never_lose_each_others_writes(tmp_path):
    import multiprocessing

    p = tmp_path / "events.json"
    EventStore(p).put(Event(id="gth_000000000001", title="t", start=utc_iso(START),
                            end=utc_iso(START + timedelta(hours=1))))
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_rsvp_many, args=(str(p), tag, 25)) for tag in ("a", "b")]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(60)
    assert all(proc.exitcode == 0 for proc in procs)
    assert len(EventStore(p).get("gth_000000000001").rsvps) == 50


def test_create_refuses_empty_title(world):
    g = world[0]
    with pytest.raises(ValueError, match="title"):
        g.create(
            "   ", utc_iso(START), utc_iso(START + timedelta(hours=1)), guild="g", channel="vc"
        )


def test_adopt_calendar_event_defaults_missing_end_to_one_hour_and_skips_bad_dates(world):
    g, d, cal, *_ = world
    cal.rows["ev_bad0000000000001"] = {
        "id": "ev_bad0000000000001", "title": "Bad", "start_at": "not-a-date",
        "description": "#gather", "calendar_id": cal.calendar_id,
    }
    cal.rows["ev_good000000000002"] = {
        "id": "ev_good000000000002", "title": "No End", "start_at": utc_iso(START),
        "description": "#gather", "calendar_id": cal.calendar_id,
    }
    moved = g.sync("g")
    assert len(moved["imported"]) == 1
    ev = g.store.find(calendar_event_id="ev_good000000000002")
    assert ev is not None
    assert ev.end_dt == ev.start_dt + timedelta(hours=1)


def test_platform_genesis_contract_and_mcp_guard(monkeypatch):
    monkeypatch.delenv("AWGATHER_GENESIS_URL", raising=False)
    monkeypatch.delenv("AWDISCORD_GENESIS_URL", raising=False)
    monkeypatch.setenv("AITHER_GENESIS_URL", "https://genesis.example.com/")
    cal = aitherium.PlatformCalendar(calendar_id="cal_0123456789abcdef", user_id="u1")
    assert cal.base == "https://genesis.example.com"

    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "tok")
    for bad in ("https://mcp.aitherium.com/v1/calendars", "https://gateway.aitherium.com/x",
                "http://127.0.0.1:8182/x", "file:///etc/passwd"):
        with pytest.raises(aitherium.PlatformError):
            aitherium.call("GET", bad)


def test_store_rejects_non_object_json_and_ignores_unknown_rsvp_fields(tmp_path):
    p = tmp_path / "events.json"
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError):
        EventStore(p).all()

    ev = Event.from_dict({
        "id": "gth_000000000002", "title": "T", "start": utc_iso(START),
        "end": utc_iso(START + timedelta(hours=1)),
        "rsvps": {"u1": {"discord_id": "u1", "status": "going", "future_field": 123}},
    })
    assert ev.rsvps["u1"].status == "going"
