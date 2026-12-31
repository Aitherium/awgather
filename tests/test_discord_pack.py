"""The gather Discord pack (Library/packs/aitherium_gather) on a real awdiscord
PluginHost: /event create is staff-only, anyone RSVPs by command or button, the
reminder opt-out button works, and no command is refused by the host's loader."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_AITHEROS = Path(__file__).resolve().parents[3]
for p in (_AITHEROS / "packages" / "awdiscord", _AITHEROS / "packages" / "awgather"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

awdiscord = pytest.importorskip("awdiscord")

from awdiscord.dispatch import COMMAND, COMPONENT, DEFERRED  # noqa: E402
from awdiscord.plugins import PluginHost  # noqa: E402
from awdiscord.store import GuildStore  # noqa: E402
from awgather._selftest import Clock, FakeDiscord  # noqa: E402
from awgather.engine import Gather  # noqa: E402
from awgather.model import EventStore  # noqa: E402

PACK = _AITHEROS / "Library" / "packs" / "aitherium_gather"
if not (PACK / "__init__.py").is_file():
    pytest.skip(f"monorepo Discord pack not present at {PACK}", allow_module_level=True)
GUILD, STAFF, MEMBER = "1561399233846972457", "1", "2"
MANAGE_GUILD = str(1 << 5)


def _load():
    name = "gather_pack_under_test"
    if name + ".plugin" in sys.modules:
        return sys.modules[name + ".plugin"]
    spec = importlib.util.spec_from_file_location(
        name, PACK / "__init__.py", submodule_search_locations=[str(PACK)])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[name] = pkg
    spec.loader.exec_module(pkg)
    return sys.modules[name + ".plugin"]


mod = _load()


@pytest.fixture
def env(monkeypatch, tmp_path):
    clock = Clock(datetime(2026, 11, 15, 12, tzinfo=timezone.utc))
    d = FakeDiscord()
    g = Gather(EventStore(tmp_path / "events.json"), discord=d, clock=clock,
               optout_button=lambda eid: {"type": 2, "custom_id": mod._button(f"optout:{eid}")})
    monkeypatch.setattr(mod, "engine", lambda host: g)
    host = PluginHost(GuildStore(":memory:"), plugins=[mod.PLUGIN])
    host.set_enabled(GUILD, "gather", True)
    return host, g, d


def _cmd(sub, user=MEMBER, perms="0", **opts):
    options = [{"type": 1, "name": sub,
                "options": [{"name": k, "value": v} for k, v in opts.items()]}]
    return {"type": COMMAND, "id": "i", "token": "t", "guild_id": GUILD, "channel_id": "900",
            "member": {"user": {"id": user}, "permissions": perms},
            "data": {"name": "event", "options": options}}


def _button(custom_id, user=MEMBER):
    return {"type": COMPONENT, "id": "i", "token": "t", "guild_id": GUILD, "channel_id": "900",
            "member": {"user": {"id": user}, "permissions": "0"},
            "data": {"custom_id": custom_id, "component_type": 2}}


def _run(host, it):
    res = host.handle_button(it) if it["type"] == COMPONENT else host.handle(it)
    if res.response["type"] == DEFERRED:
        out = res.deferred()
        return out.get("content", ""), out
    return res.response["data"].get("content", ""), res.response["data"]


def test_commands_register():
    event = next(c for c in mod.PLUGIN.commands if c.name == "event")
    subs = {s.name: s for s in event.subcommands}
    assert set(subs) == {"create", "list", "rsvp", "reminders", "cancel"}
    assert subs["create"].admin and subs["cancel"].admin and not subs["rsvp"].admin


def test_parse_start_reads_local_time():
    got = mod.parse_start("2026-11-21 12:00", "America/Los_Angeles")
    assert got in (datetime(2026, 11, 21, 20, tzinfo=timezone.utc),
                   datetime(2026, 11, 21, 12, tzinfo=timezone.utc))   # no tzdata = UTC
    assert mod.parse_start("2026-11-21T20:00:00Z", "UTC") == datetime(
        2026, 11, 21, 20, tzinfo=timezone.utc)
    assert mod.parse_start("2026-11-21 15:00-05:00", "UTC") == datetime(
        2026, 11, 21, 20, tzinfo=timezone.utc)
    assert mod.parse_start("2026-11-21 20:00:30", "UTC") == datetime(
        2026, 11, 21, 20, 0, 30, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        mod.parse_start("next saturday", "UTC")


def test_member_cannot_create(env):
    host, g, d = env
    text, _ = _run(host, _cmd("create", title="x", start="2026-11-21 12:00", channel="vc"))
    assert not g.store.all() and not d.events
    assert text


def test_staff_create_then_member_rsvp_by_button_and_opt_out(env):
    host, g, d = env
    text, out = _run(host, _cmd("create", user=STAFF, perms=MANAGE_GUILD,
                                title="Community Hangout", start="2026-11-21T20:00:00Z",
                                channel="vc", hours=2))
    assert "Scheduled" in text
    ev = g.store.all()[0]
    assert d.events[ev.discord_event_id]["entity_type"] == 2
    going = out["components"][0]["components"][0]["custom_id"]
    text, _ = _run(host, _button(going))
    assert "going" in text and g.store.get(ev.id).rsvps[MEMBER].status == "going"
    text, _ = _run(host, _button(mod._button(f"optout:{ev.id}")))
    assert g.store.get(ev.id).rsvps[MEMBER].reminders is False


def test_rsvp_command_defaults_to_the_next_event(env):
    host, g, _ = env
    start = datetime(2026, 11, 21, 20, tzinfo=timezone.utc)
    ev = g.create("Hangout", start.isoformat(), (start + timedelta(hours=2)).isoformat(),
                  guild=GUILD, channel="vc")
    text, _ = _run(host, _cmd("rsvp", status="maybe"))
    assert "maybe" in text and g.store.get(ev.id).rsvps[MEMBER].status == "maybe"
    text, out = _run(host, _cmd("list"))
    assert "Hangout" in text and out["components"]
