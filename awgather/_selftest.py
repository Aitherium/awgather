"""``awgather --self-test``: the engine against in-memory fakes, no network.

Exit 0 only when every check passed; a check that cannot run is a failure.
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from awgather.discord_events import ACTIVE, COMPLETED
from awgather.engine import Gather
from awgather.model import EventStore, utc_iso


class FakeDiscord:
    def __init__(self) -> None:
        self.events: Dict[str, dict] = {}
        self.voice: Dict[str, str] = {}
        self.interested_ids: List[str] = []
        self.n = 100

    def create(self, guild: str, body: dict) -> dict:
        self.n += 1
        row = dict(body, id=str(self.n), status=1, guild_id=guild)
        self.events[row["id"]] = row
        return row

    def modify(self, guild: str, eid: str, body: dict) -> dict:
        self.events[eid].update(body)
        return self.events[eid]

    def set_status(self, guild: str, eid: str, status: int) -> dict:
        return self.modify(guild, eid, {"status": status})

    def list(self, guild: str) -> List[dict]:
        return list(self.events.values())

    def interested(self, guild: str, eid: str) -> List[str]:
        return list(self.interested_ids)

    def voice_channel_of(self, guild: str, uid: str) -> Any:
        return self.voice.get(uid)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def run() -> int:
    failures: List[str] = []

    def check(name: str, ok: bool) -> None:
        print(("ok   " if ok else "FAIL ") + name)
        if not ok:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        clock = Clock(datetime(2026, 11, 20, 12, tzinfo=timezone.utc))
        d = FakeDiscord()
        dms: List[tuple] = []
        posts: List[tuple] = []
        g = Gather(EventStore(Path(tmp) / "e.json"), discord=d,
                   dm=lambda u, p: dms.append((u, p)) or True,
                   post=lambda c, p: posts.append((c, p)) or {"id": "m1"}, clock=clock)
        start = datetime(2026, 11, 21, 20, tzinfo=timezone.utc)
        ev = g.create("Hangout", utc_iso(start), utc_iso(start + timedelta(hours=2)),
                      guild="g", channel="vc", announce_channel="ann")
        check("create makes a Discord voice event", d.events[ev.discord_event_id]
              ["entity_type"] == 2)
        g.rsvp(ev.id, "u1")
        d.interested_ids = ["u2"]
        g.sync("g")
        check("Discord Interested becomes an RSVP", "u2" in g.store.get(ev.id).rsvps)
        g.set_reminders(ev.id, "u2", False)
        clock.now = start - timedelta(hours=23)
        g.tick()
        g.tick()
        check("24h reminder once, opted-out member skipped",
              [u for u, _ in dms] == ["u1"])
        clock.now = start + timedelta(minutes=5)
        d.voice["u1"] = "vc"
        g.tick()
        check("start marks the Discord event active", d.events[ev.discord_event_id]
              ["status"] == ACTIVE)
        check("attendance sees who is in the channel", "u1" in g.store.get(ev.id).attendance)
        clock.now = start + timedelta(hours=2, minutes=1)
        g.tick()
        check("finish completes and posts one recap",
              d.events[ev.discord_event_id]["status"] == COMPLETED and len(posts) == 1)
    print("awgather self-test:", "PASS" if not failures else f"FAIL ({len(failures)})")
    return 0 if not failures else 1
