"""Slash commands.

Discord gives every command typed, validated parameters and an autocomplete
hook, so there are no guided "send me a number now" flows here — each setting
is one command with one argument, and ``/remove`` completes on the wallets you
actually track. Every reply is ephemeral: a person's wallet list and
thresholds are theirs, even when the command is run in a busy channel.
"""

from __future__ import annotations

import re
import time

import discord
from discord import app_commands

from . import panels, views
from .delivery import DM, OK, deliver
from .detector import Alert
from .formatter import alert_embed, short
from .tracker import (
    AUTO_INTERVAL,
    DENY_TEXT,
    MIN_POLL_INTERVAL,
    Access,
    Tracker,
    access_for,
    approve_user,
    is_admin,
    pause_wallet,
    resume_wallet,
    wallet_cap_error,
)

ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_MENTION_RE = re.compile(r"^<@!?(\d+)>$")


def _tracker(interaction: discord.Interaction) -> Tracker:
    return interaction.client.tracker  # type: ignore[attr-defined]


async def _send(interaction: discord.Interaction, content: str = "",
                embed: discord.Embed | None = None,
                view: discord.ui.View | None = None) -> None:
    await interaction.response.send_message(
        content=content or None, embed=embed,
        view=view or discord.utils.MISSING, ephemeral=True,
    )


async def _open_request(interaction: discord.Interaction,
                        tracker: Tracker) -> None:
    """First contact from someone new: sign them up, or ask an admin to."""
    user = interaction.user
    now = int(time.time())
    name = getattr(user, "global_name", None) or user.name
    if tracker.users.open_signup:
        tracker.users.create_pending(user.id, now, display_name=name, approved=True)
        approve_user(tracker, user.id)
        await _send(interaction, "✅ You're in. Welcome!",
                    embed=panels.help_embed())
        return
    tracker.users.create_pending(user.id, now, display_name=name, approved=False)
    await _send(interaction,
                "⏳ Request sent: an admin has to approve you before you can "
                "use the bot. You'll get a DM when they do.")
    await views.notify_admins_new_request(interaction.client, tracker,
                                          user.id, name)


async def guard(interaction: discord.Interaction) -> Access | None:
    """Resolve who's calling, opening an access request the first time."""
    tracker = _tracker(interaction)
    access, reason = access_for(tracker, interaction.user.id)
    if access is not None:
        return access
    if reason == "unknown":
        await _open_request(interaction, tracker)
        return None
    await _send(interaction, DENY_TEXT[reason])
    return None


async def guard_admin(interaction: discord.Interaction) -> Tracker | None:
    """Like :func:`guard`, but for commands scoped to the operator."""
    tracker = _tracker(interaction)
    if not is_admin(interaction.user.id, tracker):
        await _send(interaction, "⛔ Not authorised.")
        return None
    return tracker


async def _resolve_wallet(tracker: Tracker, raw: str) -> tuple[str, str] | str:
    """Parse an address or account name into ``(address, official_name)``.

    Returns an error message instead when it can't be resolved, so every
    entry point shares one implementation and one set of error strings — a
    divergent parser between call sites could silently defeat the
    shared-fetch dedup (e.g. differing address casing).
    """
    text = raw.strip()
    if not text:
        return "Send a wallet address."
    if text.lower().startswith("0x"):
        if not ADDR_RE.match(text):
            return "That doesn't look like a valid `0x…` address (40 hex characters)."
        addr = text.lower()
        # If the account is on the points leaderboard we know what it calls
        # itself, which beats an unnamed hex string when no label is given.
        return addr, tracker.client.name_for(addr)
    resolved = await tracker.client.resolve_name(text)
    if not resolved:
        return (f"No leaderboard account named “{discord.utils.escape_markdown(text)}”. "
                "predict.fun has no public user search, so only ranked accounts "
                "can be found by name — paste the `0x…` address instead.")
    addr, official = resolved
    if not ADDR_RE.match(addr):
        return "The leaderboard returned an unusable address for that name."
    return addr.lower(), official


def _shown(label: str, addr: str) -> str:
    return discord.utils.escape_markdown(label) if label else short(addr)


