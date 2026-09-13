"""Where each person's alerts land, and how they get there.

On Telegram this layer wouldn't exist: whoever messages a bot has, by that
very act, opened a chat it can always write back to. Discord is the opposite —
a bot may only DM someone it shares a server with, and even then the user's
privacy settings can refuse it (error 50007). So every owner gets a
*destination*:

* their DM channel, the default, or
* a channel they picked with ``/here`` — which is also the escape hatch when
  DMs are closed, and the nicer option for a private server.

Destinations live in their own small file rather than inside ``Settings``,
because they apply to admins too (who share one ``Settings`` but each want
their own alerts) and because losing them is harmless: the bot falls back to
DMs.
"""

from __future__ import annotations

import logging
from pathlib import Path

import discord

from .store import StateStore

log = logging.getLogger(__name__)

# Outcome of one delivery attempt.
OK = "ok"
RETRY = "retry"
DROP = "drop"

DM = 0  # the "no channel bound, use a DM" sentinel


class Destinations:
    """``user_id -> channel_id`` (``DM`` when unset)."""

    def __init__(self, path: Path):
        self._state = StateStore(path)
        self._by_user: dict[int, int] = {}

    @classmethod
    def load(cls, path: Path) -> "Destinations":
        store = cls(path)
        raw = store._state.load()
        for uid, chan in (raw.get("destinations") or {}).items():
            try:
                store._by_user[int(uid)] = int(chan)
            except (TypeError, ValueError):
                log.warning("skipping malformed destination entry %r", uid)
        return store

    def save(self) -> None:
        self._state.save({
            "destinations": {str(u): c for u, c in self._by_user.items()}
        })

    def get(self, user_id: int) -> int:
        return self._by_user.get(user_id, DM)

    def set(self, user_id: int, channel_id: int) -> None:
        self._by_user[user_id] = channel_id
        self.save()

    def clear(self, user_id: int) -> None:
        """Go back to DMs."""
        self._by_user.pop(user_id, None)
        self.save()


async def _send_to_channel(client: discord.Client, channel_id: int,
                           embed: discord.Embed) -> str:
    channel = client.get_channel(channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden):
            log.warning("bound channel %s is gone or closed to us; "
                        "falling back to a DM", channel_id)
            return DROP
        except discord.HTTPException:
            return RETRY
    send = getattr(channel, "send", None)
    if send is None:  # a category or forum: nothing to post into
        log.warning("bound channel %s cannot receive messages", channel_id)
        return DROP
    try:
        await send(embed=embed)
    except (discord.Forbidden, discord.NotFound):
        return DROP
    except discord.HTTPException:
        return RETRY
    return OK


async def _send_dm(client: discord.Client, user_id: int,
                   embed: discord.Embed) -> str:
    user = client.get_user(user_id)
    if user is None:
        try:
            user = await client.fetch_user(user_id)
        except discord.NotFound:
            log.warning("no such Discord user %s; dropping alert", user_id)
            return DROP
        except discord.HTTPException:
            return RETRY
    try:
        await user.send(embed=embed)
    except discord.Forbidden:
        # 50007: we share no server with them, or they refuse DMs from server
        # members. Retrying would fail identically every time.
        log.warning("cannot DM %s (they must share a server with the bot and "
                    "allow DMs, or bind a channel with /here)", user_id)
        return DROP
    except discord.HTTPException:
        return RETRY
    return OK


async def deliver(client: discord.Client, user_id: int, channel_id: int,
                  embed: discord.Embed) -> str:
    """Send one alert, returning :data:`OK`, :data:`RETRY` or :data:`DROP`.

    A bound channel that has become unusable falls back to a DM for this one
    message: losing the channel must not silently swallow alerts, and the
    binding stays put so the operator can fix permissions without
    reconfiguring.
    """
    if channel_id:
        result = await _send_to_channel(client, channel_id, embed)
        if result != DROP:
            return result
    return await _send_dm(client, user_id, embed)
