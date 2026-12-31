"""The Aitherium side: the platform calendar, account links, and live-state events.

All three are plain HTTPS calls to fleet services with the shared internal key
(``X-Internal-Key`` from ``AITHER_INTERNAL_SECRET``), trusting the fleet CA. None
of them is required: an unset URL or key makes the client report "not configured"
and the engine records that as a sync error, never a silent success.

  PlatformCalendar  Genesis ``/v1/calendars``. The platform calendar is the source
                    of truth for an event's title and time. Platform-path calls name
                    the calendar owner with ``X-User-ID`` (how the MCP calendar tools
                    call it); the calendar is chosen by config, never by a member.
  AccountLinks      Identity ``/auth/internal/discord-link/status``: the Aitherium
                    account a Discord user linked, or "".
  LiveState         Flux/Pulse: one POST per change so workspace dashboards and the
                    phone see an RSVP the moment it happens.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional

DEFAULT_CA = "/etc/aither-ca.pem"
TAG_PREFIX = "awgather:"           # a calendar description line that names the event
COMMUNITY_TAG = "#gather"          # a calendar event carrying this becomes a community event
_CAL_RE = re.compile(r"^cal_[a-f0-9]{16}$")
_EV_RE = re.compile(r"^ev_[a-f0-9]{16}$")
_MCP_ONLY_HOSTS = frozenset({"mcp.aitherium.com", "gateway.aitherium.com"})
_MAX_PLATFORM_BYTES = 4 * 1024 * 1024

OPENER: List[Optional[Callable]] = [None]      # tests swap in a fake transport


class PlatformError(Exception):
    pass


def _validate_platform_url(url: str) -> str:
    sp = urllib.parse.urlsplit((url or "").strip())
    if sp.scheme.lower() not in ("http", "https"):
        raise PlatformError(f"refused non-http(s) platform URL: {url!r}")
    host = (sp.hostname or "").lower()
    if host in _MCP_ONLY_HOSTS or sp.port == 8182:
        raise PlatformError(
            f"refused MCP-only endpoint {url!r}; set AWGATHER_GENESIS_URL or AITHER_GENESIS_URL"
        )
    return url


@lru_cache(maxsize=4)
def _context(cafile: str) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=cafile or None)


def _tls() -> ssl.SSLContext:
    ca = (os.getenv("AWGATHER_CA_BUNDLE") or os.getenv("AWDISCORD_CA_BUNDLE")
          or (DEFAULT_CA if os.path.isfile(DEFAULT_CA) else ""))
    return _context(ca)


def call(method: str, url: str, body: Any = None, headers: Optional[Dict[str, str]] = None,
         timeout: float = 15.0) -> Any:
    _validate_platform_url(url)
    key = (os.getenv("AITHER_INTERNAL_SECRET") or "").strip()
    if not key:
        raise PlatformError("AITHER_INTERNAL_SECRET unset")
    h = {"X-Internal-Key": key, "X-Caller-Type": "platform", "X-Service-Name": "awgather",
         "Accept": "application/json"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    opener = OPENER[0] or urllib.request.urlopen
    try:
        with opener(req, timeout=timeout, context=_tls()) as resp:
            try:
                raw = resp.read(_MAX_PLATFORM_BYTES + 1)
            except TypeError:
                raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read(1024).decode("utf-8", "replace")[:200]
        raise PlatformError(f"HTTP {exc.code} {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise PlatformError(f"unreachable ({getattr(exc, 'reason', exc)})") from exc
    if len(raw) > _MAX_PLATFORM_BYTES:
        raise PlatformError("platform response exceeded 4 MiB limit")
    try:
        return json.loads(raw or b"null")
    except ValueError as exc:
        raise PlatformError(f"invalid JSON from platform: {exc}") from exc


def tag_line(event_id: str, link: str = "") -> str:
    return f"{TAG_PREFIX}{event_id}" + (f" {link}" if link else "")


def tagged_id(description: str) -> str:
    """The awgather id a calendar description names, or ''."""
    m = re.search(r"awgather:(gth_[a-f0-9]{12})", description or "")
    return m.group(1) if m else ""


class PlatformCalendar:
    def __init__(self, base: str = "", calendar_id: str = "", user_id: str = ""):
        self.base = (base or os.getenv("AWGATHER_GENESIS_URL")
                     or os.getenv("AWDISCORD_GENESIS_URL")
                     or os.getenv("AITHER_GENESIS_URL")
                     or "https://127.0.0.1:8001").rstrip("/")
        self.calendar_id = calendar_id or os.getenv("AWGATHER_CALENDAR_ID", "")
        self.user_id = user_id or os.getenv("AWGATHER_CALENDAR_USER", "")

    @property
    def configured(self) -> bool:
        return bool(_CAL_RE.match(self.calendar_id) and self.user_id)

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        if not self.configured:
            raise PlatformError("calendar not configured (AWGATHER_CALENDAR_ID/_USER)")
        return call(method, f"{self.base}/v1/calendars{path}", body,
                    headers={"X-User-ID": self.user_id})

    def create(self, title: str, start: str, end: str, description: str,
               location: str = "") -> dict:
        body = {"title": title[:200], "start_at": start, "end_at": end,
                "description": description[:4000], "all_day": False}
        if location:
            body["location"] = location[:200]
        out = self._call("POST", f"/{self.calendar_id}/events", body) or {}
        return out.get("event") or out

    def update(self, event_id: str, **fields: Any) -> dict:
        if not _EV_RE.match(event_id or ""):
            raise PlatformError("bad calendar event id")
        out = self._call("PATCH", f"/{self.calendar_id}/events/{event_id}", fields) or {}
        return out.get("event") or out

    def delete(self, event_id: str) -> None:
        if not _EV_RE.match(event_id or ""):
            raise PlatformError("bad calendar event id")
        self._call("DELETE", f"/{self.calendar_id}/events/{event_id}")

    def events(self, start: str, end: str) -> List[dict]:
        out = self._call("GET", f"/{self.calendar_id}/events?from={start[:10]}&to={end[:10]}")
        if isinstance(out, dict):
            return list(out.get("events") or [])
        return list(out or [])


class AccountLinks:
    """Discord id -> linked Aitherium account id ('' when unlinked), cached 10 min."""

    TTL_S = 600.0

    def __init__(self, base: str = ""):
        self.base = (base or os.getenv("AWGATHER_IDENTITY_URL")
                     or os.getenv("AWDISCORD_IDENTITY_URL")
                     or "https://127.0.0.1:8115").rstrip("/")
        self._cache: Dict[str, tuple] = {}

    def account_for(self, discord_id: str) -> str:
        hit = self._cache.get(discord_id)
        if hit and time.monotonic() - hit[1] < self.TTL_S:
            return hit[0]
        try:
            status = call("POST", f"{self.base}/auth/internal/discord-link/status",
                          {"discord_user_id": str(discord_id)}, timeout=8.0) or {}
        except PlatformError:
            return ""          # fail closed: unknown = not linked, not cached
        account = str(status.get("aither_user_id") or "") if status.get("linked") is True else ""
        self._cache[discord_id] = (account, time.monotonic())
        return account


class LiveState:
    """Emit ``awgather.*`` events to Flux so dashboards and phones update live."""

    def __init__(self, url: str = ""):
        self.url = (url or os.getenv("AWGATHER_FLUX_URL", "")).rstrip("/")

    def emit(self, kind: str, data: dict) -> bool:
        if not self.url:
            return False
        try:
            call("POST", f"{self.url}/emit", {"event_type": f"awgather.{kind}", "data": data,
                                              "source": "awgather"}, timeout=5.0)
            return True
        except PlatformError:
            return False
