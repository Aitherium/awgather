"""Discord guild scheduled events, through any client with ``request(method, path, body)``.

The bot's REST client (``awdiscord.rest.Rest``) fits: it sends ``Authorization:
Bot <token>`` and retries a 429. Nothing here holds a token.

Discord rules this module encodes (API v10):
  - entity_type 2 (VOICE) needs ``channel_id`` and no ``entity_metadata``;
    privacy_level 2 (GUILD_ONLY) is the only value Discord accepts.
  - status moves SCHEDULED(1) -> ACTIVE(2) -> COMPLETED(3), or SCHEDULED -> CANCELED(4).
    A voice event does not start by itself; the bot starts it at the start time.
  - the "Interested" list is ``GET .../users`` (paged, 100 at a time).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

ENTITY_STAGE, ENTITY_VOICE, ENTITY_EXTERNAL = 1, 2, 3
PRIVACY_GUILD_ONLY = 2
SCHEDULED, ACTIVE, COMPLETED, CANCELED = 1, 2, 3, 4
STATUS_NAMES = {SCHEDULED: "scheduled", ACTIVE: "active", COMPLETED: "completed",
                CANCELED: "cancelled"}
MAX_NAME, MAX_DESCRIPTION = 100, 1000


def event_link(guild_id: str, event_id: str) -> str:
    return f"https://discord.com/events/{guild_id}/{event_id}"


def voice_event_body(name: str, description: str, start_iso: str, end_iso: str,
                     channel_id: str) -> Dict[str, Any]:
    """The POST/PATCH body for a voice-channel event."""
    if not channel_id:
        raise ValueError("a voice event needs its channel id")
    return {"name": name[:MAX_NAME], "description": description[:MAX_DESCRIPTION],
            "scheduled_start_time": start_iso, "scheduled_end_time": end_iso,
            "privacy_level": PRIVACY_GUILD_ONLY, "entity_type": ENTITY_VOICE,
            "channel_id": str(channel_id)}


def _status_code(exc: BaseException) -> int:
    return int(getattr(exc, "status", 0) or 0)


class DiscordEvents:
    def __init__(self, rest: Any):
        self.rest = rest

    def create(self, guild_id: str, body: dict) -> dict:
        return self.rest.request("POST", f"/guilds/{guild_id}/scheduled-events", body)

    def get(self, guild_id: str, event_id: str) -> Optional[dict]:
        try:
            return self.rest.request(
                "GET", f"/guilds/{guild_id}/scheduled-events/{event_id}?with_user_count=true")
        except Exception as exc:  # noqa: BLE001 - 404 means it was deleted in Discord
            if _status_code(exc) == 404:
                return None
            raise

    def list(self, guild_id: str) -> List[dict]:
        return self.rest.request(
            "GET", f"/guilds/{guild_id}/scheduled-events?with_user_count=true") or []

    def modify(self, guild_id: str, event_id: str, body: dict) -> dict:
        return self.rest.request("PATCH", f"/guilds/{guild_id}/scheduled-events/{event_id}",
                                 body)

    def set_status(self, guild_id: str, event_id: str, status: int) -> dict:
        return self.modify(guild_id, event_id, {"status": status})

    def delete(self, guild_id: str, event_id: str) -> None:
        self.rest.request("DELETE", f"/guilds/{guild_id}/scheduled-events/{event_id}")

    def interested(self, guild_id: str, event_id: str, cap: int = 1000) -> List[str]:
        """Discord user ids that marked the event Interested (bots excluded)."""
        out: List[str] = []
        after = ""
        while len(out) < cap:
            path = f"/guilds/{guild_id}/scheduled-events/{event_id}/users?limit=100"
            if after:
                path += f"&after={after}"
            page = self.rest.request("GET", path) or []
            for row in page:
                user = row.get("user") or {}
                if user.get("id") and not user.get("bot"):
                    out.append(str(user["id"]))
            if len(page) < 100:
                break
            after = str((page[-1].get("user") or {}).get("id") or "")
            if not after:
                break
        return out

    def voice_channel_of(self, guild_id: str, user_id: str) -> Optional[str]:
        """The voice channel a member is in now, or None (not in voice answers 404)."""
        try:
            state = self.rest.request("GET", f"/guilds/{guild_id}/voice-states/{user_id}")
        except Exception as exc:  # noqa: BLE001
            if _status_code(exc) == 404:
                return None
            raise
        return str((state or {}).get("channel_id") or "") or None