def _pace_note(tracker: Tracker) -> str | None:
    """Say so when one more feed has pushed the poll past its target.

    A wallet that starts costing requests again changes what the rate limit
    allows, so this is said up front rather than left for alerts to quietly
    start arriving later.
    """
    actual, target = tracker.effective_interval(), tracker.settings.poll_interval
    if target != AUTO_INTERVAL and actual > target:
        return (f"ℹ️ With {tracker.feeds()} feeds the bot now checks every "
                f"**{actual}s** instead of {target}s, to stay inside "
                f"Predict's rate limit.")
    return None


def _wallet_choices(interaction: discord.Interaction, current: str,
                    pick) -> list[app_commands.Choice[str]]:
    """Autocomplete over the caller's own wallets, narrowed by ``pick``."""
    access, _ = access_for(_tracker(interaction), interaction.user.id)
    if access is None:
        return []
    s = access.settings
    needle = current.strip().lower()
    out = []
    for addr in pick(s):
        label = s.wallets.get(addr, "")
        if needle and needle not in addr and needle not in label.lower():
            continue
        title = f"{label} · {short(addr)}" if label else addr
        if addr in s.paused:
            title = f"⏸ {title}"
        out.append(app_commands.Choice(name=title[:100], value=addr))
    return out[:25]


