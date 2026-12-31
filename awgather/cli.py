"""awgather: community events across Discord, the Aitherium calendar and your workspace.

    awgather create --guild G --channel C --title T --start ISO --end ISO [--tz Z]
    awgather list [--guild G] [--json]
    awgather rsvp EVENT_ID DISCORD_USER_ID [--status going|maybe|no]
    awgather cancel EVENT_ID
    awgather link EVENT_ID [--calendar-event ev_...] [--announce-message ID]
    awgather sync --guild G          reconcile Discord <-> calendar <-> the store
    awgather tick                    reminders, start, attendance, finish + recap
    awgather --self-test             prove the engine still works (no network)

The Discord side needs the bot token in DISCORD_BOT_TOKEN (or AWDISCORD_TOKEN);
the calendar side needs AWGATHER_CALENDAR_ID + AWGATHER_CALENDAR_USER and the
fleet internal key. Each surface that is not configured is reported, not faked.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, List, Optional

from awgather import __version__
from awgather.aitherium import AccountLinks, LiveState, PlatformCalendar
from awgather.discord_events import DiscordEvents, event_link
from awgather.engine import Gather, local_time
from awgather.model import EventStore

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://aitherium.com, 1.0)"


class RestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class BotRest:
    """The minimum Discord REST client: ``Authorization: Bot``, JSON in and out."""

    def __init__(self, token: str):
        if not token or token.startswith(("mfa.", "Bearer ")):
            raise SystemExit("awgather: a BOT token is required (DISCORD_BOT_TOKEN)")
        self._token = token

    def request(self, method: str, path: str, body: Any = None) -> Any:
        headers = {"Authorization": "Bot " + self._token, "User-Agent": USER_AGENT}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise RestError(exc.code, exc.read().decode("utf-8", "replace")[:300]) from exc
        return json.loads(raw) if raw else None


def _rest() -> Any:
    token = os.getenv("AWDISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or ""
    try:
        from awdiscord.rest import Rest  # the bot's own client when it is installed
        return Rest(token)
    except ImportError:
        return BotRest(token)


def build(with_discord: bool = True) -> Gather:
    rest = _rest() if with_discord else None
    discord = DiscordEvents(rest) if rest is not None else None
    cal = PlatformCalendar()

    def dm(user: str, payload: dict) -> bool:
        channel = rest.request("POST", "/users/@me/channels", {"recipient_id": user})
        rest.request("POST", f"/channels/{channel['id']}/messages", payload)
        return True

    def post(channel: str, payload: dict) -> dict:
        return rest.request("POST", f"/channels/{channel}/messages", payload)

    return Gather(EventStore(), discord=discord, calendar=cal if cal.configured else None,
                  accounts=AccountLinks(), live=LiveState(), dm=dm if rest else None,
                  post=post if rest else None,
                  default_channel=os.getenv("AWGATHER_DEFAULT_CHANNEL", ""),
                  calendar_guild=os.getenv("AWGATHER_CALENDAR_GUILD", ""))


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_create(a: argparse.Namespace) -> int:
    g = build()
    ev = g.create(a.title, a.start, a.end, guild=a.guild, channel=a.channel,
                  description=a.description, tz=a.tz, created_by=a.by,
                  announce_channel=a.announce_channel)
    _print({"id": ev.id, "discord_event_id": ev.discord_event_id, "link": g.link(ev),
            "calendar_event_id": ev.calendar_event_id, "sync_errors": ev.sync_errors})
    return 0 if ev.discord_event_id else 1


def cmd_list(a: argparse.Namespace) -> int:
    g = Gather(EventStore())
    rows = [e for e in g.store.all() if not a.guild or e.guild == a.guild]
    if a.json:
        _print([e.to_dict() for e in rows])
        return 0
    for e in rows:
        print(f"{e.id}  {e.status:<9} {local_time(e.start, e.tz):<28} {e.title}  "
              f"going={len(e.going())} {event_link(e.guild, e.discord_event_id)}")
    return 0


def cmd_rsvp(a: argparse.Namespace) -> int:
    ev = build(with_discord=False).rsvp(a.event, a.user, a.status)
    _print({"id": ev.id, "going": len(ev.going())})
    return 0


def cmd_cancel(a: argparse.Namespace) -> int:
    ev = build().cancel(a.event, by="cli")
    _print({"id": ev.id, "status": ev.status, "sync_errors": ev.sync_errors})
    return 0


def cmd_link(a: argparse.Namespace) -> int:
    store = EventStore()

    def fn(e: Any) -> None:
        if a.calendar_event:
            e.calendar_event_id = a.calendar_event
            e.sync_errors.pop("calendar", None)
        if a.calendar_id:
            e.calendar_id = a.calendar_id
        if a.announce_message:
            e.announce_message_id = a.announce_message
    ev = store.update(a.event, fn)
    if ev is None:
        print(f"awgather: no event {a.event}", file=sys.stderr)
        return 1
    _print(ev.to_dict())
    return 0


def cmd_sync(a: argparse.Namespace) -> int:
    _print(build().sync(a.guild))
    return 0


def cmd_tick(a: argparse.Namespace) -> int:
    _print(build().tick())
    return 0


def self_test() -> int:
    from awgather._selftest import run
    return run()


def main(argv: Optional[List[str]] = None) -> int:
    # GENERATED doctor intercept (gen_aw_doctor.py) -- do not edit
    _dv = locals().get("argv")
    if (_dv if _dv is not None else __import__("sys").argv[1:])[:1] == ["doctor"]:
        from ._doctor import report
        return report()
    # GENERATED repo-state intercept (gen_aw_doctor.py) -- do not edit
    try:
        from awgit import state as _aw_state
    except Exception:
        _aw_state = None
    if _aw_state is not None:
        _sv = locals().get("argv")
        if _aw_state.cli_banner(_sv if _sv is not None else __import__("sys").argv[1:]):
            return 0
    p = argparse.ArgumentParser(prog="awgather", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--self-test", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("create")
    s.add_argument("--guild", required=True)
    s.add_argument("--channel", required=True, help="voice channel id")
    s.add_argument("--title", required=True)
    s.add_argument("--start", required=True, help="ISO-8601, an offset or Z")
    s.add_argument("--end", required=True)
    s.add_argument("--description", default="")
    s.add_argument("--description-file", default="")
    s.add_argument("--tz", default="UTC")
    s.add_argument("--by", default="")
    s.add_argument("--announce-channel", default="")
    s.set_defaults(fn=cmd_create)
    s = sub.add_parser("list")
    s.add_argument("--guild", default="")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("rsvp")
    s.add_argument("event")
    s.add_argument("user")
    s.add_argument("--status", default="going", choices=["going", "maybe", "no"])
    s.set_defaults(fn=cmd_rsvp)
    s = sub.add_parser("cancel")
    s.add_argument("event")
    s.set_defaults(fn=cmd_cancel)
    s = sub.add_parser("link")
    s.add_argument("event")
    s.add_argument("--calendar-event", default="")
    s.add_argument("--calendar-id", default="")
    s.add_argument("--announce-message", default="")
    s.set_defaults(fn=cmd_link)
    s = sub.add_parser("sync")
    s.add_argument("--guild", required=True)
    s.set_defaults(fn=cmd_sync)
    sub.add_parser("tick").set_defaults(fn=cmd_tick)
    a = p.parse_args(argv)
    if a.self_test:
        return self_test()
    if not getattr(a, "fn", None):
        p.print_help()
        return 2
    try:
        if getattr(a, "description_file", ""):
            with open(a.description_file, encoding="utf-8") as fh:
                a.description = fh.read()
        return int(a.fn(a))
    except (ValueError, KeyError, OSError, RestError, urllib.error.URLError) as exc:
        print(f"awgather: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
