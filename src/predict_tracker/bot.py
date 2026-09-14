"""The Discord client: command wiring, the polling timer and delivery.

Everything about *what* to alert on lives in ``tracker.py``; this module is
the Discord half — it owns the gateway connection, registers the commands,
runs the monitor on a timer and drains the outbox.

Delivery is queued rather than sent inline so detection and sending can't take
each other down: a poll that finds twelve alerts persists them first, and a
Discord hiccup only delays them.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

from . import commands as command_module
from . import views
from .config import Secrets, Settings
from .delivery import RETRY, deliver
from .detector import Alert
from .formatter import alert_embed
from .tracker import OUTBOX_MAX_AGE, Tracker

log = logging.getLogger(__name__)


class TrackerClient(discord.Client):
    def __init__(self, secrets: Secrets, settings: Settings, data_dir: Path):
        # We only ever send messages and answer interactions — interactions
        # arrive over the gateway regardless of intents — so the bot asks for
        # nothing privileged. ``guilds`` is kept purely so bound channels
        # resolve from cache instead of an HTTP call per alert.
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.secrets = secrets
        self.tracker = Tracker(secrets, settings, data_dir)
        self.tree = app_commands.CommandTree(
            self,
            # Usable in servers, in DMs with the bot, and in group DMs: the
            # configuration is personal, so it must be reachable from a
            # private conversation and not only from a server channel.
            # These must be the ``app_commands`` classes: ``discord`` exports
            # two others of the same name (the flag types read off an
            # application), and the tree only knows how to merge these.
            allowed_contexts=app_commands.AppCommandContext(
                guild=True, dm_channel=True, private_channel=True),
            allowed_installs=app_commands.AppInstallationType(
                guild=True, user=True),
        )

    # --- lifecycle --------------------------------------------------------

    async def setup_hook(self) -> None:
        # Registered before syncing so the approve/deny buttons in an old DM
        # keep working after a restart.
        self.add_dynamic_items(views.AccessDecision)
        command_module.register(self.tree)

        # One global registration, which is what makes the commands work in
        # every server *and* in DMs.
        try:
            await self.tree.sync()
        except discord.HTTPException:
            log.exception("could not sync global commands")

        if self.secrets.guild_id:
            # A server-scoped copy does not shadow the global one: Discord
            # offers both in the picker, so each command appears twice in that
            # server. Earlier builds registered such a copy, so the guild set
            # is emptied here rather than filled — syncing an empty tree is
            # how Discord is told to delete it.
            guild = discord.Object(id=self.secrets.guild_id)
            self.tree.clear_commands(guild=guild)
            try:
                await self.tree.sync(guild=guild)
            except discord.HTTPException:
                log.exception("could not clear the command copy in guild %s",
                              self.secrets.guild_id)

        self.apply_interval()
        self.monitor.start()

    async def on_ready(self) -> None:
        tracker = self.tracker
        actual = tracker.effective_interval()
        feeds, needed, allowed = tracker.rate_budget(actual)
        log.info(
            "connected as %s · %s · %d admin wallet(s) · %d private user(s) · "
            "every %ds · %d/%d req/min across %d feed(s)",
            self.user, self.secrets.network, len(tracker.settings.wallets),
            len(tracker.users.approved()), actual, needed, allowed, feeds,
        )

    async def close(self) -> None:
        self.monitor.cancel()
        await self.tracker.aclose()
        await super().close()

    def apply_interval(self) -> int:
        """Re-derive the poll interval and reschedule if it moved.

        Called after every tick, not only when someone runs ``/interval``:
        adding or removing a wallet changes what the rate limit allows, and
        the loop has to follow that on its own — otherwise the bot quietly
        overruns the quota and starts collecting 429s instead of alerts.
        """
        wanted = self.tracker.effective_interval()
        if int(self.monitor.seconds or 0) != wanted:
            log.info("polling every %ds (target %s, %d feed(s))", wanted,
                     self.tracker.settings.poll_interval or "auto",
                     self.tracker.feeds())
            self.monitor.change_interval(seconds=wanted)
        return wanted

    # --- the loop ---------------------------------------------------------

    @tasks.loop(seconds=45)
    async def monitor(self) -> None:
        try:
            await self.tracker.poll_once()
        except Exception:  # never let a transient error kill the timer
            log.exception("monitor tick failed")
            return
        await self._drain_outbox()
        self.apply_interval()

    @monitor.before_loop
    async def _before_monitor(self) -> None:
        await self.wait_until_ready()

    async def _drain_outbox(self) -> None:
        """Deliver queued alerts, oldest first within each recipient.

        Stopping a recipient at its first transient failure keeps their
        alerts in order and retried next tick — but one stuck destination
        (someone who closed their DMs) must never wedge delivery to everyone
        else, which a single shared FIFO would do.
        """
        tracker = self.tracker
        if not tracker.outbox:
            return
        now = int(time.time())

        groups: dict[int, list[dict]] = {}
        order: list[int] = []
        for item in tracker.outbox:
            user_id = item.get("user_id")
            if not isinstance(user_id, int):
                log.warning("dropping queued alert with no recipient: %r", item)
                continue
            if user_id not in groups:
                groups[user_id] = []
                order.append(user_id)
            groups[user_id].append(item)

        remaining: list[dict] = []
        for user_id in order:
            queue = groups[user_id]
            destination = tracker.destinations.get(user_id)
            while queue:
                item = queue[0]
                try:
                    alert = Alert(**item["alert"])
                except TypeError:
                    log.warning("dropping malformed queued alert: %r", item)
                    queue.pop(0)
                    continue
                if now - int(item.get("queued_ts", now)) > OUTBOX_MAX_AGE:
                    log.warning("giving up on undelivered alert for %s (%s)",
                                alert.wallet, alert.title)
                    queue.pop(0)
                    continue
                if await deliver(self, user_id, destination,
                                 alert_embed(alert)) == RETRY:
                    break
                queue.pop(0)  # delivered, or permanently undeliverable
            remaining.extend(queue)
        tracker.outbox[:] = remaining
        tracker.persist_state()
