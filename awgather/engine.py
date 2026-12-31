"""The coordinator: create, RSVP, cancel, sync and the clock tick.

Every surface is injected, so the same engine runs inside the Discord bot (its
REST client and DM sender), in the CLI, and in tests with fakes:

    Gather(store, discord=DiscordEvents(rest), calendar=PlatformCalendar(),
           accounts=AccountLinks(), live=LiveState(), dm=send_dm, post=post)

Source of truth: the PLATFORM CALENDAR owns an event's title and time. A change
made there is pushed to Discord on the next ``sync``; an event created in Discord
or tagged ``#gather`` in the calendar is adopted, so creating in any one surface
makes it appear in all of them. RSVPs live here (a Discord "Interested" counts as
one), because neither Discord nor the calendar can hold a reminder opt-out.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from awgather import aitherium
from awgather.discord_events import (
    ACTIVE,
    CANCELED,
    COMPLETED,
    SCHEDULED,
    STATUS_NAMES,
    event_link,
    voice_event_body,
)
from awgather.model import Event, EventStore, Rsvp, new_id, parse_iso, utc_iso

log = logging.getLogger("awgather")

REMINDERS = (("24h", timedelta(hours=24)), ("15m", timedelta(minutes=15)))
ATTENDANCE_CAP = 50              # voice-state lookups per event per tick
SYNC_AHEAD = timedelta(days=90)

try:
    from zoneinfo import ZoneInfo
except ModuleNotFoundError:      # pragma: no cover - 3.8 or a stripped stdlib
    ZoneInfo = None  # type: ignore[assignment,misc]


def local_time(iso: str, tz: str) -> str:
    """``Sat Nov 21, 12:00 PM PST`` in the event's zone (UTC when it cannot load)."""
    dt = parse_iso(iso)
    zone: Any = timezone.utc
    if ZoneInfo is not None and tz and tz != "UTC":
        try:
            zone = ZoneInfo(tz)
        except Exception:  # noqa: BLE001 - no tzdata on this host: show UTC
            zone = timezone.utc
    local = dt.astimezone(zone)
    hour = local.strftime("%I:%M %p").lstrip("0")
    return f"{local.strftime('%a %b')} {local.day}, {hour} {local.tzname() or 'UTC'}"


