"""The event record and its store.

One JSON file holds every event this node coordinates. Times are UTC ISO-8601
with a trailing ``Z``; ``tz`` is only how the event is SHOWN. Every write is a
read-modify-write under an exclusive lock on ``events.json.lock`` (``fcntl`` on
POSIX, ``msvcrt`` on Windows) plus a thread lock, and lands atomically (temp file
+ ``os.replace``), so the bot's clock and a CLI run in the same container never
lose each other's changes.
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

try:
    import fcntl
except ModuleNotFoundError:      # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ModuleNotFoundError:      # POSIX
    msvcrt = None  # type: ignore[assignment]

STATUSES = ("scheduled", "active", "completed", "cancelled")
RSVP_STATUSES = ("going", "maybe", "interested", "no")


def utc_iso(dt: datetime) -> str:
    """``2026-11-21T20:00:00Z`` for an aware datetime (naive = already UTC)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    """An aware UTC datetime from ISO-8601 (``Z`` or an offset; naive = UTC)."""
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def new_id() -> str:
    return "gth_" + secrets.token_hex(6)


@dataclass
class Rsvp:
    discord_id: str
    status: str = "going"
    account: str = ""            # linked Aitherium account id, "" when none
    reminders: bool = True       # False = opted out of DM reminders
    at: str = ""


@dataclass
class Event:
    id: str
    title: str
    start: str                   # UTC ISO
    end: str                     # UTC ISO
    description: str = ""
    tz: str = "UTC"
    guild: str = ""
    channel: str = ""            # the voice channel it happens in
    announce_channel: str = ""
    created_by: str = ""
    source: str = "awgather"     # awgather | discord | calendar
    status: str = "scheduled"
    discord_event_id: str = ""
    calendar_id: str = ""
    calendar_event_id: str = ""
    workspace_id: str = ""
    announce_message_id: str = ""
    recap_message_id: str = ""
    rsvps: Dict[str, Rsvp] = field(default_factory=dict)
    reminders_sent: Dict[str, List[str]] = field(default_factory=dict)   # kind -> user ids
    attendance: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # user -> seen
    sync_errors: Dict[str, str] = field(default_factory=dict)            # surface -> last error

    # -- derived -------------------------------------------------------------
    @property
    def start_dt(self) -> datetime:
        return parse_iso(self.start)

    @property
    def end_dt(self) -> datetime:
        return parse_iso(self.end)

    def going(self) -> List[Rsvp]:
        return [r for r in self.rsvps.values() if r.status in ("going", "maybe", "interested")]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Event":
        data = dict(data)
        rsvp_known = set(Rsvp.__dataclass_fields__)
        rsvps = {
            k: Rsvp(**{rk: rv for rk, rv in v.items() if rk in rsvp_known})
            for k, v in (data.pop("rsvps", None) or {}).items()
            if isinstance(v, dict)
        }
        known = set(cls.__dataclass_fields__)
        ev = cls(**{k: v for k, v in data.items() if k in known})
        ev.rsvps = rsvps
        return ev


def default_home() -> Path:
    env = os.getenv("AWGATHER_HOME", "").strip()
    if env:
        return Path(env)
    state = Path(os.getenv("AWDISCORD_STATE_DIR", "/state"))
    if state.is_dir() and os.access(state, os.W_OK):
        return state / "awgather"
    return Path.home() / ".awgather"


class EventStore:
    """Every event, keyed by id, in one JSON file."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else default_home() / "events.json"
        self._lock = threading.Lock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """This thread AND every other process holding the same store, one at a time."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(str(self.path) + ".lock", "a+b") as fh:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                elif msvcrt is not None:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)

    def _read(self) -> Dict[str, Event]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            # A corrupt store is LOUD: overwriting it would drop every RSVP.
            raise RuntimeError(f"awgather store {self.path} is not JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise RuntimeError(f"awgather store {self.path} is not a JSON object")
        raw_events = raw.get("events")
        if raw_events is None:
            return {}
        if not isinstance(raw_events, dict):
            raise RuntimeError(f"awgather store {self.path} has non-object events table")
        return {k: Event.from_dict(v) for k, v in raw_events.items() if isinstance(v, dict)}

    def _write(self, events: Dict[str, Event]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"version": 1, "events": {k: e.to_dict() for k, e in events.items()}},
                          indent=1, sort_keys=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".events.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def all(self) -> List[Event]:
        with self._lock:
            return sorted(self._read().values(), key=lambda e: e.start)

    def get(self, event_id: str) -> Optional[Event]:
        with self._lock:
            return self._read().get(event_id)

    def put(self, ev: Event) -> Event:
        with self._locked():
            events = self._read()
            events[ev.id] = ev
            self._write(events)
        return ev

    def update(self, event_id: str, fn: Callable[[Event], None]) -> Optional[Event]:
        """Read-modify-write one event under the lock; None when it is unknown."""
        with self._locked():
            events = self._read()
            ev = events.get(event_id)
            if ev is None:
                return None
            fn(ev)
            self._write(events)
            return ev

    def find(self, *, discord_event_id: str = "", calendar_event_id: str = "") -> Optional[Event]:
        for ev in self.all():
            if discord_event_id and ev.discord_event_id == discord_event_id:
                return ev
            if calendar_event_id and ev.calendar_event_id == calendar_event_id:
                return ev
        return None

    def upcoming(self, now: datetime, guild: str = "") -> List[Event]:
        return [e for e in self.all()
                if e.status in ("scheduled", "active") and e.end_dt > now
                and (not guild or e.guild == guild)]