def register(tree: app_commands.CommandTree) -> None:
    """Attach every command to ``tree``. Called once, from ``setup_hook``."""

    # --- everyday commands -------------------------------------------------

    @tree.command(name="menu", description="Your setup, with buttons")
    async def menu(interaction: discord.Interaction) -> None:
        access = await guard(interaction)
        if not access:
            return
        await _send(interaction,
                    embed=panels.status_embed(_tracker(interaction), access,
                                              interaction.user.id),
                    view=views.MenuView())

    @tree.command(name="status", description="Show your current configuration")
    async def status(interaction: discord.Interaction) -> None:
        access = await guard(interaction)
        if not access:
            return
        await _send(interaction,
                    embed=panels.status_embed(_tracker(interaction), access,
                                              interaction.user.id))

    @tree.command(name="help", description="How this bot works")
    async def help_cmd(interaction: discord.Interaction) -> None:
        access = await guard(interaction)
        if not access:
            return
        await _send(interaction, embed=panels.help_embed(access.is_admin))

    @tree.command(name="wallets", description="List the wallets you track")
    async def wallets(interaction: discord.Interaction) -> None:
        access = await guard(interaction)
        if not access:
            return
        await _send(interaction, embed=panels.wallets_embed(access))

    @tree.command(name="add", description="Track a wallet")
    @app_commands.describe(
        wallet="The 0x… address, or the account name if it's on the leaderboard",
        name="What you want to call it — this is what alerts will show",
    )
    async def add(interaction: discord.Interaction, wallet: str,
                  name: str) -> None:
        access = await guard(interaction)
        if not access:
            return
        tracker = _tracker(interaction)
        resolved = await _resolve_wallet(tracker, wallet)
        if isinstance(resolved, str):
            await _send(interaction, f"⚠️ {resolved}")
            return
        addr, official = resolved
        capped = wallet_cap_error(access, addr)
        if capped:
            await _send(interaction, f"⚠️ {capped}")
            return

        # Asked for every time, so this is normally what the user typed; the
        # leaderboard name is the fallback for an entry that was all spaces.
        label = name.strip() or official
        new_wallet = addr not in access.settings.wallets
        # Re-adding a paused wallet renames it and leaves it paused: /resume
        # is the one way back, so a rename can't unmute anything by surprise.
        paused = addr in access.settings.paused
        access.settings.wallets[addr] = label
        if not paused:
            access.detector.prime(addr, int(time.time()))
        access.save_settings()

        lines = [f"✅ Tracking **{_shown(label, addr)}** · `{addr}`"]
        if paused:
            lines.append("⏸ It's paused — `/resume` it to get its alerts again.")
        elif new_wallet and (note := _pace_note(tracker)):
            lines.append(note)
        await _send(interaction, "\n".join(lines))

    @tree.command(name="remove", description="Stop tracking a wallet")
    @app_commands.describe(wallet="Pick one of your tracked wallets")
    async def remove(interaction: discord.Interaction, wallet: str) -> None:
        access = await guard(interaction)
        if not access:
            return
        addr = wallet.strip().lower()
        if access.settings.wallets.pop(addr, None) is None:
            await _send(interaction, "That wallet wasn't tracked.")
            return
        if addr in access.settings.paused:
            access.settings.paused.remove(addr)
        access.detector.forget(addr)
        access.save_settings()
        await _send(interaction, f"✅ Removed `{addr}`.")

    @remove.autocomplete("wallet")
    async def remove_autocomplete(interaction: discord.Interaction,
                                  current: str) -> list[app_commands.Choice[str]]:
        return _wallet_choices(interaction, current, lambda s: s.wallets)

    @tree.command(name="pause",
                  description="Mute a wallet's alerts without removing it")
    @app_commands.describe(wallet="Pick one of your tracked wallets")
    async def pause(interaction: discord.Interaction, wallet: str) -> None:
        access = await guard(interaction)
        if not access:
            return
        addr = wallet.strip().lower()
        if addr not in access.settings.wallets:
            await _send(interaction, "That wallet isn't tracked.")
            return
        if addr in access.settings.paused:
            await _send(interaction, "That wallet is already paused.")
            return
        pause_wallet(access, addr)
        shown = _shown(access.settings.wallets[addr], addr)
        await _send(interaction,
                    f"⏸ Paused **{shown}**: no alerts from it until you "
                    f"`/resume` it. It stays on your list, name included.")

    @pause.autocomplete("wallet")
    async def pause_autocomplete(interaction: discord.Interaction,
                                 current: str) -> list[app_commands.Choice[str]]:
        return _wallet_choices(interaction, current,
                               lambda s: s.active_wallets())

    @tree.command(name="resume", description="Get a paused wallet's alerts again")
    @app_commands.describe(wallet="Pick one of your paused wallets")
    async def resume(interaction: discord.Interaction, wallet: str) -> None:
        access = await guard(interaction)
        if not access:
            return
        addr = wallet.strip().lower()
        if addr not in access.settings.paused:
            await _send(interaction, "That wallet isn't paused.")
            return
        resume_wallet(access, addr)
        shown = _shown(access.settings.wallets.get(addr, ""), addr)
        # From now on: a burst of everything it did while muted would be
        # exactly the noise the pause was for.
        lines = [f"▶️ Resumed **{shown}**. Alerts start from its next trade."]
        if note := _pace_note(_tracker(interaction)):
            lines.append(note)
        await _send(interaction, "\n".join(lines))

    @resume.autocomplete("wallet")
    async def resume_autocomplete(interaction: discord.Interaction,
                                  current: str) -> list[app_commands.Choice[str]]:
        return _wallet_choices(interaction, current,
                               lambda s: [w for w in s.wallets if w in s.paused])

    @tree.command(name="large_position",
                  description="Minimum move size worth an alert")
    @app_commands.describe(usd="Notional in USD, e.g. 1000")
    async def large_position(interaction: discord.Interaction,
                             usd: app_commands.Range[float, 0, 100_000_000]) -> None:
        access = await guard(interaction)
        if not access:
            return
        access.settings.min_trade_usd = float(usd)
        access.save_settings()
        await _send(interaction, f"✅ Large position set to **${usd:,.0f}**.")

    @tree.command(name="accumulation",
                  description="Tune how repeated fills add up")
    @app_commands.describe(
        fills="How many fills on the same market and side",
        minutes="Within how many minutes",
        usd="Minimum combined value of those fills",
    )
    async def accumulation(interaction: discord.Interaction,
                           fills: app_commands.Range[int, 2, 50],
                           minutes: app_commands.Range[int, 1, 240],
                           usd: app_commands.Range[float, 0, 100_000_000]) -> None:
        access = await guard(interaction)
        if not access:
            return
        s = access.settings
        s.cluster_min_trades = int(fills)
        s.cluster_window = int(minutes) * 60
        s.cluster_min_usd = float(usd)
        access.save_settings()
        await _send(interaction,
                    f"✅ Accumulation: **{s.cluster_min_trades}** fills within "
                    f"**{minutes} min**, ≥**${s.cluster_min_usd:,.0f}** total.")

    @tree.command(name="radar",
                  description="Alert on any wallet's big trades, tracked or not")
    @app_commands.describe(usd="Minimum notional in USD, or 0 to switch it off")
    async def radar(interaction: discord.Interaction,
                    usd: app_commands.Range[float, 0, 100_000_000]) -> None:
        access = await guard(interaction)
        if not access:
            return
        was_off = access.settings.radar_min_usd <= 0
        access.settings.radar_min_usd = float(usd)
        access.radar.prime(int(time.time()))
        access.save_settings()
        if usd <= 0:
            await _send(interaction, "✅ Radar off.")
            return
        note = (" It costs one shared request per poll no matter how many "
                "people enable it." if was_off else "")
        await _send(interaction,
                    f"✅ Radar on: any wallet trading **≥${usd:,.0f}**.{note}")

    # --- where alerts land -------------------------------------------------

    @tree.command(name="here",
                  description="Send your alerts to this channel instead of DMs")
    async def here(interaction: discord.Interaction) -> None:
        access = await guard(interaction)
        if not access:
            return
        channel = interaction.channel
        if channel is None or not hasattr(channel, "send"):
            await _send(interaction, "⚠️ I can't post in this kind of channel.")
            return
        if interaction.guild is not None:
            # The command travels with whoever installed the app, so it also
            # runs in servers the bot was never added to. There it has no
            # member — and no way to post — so the bind has to be refused
            # rather than accepted into a silent fallback to DMs.
            me = interaction.guild.me
            if me is None:
                await _send(interaction,
                            "⚠️ I'm not in this server, so I can't post here. "
                            "Invite me first, or run `/here` in a server I'm "
                            "already in.")
                return
            perms = channel.permissions_for(me)
            if not (perms.send_messages and perms.embed_links):
                await _send(interaction,
                            "⚠️ I need **Send Messages** and **Embed Links** "
                            "here. Fix the permissions and run `/here` again.")
                return
        _tracker(interaction).destinations.set(interaction.user.id, channel.id)
        await _send(interaction, f"✅ Your alerts will now go to <#{channel.id}>.")

    @tree.command(name="dm", description="Send your alerts to your DMs again")
    async def dm(interaction: discord.Interaction) -> None:
        access = await guard(interaction)
        if not access:
            return
        _tracker(interaction).destinations.clear(interaction.user.id)
        await _send(interaction, "✅ Your alerts will go to your DMs.")

    @tree.command(name="test", description="Send yourself a sample alert")
    async def test(interaction: discord.Interaction) -> None:
        access = await guard(interaction)
        if not access:
            return
        tracker = _tracker(interaction)
        dest = tracker.destinations.get(interaction.user.id)
        sample = Alert(
            wallet="0x" + "ab" * 20,
            username="Test wallet", side="BUY", outcome="Yes",
            title="This is what a real alert looks like",
            category_slug="", kind="large", count=3, total_usd=12_500.0,
            total_size=25_000.0, avg_price=0.5, window_secs=180,
            # Taken, not made: the sample has to carry this or the execution
            # line silently drops the ⚡/🪝 half a real alert always has.
            taker_usd=12_500.0,
            position_size=40_000.0,
        )
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await deliver(interaction.client, interaction.user.id, dest,
                               alert_embed(sample))
        if result == OK:
            where = f"<#{dest}>" if dest != DM else "your DMs"
            await interaction.followup.send(f"✅ Sent to {where}.", ephemeral=True)
        else:
            await interaction.followup.send(
                "⚠️ I couldn't deliver it. If you want alerts by DM, we must "
                "share a server and your privacy settings must allow DMs from "
                "server members — otherwise run `/here` in a channel I can "
                "post to.", ephemeral=True,
            )

    # --- operator only -----------------------------------------------------

    @tree.command(name="interval", description="How often wallets are polled")
    @app_commands.describe(
        seconds="Seconds between polls, or 0 for automatic — as fast as the "
                "rate limit allows",
    )
    async def interval(interaction: discord.Interaction,
                       seconds: app_commands.Range[int, 0, 3600]) -> None:
        tracker = await guard_admin(interaction)
        if not tracker:
            return
        target = int(seconds)
        if target != AUTO_INTERVAL and target < MIN_POLL_INTERVAL:
            await _send(interaction,
                        f"⚠️ Use `0` for automatic, or at least "
                        f"**{MIN_POLL_INTERVAL}** seconds.")
            return
        tracker.settings.poll_interval = target
        tracker.save_settings()
        actual = interaction.client.apply_interval()  # type: ignore[attr-defined]
        feeds, needed, allowed = tracker.rate_budget(actual)
        budget = f"**{needed}/{allowed}** req/min across **{feeds}** feed(s)"

        if target == AUTO_INTERVAL:
            text = (f"✅ Automatic: checking every **{actual}s**, the fastest the "
                    f"rate limit allows ({budget}). It re-tunes itself as "
                    f"wallets are added and removed.")
        elif actual > target:
            # Honour the limit, not the wish: polling past the quota would
            # collect 429s instead of alerts.
            text = (f"✅ Target saved as **{target}s** — but **{feeds}** feed(s) "
                    f"don't fit at that speed, so it's checking every "
                    f"**{actual}s** ({budget}). Remove a wallet and it speeds "
                    f"back up on its own.")
        else:
            text = f"✅ Checking every **{actual}s** ({budget})."
        await _send(interaction, text)

    @tree.command(name="pending", description="Access requests waiting for you")
    async def pending(interaction: discord.Interaction) -> None:
        tracker = await guard_admin(interaction)
        if not tracker:
            return
        items = tracker.users.pending()
        if not items:
            await _send(interaction, "No pending requests.")
            return
        first_uid, first_rec = items[0]
        await _send(
            interaction,
            f"🆕 **{discord.utils.escape_markdown(first_rec.display_name) or first_uid}** "
            f"(`{first_uid}`) wants access."
            + (f"\n…and {len(items) - 1} more — run `/pending` again after "
               f"deciding." if len(items) > 1 else ""),
            view=views.access_request_view(first_uid),
        )

    @tree.command(name="users", description="Approved private users")
    async def users(interaction: discord.Interaction) -> None:
        tracker = await guard_admin(interaction)
        if not tracker:
            return
        items = tracker.users.approved()
        if not items:
            await _send(interaction, "No approved private users yet.")
            return
        lines = [
            f"• {discord.utils.escape_markdown(rec.display_name) or uid} — "
            f"`{uid}`, {len(rec.settings.wallets)} wallet(s)"
            for uid, rec in items
        ]
        await _send(interaction, "**Approved users**\n" + "\n".join(lines)[:3800])

    @tree.command(name="openaccess",
                  description="Auto-approve everyone who uses the bot")
    @app_commands.describe(state="on = anyone may use it, off = you approve each person")
    @app_commands.choices(state=[
        app_commands.Choice(name="on", value="on"),
        app_commands.Choice(name="off", value="off"),
    ])
    async def openaccess(interaction: discord.Interaction,
                         state: app_commands.Choice[str]) -> None:
        tracker = await guard_admin(interaction)
        if not tracker:
            return
        tracker.users.open_signup = state.value == "on"
        tracker.users.save()
        await _send(interaction, f"✅ Open signup is now "
                                 f"**{'ON' if tracker.users.open_signup else 'OFF'}**.")

    def _parse_user_id(raw: str) -> int | None:
        text = raw.strip()
        match = _MENTION_RE.match(text)
        if match:
            text = match.group(1)
        try:
            return int(text)
        except ValueError:
            return None

    @tree.command(name="ban", description="Revoke someone's access")
    @app_commands.describe(user="Their Discord user id (see /users)")
    async def ban(interaction: discord.Interaction, user: str) -> None:
        tracker = await guard_admin(interaction)
        if not tracker:
            return
        uid = _parse_user_id(user)
        if uid is None:
            await _send(interaction, "Give me a numeric Discord user id.")
            return
        if tracker.users.ban(uid) is None:
            await _send(interaction, "No such user.")
            return
        await _send(interaction, "✅ Banned. Their settings are kept, so "
                                 "`/unban` restores them.")

    @tree.command(name="unban", description="Restore someone's access")
    @app_commands.describe(user="Their Discord user id (see /users)")
    async def unban(interaction: discord.Interaction, user: str) -> None:
        tracker = await guard_admin(interaction)
        if not tracker:
            return
        uid = _parse_user_id(user)
        if uid is None:
            await _send(interaction, "Give me a numeric Discord user id.")
            return
        rec = tracker.users.get(uid)
        if rec is None:
            await _send(interaction, "No such user.")
            return
        if rec.status == "approved":
            await _send(interaction, "That user already has access.")
            return
        # Goes through approve_user, so a returning user's stale cursors are
        # reset to "now" and they never get a dump of everything that
        # happened while they were locked out.
        approve_user(tracker, uid)
        await views.send_welcome(interaction.client, uid,
                                 "✅ Your access has been restored.")
        await _send(interaction, "✅ Access restored.")