class Gather:
    def __init__(self, store: EventStore, *, discord: Any = None, calendar: Any = None,
                 accounts: Any = None, live: Any = None,
                 dm: Optional[Callable[[str, dict], bool]] = None,
                 post: Optional[Callable[[str, dict], Optional[dict]]] = None,
                 optout_button: Optional[Callable[[str], dict]] = None,
                 default_channel: str = "",
                 calendar_guild: str = "",
                 clock: Optional[Callable[[], datetime]] = None):
        self.store = store
        self.discord = discord
        self.calendar = calendar
        self.accounts = accounts
        self.live = live
        self.dm = dm
        self.post = post
        self.optout_button = optout_button
        # A calendar event tagged #gather becomes an event in THIS guild's
        # default voice channel; with either unset, calendar-born events are ignored.
        self.default_channel = default_channel
        self.calendar_guild = calendar_guild
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # -- helpers ---------------------------------------------------------------
    def now(self) -> datetime:
        return self._clock()

    def link(self, ev: Event) -> str:
        return event_link(ev.guild, ev.discord_event_id) if ev.discord_event_id else ""

    def _emit(self, kind: str, ev: Event, **extra: Any) -> None:
        if self.live is None:
            return
        data = {"id": ev.id, "title": ev.title, "start": ev.start, "end": ev.end,
                "status": ev.status, "guild": ev.guild, "link": self.link(ev),
                "going": len(ev.going()), **extra}
        try:
            self.live.emit(kind, data)
        except Exception as exc:  # noqa: BLE001 - live state is best-effort, logged
            log.warning("awgather live emit %s failed: %s", kind, exc)

    def _calendar_description(self, ev: Event) -> str:
        parts = [ev.description.strip()]
        if self.link(ev):
            parts.append(f"Join on Discord: {self.link(ev)}")
        parts.append(aitherium.tag_line(ev.id))
        return "\n\n".join(p for p in parts if p)

    def _set_error(self, ev: Event, surface: str, err: str) -> None:
        def fn(e: Event) -> None:
            if err:
                e.sync_errors[surface] = err[:300]
            else:
                e.sync_errors.pop(surface, None)
        self.store.update(ev.id, fn)
        if err:
            ev.sync_errors[surface] = err[:300]
        else:
            ev.sync_errors.pop(surface, None)

    # -- pushes ------------------------------------------------------------------
    def push_discord(self, ev: Event) -> Event:
        if self.discord is None or not ev.guild:
            return ev
        body = voice_event_body(ev.title, ev.description, ev.start, ev.end, ev.channel)
        try:
            if ev.discord_event_id:
                self.discord.modify(ev.guild, ev.discord_event_id, body)
            else:
                made = self.discord.create(ev.guild, body)
                ev.discord_event_id = str(made["id"])
                self.store.update(ev.id, lambda e: setattr(e, "discord_event_id",
                                                           ev.discord_event_id))
            self._set_error(ev, "discord", "")
        except Exception as exc:  # noqa: BLE001 - recorded on the event, retried by sync
            self._set_error(ev, "discord", f"{type(exc).__name__}: {exc}")
        return ev

    def push_calendar(self, ev: Event) -> Event:
        if self.calendar is None:
            return ev
        location = f"Discord voice: {self.link(ev)}" if self.link(ev) else "Discord voice"
        try:
            desc = self._calendar_description(ev)
            if ev.calendar_event_id:
                self.calendar.update(ev.calendar_event_id, title=ev.title, start_at=ev.start,
                                     end_at=ev.end, description=desc)
            else:
                made = self.calendar.create(ev.title, ev.start, ev.end, desc, location)
                cal_id = str(made.get("id") or made.get("event_id") or "")
                ev.calendar_event_id = cal_id
                ev.calendar_id = str(made.get("calendar_id") or
                                     getattr(self.calendar, "calendar_id", ""))

                def fn(e: Event) -> None:
                    e.calendar_event_id, e.calendar_id = cal_id, ev.calendar_id
                self.store.update(ev.id, fn)
            self._set_error(ev, "calendar", "")
        except Exception as exc:  # noqa: BLE001 - recorded on the event, retried by sync
            self._set_error(ev, "calendar", f"{type(exc).__name__}: {exc}")
        return ev

    # -- verbs -------------------------------------------------------------------
    def create(self, title: str, start: str, end: str, *, guild: str, channel: str,
               description: str = "", tz: str = "UTC", created_by: str = "",
               announce_channel: str = "", workspace_id: str = "",
               source: str = "awgather") -> Event:
        if not (title or "").strip():
            raise ValueError("event title must not be empty")
        start_dt, end_dt = parse_iso(start), parse_iso(end)
        if end_dt <= start_dt:
            raise ValueError("the event must end after it starts")
        if start_dt <= self.now():
            raise ValueError("the event must start in the future")
        ev = Event(id=new_id(), title=title.strip()[:100], start=utc_iso(start_dt),
                   end=utc_iso(end_dt), description=description.strip(), tz=tz,
                   guild=str(guild), channel=str(channel), created_by=str(created_by),
                   announce_channel=str(announce_channel), workspace_id=workspace_id,
                   source=source)
        self.store.put(ev)
        self.push_discord(ev)
        self.push_calendar(ev)
        self._emit("created", ev)
        return self.store.get(ev.id) or ev

    def rsvp(self, event_id: str, discord_id: str, status: str = "going") -> Event:
        if status not in ("going", "maybe", "interested", "no"):
            raise ValueError(f"unknown RSVP {status!r}")
        account = ""
        if self.accounts is not None and status != "no":
            account = self.accounts.account_for(str(discord_id))

        def fn(e: Event) -> None:
            if e.status in ("cancelled", "completed"):
                raise ValueError(f"{e.title} is {e.status}")
            prev = e.rsvps.get(str(discord_id))
            e.rsvps[str(discord_id)] = Rsvp(
                discord_id=str(discord_id), status=status,
                account=account or (prev.account if prev else ""),
                reminders=prev.reminders if prev else True, at=utc_iso(self.now()))
        ev = self.store.update(event_id, fn)
        if ev is None:
            raise KeyError(event_id)
        self._emit("rsvp", ev, user=str(discord_id), rsvp=status, linked=bool(account))
        return ev

    def set_reminders(self, event_id: str, discord_id: str, on: bool) -> Optional[Event]:
        def fn(e: Event) -> None:
            r = e.rsvps.get(str(discord_id))
            if r is None:
                r = Rsvp(discord_id=str(discord_id), status="interested",
                         at=utc_iso(self.now()))
                e.rsvps[str(discord_id)] = r
            r.reminders = bool(on)
        return self.store.update(event_id, fn)

    def cancel(self, event_id: str, by: str = "") -> Event:
        ev = self.store.get(event_id)
        if ev is None:
            raise KeyError(event_id)
        if ev.discord_event_id and self.discord is not None:
            try:
                if ev.status == "active":
                    self.discord.set_status(ev.guild, ev.discord_event_id, COMPLETED)
                else:
                    self.discord.set_status(ev.guild, ev.discord_event_id, CANCELED)
            except Exception as exc:  # noqa: BLE001
                self._set_error(ev, "discord", f"cancel: {exc}")
        if ev.calendar_event_id and self.calendar is not None:
            try:
                self.calendar.delete(ev.calendar_event_id)
            except Exception as exc:  # noqa: BLE001
                self._set_error(ev, "calendar", f"cancel: {exc}")
        ev = self.store.update(event_id, lambda e: setattr(e, "status", "cancelled")) or ev
        if self.dm is not None:
            text = f"**{ev.title}** ({local_time(ev.start, ev.tz)}) was cancelled."
            for r in ev.going():
                self._send_dm(r.discord_id, {"content": text})
        self._emit("cancelled", ev, by=str(by))
        return ev

    # -- sync --------------------------------------------------------------------
    def sync(self, guild: str) -> Dict[str, List[str]]:
        """Reconcile Discord <-> store <-> calendar for one guild. Returns what moved."""
        moved: Dict[str, List[str]] = {"imported": [], "updated": [], "cancelled": [],
                                       "repushed": [], "rsvps": []}
        if self.discord is not None:
            self._sync_discord(guild, moved)
        if self.calendar is not None and getattr(self.calendar, "configured", True):
            self._sync_calendar(guild, moved)
        for ev in self.store.upcoming(self.now(), guild):
            if ev.sync_errors.get("discord") or (self.discord and not ev.discord_event_id):
                self.push_discord(ev)
                moved["repushed"].append(ev.id)
            if self.calendar is not None and getattr(self.calendar, "configured", True) and (
                    ev.sync_errors.get("calendar") or not ev.calendar_event_id):
                self.push_calendar(ev)
                moved["repushed"].append(ev.id)
        moved["repushed"] = sorted(set(moved["repushed"]))
        return moved

    def _sync_discord(self, guild: str, moved: Dict[str, List[str]]) -> None:
        try:
            listed = self.discord.list(guild)
        except Exception as exc:  # noqa: BLE001
            log.warning("awgather: discord list failed for %s: %s", guild, exc)
            return
        live = {str(d["id"]): d for d in listed}
        for d in listed:
            ev = self.store.find(discord_event_id=str(d["id"]))
            if ev is None:
                if d.get("status") not in (SCHEDULED, ACTIVE) or d.get("entity_type") != 2:
                    continue          # only upcoming voice events are adopted
                ev = Event(id=new_id(), title=str(d.get("name") or "Event")[:100],
                           start=utc_iso(parse_iso(d["scheduled_start_time"])),
                           end=utc_iso(parse_iso(d.get("scheduled_end_time")
                                                 or d["scheduled_start_time"])
                                       + (timedelta(0) if d.get("scheduled_end_time")
                                          else timedelta(hours=1))),
                           description=str(d.get("description") or ""), guild=guild,
                           channel=str(d.get("channel_id") or ""),
                           created_by=str(d.get("creator_id") or ""), source="discord",
                           discord_event_id=str(d["id"]),
                           status=STATUS_NAMES.get(d.get("status"), "scheduled"))
                self.store.put(ev)
                self.push_calendar(ev)
                moved["imported"].append(ev.id)
                self._emit("created", ev)
            elif d.get("status") == CANCELED and ev.status == "scheduled":
                self.store.update(ev.id, lambda e: setattr(e, "status", "cancelled"))
                if ev.calendar_event_id and self.calendar is not None:
                    try:
                        self.calendar.delete(ev.calendar_event_id)
                    except Exception as exc:  # noqa: BLE001
                        self._set_error(ev, "calendar", f"cancel: {exc}")
                moved["cancelled"].append(ev.id)
                continue
            if ev.status not in ("scheduled", "active"):
                continue
            try:
                for uid in self.discord.interested(guild, str(d["id"])):
                    if uid not in ev.rsvps:
                        self.rsvp(ev.id, uid, "interested")
                        moved["rsvps"].append(uid)
            except Exception as exc:  # noqa: BLE001
                log.warning("awgather: interested list failed for %s: %s", ev.id, exc)
        # A linked event Discord no longer has (deleted there) is re-created from
        # the platform record: the calendar is the source of truth.
        for ev in self.store.upcoming(self.now(), guild):
            if ev.discord_event_id and ev.discord_event_id not in live and ev.status == "scheduled":
                self.store.update(ev.id, lambda e: setattr(e, "discord_event_id", ""))
                ev.discord_event_id = ""

    def _sync_calendar(self, guild: str, moved: Dict[str, List[str]]) -> None:
        now = self.now()
        try:
            rows = self.calendar.events(utc_iso(now - timedelta(days=1)),
                                        utc_iso(now + SYNC_AHEAD))
        except Exception as exc:  # noqa: BLE001
            log.warning("awgather: calendar list failed: %s", exc)
            return
        seen = set()
        for row in rows:
            cal_id = str(row.get("id") or row.get("event_id") or "")
            desc = str(row.get("description") or "")
            gid = aitherium.tagged_id(desc)
            ev = self.store.get(gid) if gid else self.store.find(calendar_event_id=cal_id)
            if ev is None:
                if aitherium.COMMUNITY_TAG in desc and not gid:
                    adopted = self._adopt_calendar_row(row, guild, moved)
                    if adopted:
                        seen.add(adopted)
                continue
            seen.add(ev.id)
            if ev.guild != guild or ev.status != "scheduled":
                continue
            try:
                start_dt = parse_iso(str(row.get("start_at") or ev.start))
                end_dt = parse_iso(str(row.get("end_at") or ev.end))
            except ValueError as exc:
                log.warning(
                    "awgather: skipping calendar row %s with bad timestamp: %s", cal_id, exc
                )
                continue
            if end_dt <= start_dt:
                log.warning("awgather: skipping calendar row %s where end <= start", cal_id)
                continue
            start, end = utc_iso(start_dt), utc_iso(end_dt)
            title = str(row.get("title") or ev.title)[:100]
            if (start, end, title) != (ev.start, ev.end, ev.title):
                def fn(e: Event, s: str = start, en: str = end, t: str = title) -> None:
                    e.start, e.end, e.title = s, en, t
                    e.reminders_sent = {}     # a moved event earns its reminders again
                ev = self.store.update(ev.id, fn) or ev
                self.push_discord(ev)
                moved["updated"].append(ev.id)
                self._emit("updated", ev)
        horizon = now + SYNC_AHEAD
        for ev in self.store.upcoming(now, guild):
            if (ev.calendar_event_id and ev.id not in seen and ev.status == "scheduled"
                    and ev.start_dt < horizon):
                ev.calendar_event_id = ""              # gone from the source of truth
                self.store.update(ev.id, lambda e: setattr(e, "calendar_event_id", ""))
                self.cancel(ev.id, by="calendar")
                moved["cancelled"].append(ev.id)

    def _adopt_calendar_row(self, row: dict, guild: str,
                            moved: Dict[str, List[str]]) -> str:
        channel = self.default_channel
        if not channel or guild != self.calendar_guild:
            return ""                                 # nowhere (or not here) to hold it
        raw_start = row.get("start_at")
        if not raw_start:
            return ""
        try:
            start_dt = parse_iso(str(raw_start))
            raw_end = row.get("end_at")
            end_dt = parse_iso(str(raw_end)) if raw_end else start_dt + timedelta(hours=1)
        except ValueError as exc:
            log.warning("awgather: skipping #gather row with bad timestamp: %s", exc)
            return ""
        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(hours=1)
        ev = Event(id=new_id(), title=str(row.get("title") or "Event")[:100],
                   start=utc_iso(start_dt),
                   end=utc_iso(end_dt),
                   description=str(row.get("description") or "")
                   .replace(aitherium.COMMUNITY_TAG, "").strip(),
                   guild=guild, channel=channel, source="calendar",
                   calendar_event_id=str(row.get("id") or ""),
                   calendar_id=str(row.get("calendar_id") or ""))
        self.store.put(ev)
        self.push_discord(ev)
        self.push_calendar(ev)                        # writes the tag line back
        moved["imported"].append(ev.id)
        self._emit("created", ev)
        return ev.id

    # -- the clock ---------------------------------------------------------------
    def _send_dm(self, user: str, payload: dict) -> bool:
        if self.dm is None:
            return False
        try:
            return bool(self.dm(user, payload))
        except Exception as exc:  # noqa: BLE001 - a closed DM inbox answers 403
            log.info("awgather: DM to %s refused: %s", user, exc)
            return False

    def reminder_payload(self, ev: Event, kind: str) -> dict:
        when = "tomorrow" if kind == "24h" else "in 15 minutes"
        lines = [f"Reminder: **{ev.title}** starts {when} ({local_time(ev.start, ev.tz)})."]
        if self.link(ev):
            lines.append(f"Join here: {self.link(ev)}")
        payload: Dict[str, Any] = {"content": "\n".join(lines),
                                   "allowed_mentions": {"parse": []}}
        if self.optout_button is not None:
            payload["components"] = [{"type": 1, "components": [self.optout_button(ev.id)]}]
        return payload

    def tick(self) -> Dict[str, List[str]]:
        """One pass of the clock: reminders, start, attendance, finish + recap."""
        now = self.now()
        done: Dict[str, List[str]] = {"reminded": [], "started": [], "seen": [],
                                      "completed": []}
        for ev in self.store.upcoming(now):
            for kind, ahead in REMINDERS:
                if ev.status == "scheduled" and ev.start_dt - ahead <= now < ev.start_dt:
                    self._remind(ev, kind, done)
            if ev.status == "scheduled" and ev.start_dt <= now < ev.end_dt:
                self._start(ev, done)
            if ev.status == "active" or (ev.start_dt <= now < ev.end_dt):
                self._sample_attendance(ev, done)
        for ev in self.store.all():
            if ev.status in ("scheduled", "active") and ev.end_dt <= now:
                self._finish(ev, done)
        return done

    def _remind(self, ev: Event, kind: str, done: Dict[str, List[str]]) -> None:
        sent = set(ev.reminders_sent.get(kind, []))
        payload = self.reminder_payload(ev, kind)
        newly: List[str] = []
        for r in ev.going():
            if r.discord_id in sent or not r.reminders:
                continue
            self._send_dm(r.discord_id, payload)
            newly.append(r.discord_id)          # attempted once, never re-sent
        if newly:
            def fn(e: Event) -> None:
                e.reminders_sent.setdefault(kind, []).extend(newly)
            self.store.update(ev.id, fn)
            ev.reminders_sent.setdefault(kind, []).extend(newly)
            done["reminded"].extend(f"{ev.id}:{kind}:{u}" for u in newly)

    def _start(self, ev: Event, done: Dict[str, List[str]]) -> None:
        if ev.discord_event_id and self.discord is not None:
            try:
                self.discord.set_status(ev.guild, ev.discord_event_id, ACTIVE)
            except Exception as exc:  # noqa: BLE001
                self._set_error(ev, "discord", f"start: {exc}")
        self.store.update(ev.id, lambda e: setattr(e, "status", "active"))
        ev.status = "active"
        done["started"].append(ev.id)
        self._emit("started", ev)

    def _sample_attendance(self, ev: Event, done: Dict[str, List[str]]) -> None:
        if self.discord is None or not ev.channel:
            return
        stamp = utc_iso(self.now())
        seen: List[str] = []
        for uid in list(ev.rsvps)[:ATTENDANCE_CAP]:
            try:
                where = self.discord.voice_channel_of(ev.guild, uid)
            except Exception as exc:  # noqa: BLE001
                log.info("awgather: voice state %s failed: %s", uid, exc)
                continue
            if where == ev.channel:
                seen.append(uid)
        if not seen:
            return

        def fn(e: Event) -> None:
            for uid in seen:
                row = e.attendance.setdefault(uid, {"first_seen": stamp, "samples": 0})
                row["last_seen"] = stamp
                row["samples"] = int(row.get("samples", 0)) + 1
        self.store.update(ev.id, fn)
        done["seen"].extend(f"{ev.id}:{u}" for u in seen)

    def recap_text(self, ev: Event) -> str:
        came = sorted(ev.attendance)
        going = len(ev.going())
        lines = [f"**{ev.title}** recap"]
        if came:
            names = ", ".join(f"<@{u}>" for u in came[:40])
            lines.append(f"{len(came)} of {going} who signed up hung out in voice: {names}.")
        else:
            lines.append(f"{going} signed up. Thanks to everyone who dropped in.")
        nxt = [e for e in self.store.upcoming(self.now(), ev.guild) if e.id != ev.id]
        if nxt:
            n = nxt[0]
            lines.append(f"Next up: **{n.title}**, {local_time(n.start, n.tz)}"
                         + (f": {self.link(n)}" if self.link(n) else "."))
        return "\n".join(lines)

    def _finish(self, ev: Event, done: Dict[str, List[str]]) -> None:
        if ev.discord_event_id and self.discord is not None:
            try:
                code = COMPLETED if ev.status == "active" else CANCELED
                self.discord.set_status(ev.guild, ev.discord_event_id, code)
            except Exception as exc:  # noqa: BLE001
                self._set_error(ev, "discord", f"finish: {exc}")
        ev = self.store.update(ev.id, lambda e: setattr(e, "status", "completed")) or ev
        if ev.announce_channel and self.post is not None and not ev.recap_message_id:
            try:
                msg = self.post(ev.announce_channel, {"content": self.recap_text(ev),
                                                      "allowed_mentions": {"parse": []}})
                mid = str((msg or {}).get("id") or "")
                self.store.update(ev.id, lambda e: setattr(e, "recap_message_id", mid))
            except Exception as exc:  # noqa: BLE001
                self._set_error(ev, "recap", str(exc))
        done["completed"].append(ev.id)
        self._emit("completed", ev, attended=len(ev.attendance))


def wall_clock() -> datetime:
    return datetime.fromtimestamp(time.time(), timezone.utc)
