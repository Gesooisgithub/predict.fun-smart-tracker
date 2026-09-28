"""Embeds for the bot's own screens (status, wallets, help).

Kept apart from ``formatter.py``, which renders *alerts*, and from both the
commands and the views — each of which needs to draw these same panels, and
neither of which should own them.
"""

from __future__ import annotations

import discord

from .formatter import account_url, safe, short
from .tracker import AUTO_INTERVAL, MAX_WALLETS_PER_USER, Access, Tracker

BRAND = "Predict.fun Smart Tracker"


def _window(secs: int) -> str:
    return f"{secs // 60} min" if secs >= 60 and secs % 60 == 0 else f"{secs}s"


def _destination(tracker: Tracker, user_id: int) -> str:
    channel_id = tracker.destinations.get(user_id)
    return f"<#{channel_id}>" if channel_id else "direct messages"


def status_embed(tracker: Tracker, access: Access, user_id: int) -> discord.Embed:
    s = access.settings
    paused = len(s.wallets) - len(s.active_wallets())
    embed = discord.Embed(title="📊 Status", colour=discord.Colour.blurple())
    embed.description = "\n".join([
        f"👛 Wallets tracked: **{len(s.wallets)}**"
        + (f" ({paused} paused)" if paused else ""),
        f"💵 Large position: **${s.min_trade_usd:,.0f}**",
        f"♻️ Accumulation: **{s.cluster_min_trades} fills / "
        f"{_window(s.cluster_window)} / ≥${s.cluster_min_usd:,.0f}**",
        f"🔭 Radar: **{f'≥${s.radar_min_usd:,.0f}' if s.radar_min_usd > 0 else 'off'}**",
        f"📬 Alerts go to: **{_destination(tracker, user_id)}**",
    ])
    if access.is_admin:
        actual = tracker.effective_interval()
        feeds, needed, allowed = tracker.rate_budget(actual)
        remaining = tracker.client.rate_remaining
        target = tracker.settings.poll_interval
        if target == AUTO_INTERVAL:
            pace = f"**{actual}s** (automatic)"
        elif actual > target:
            # Say that the number isn't the one that was asked for, or the
            # difference reads as the setting having been ignored.
            pace = f"**{actual}s** (manual, capped)"
        else:
            pace = f"**{actual}s** (manual)"
        embed.add_field(
            name="Operator",
            value="\n".join([
                f"⏱ Poll: {pace}",
                f"🌐 Network: **{tracker.secrets.network}**",
                f"📈 API budget: **{needed}/{allowed}** req/min across "
                f"**{feeds}** feed(s)"
                + (f" · {remaining} left this minute" if remaining is not None else ""),
                f"👥 Private users: **{len(tracker.users.approved())}**",
            ]),
            inline=False,
        )
    return embed


def wallets_embed(access: Access) -> discord.Embed:
    s = access.settings
    embed = discord.Embed(title="👛 Tracked wallets", colour=discord.Colour.blurple())
    if not s.wallets:
        embed.description = "None yet — add one with `/add`."
        return embed
    lines = []
    for addr, label in s.wallets.items():
        # Addresses seeded from TRACKED_WALLETS bypass /add's validation, so
        # they are treated like any other untrusted value rather than trusted
        # for their shape.
        name = safe(label, 60) if label else short(addr)
        lines.append(f"• **[{name}]({account_url(addr)})** · `{addr}`"
                     + (" · ⏸ paused" if addr in s.paused else ""))
    embed.description = "\n".join(lines)
    if not access.is_admin:
        embed.set_footer(text=f"{len(s.wallets)}/{MAX_WALLETS_PER_USER} wallets used")
    return embed


def help_embed(is_admin: bool = False) -> discord.Embed:
    embed = discord.Embed(
        title=f"❓ {BRAND}",
        colour=discord.Colour.blurple(),
        description=(
            "I watch the predict.fun wallets you choose and alert you when "
            "one of them makes a move worth knowing about, on any market."
        ),
    )
    embed.add_field(
        name="When you get an alert",
        value=(
            "🐋 **Large position** — a trade, or a burst of trades on the same "
            "market and side, whose total reaches your large-position minimum.\n"
            "♻️ **Rapid accumulation** / 📉 **Rapid sell-off** — several fills "
            "on the same market and side inside your time window, even when "
            "each one is small.\n"
            "🔭 **Radar** — *any* wallet on predict.fun trading above the size "
            "you set, tracked or not. This is how you find whales to follow."
        ),
        inline=False,
    )
    embed.add_field(
        name="Commands",
        value=(
            "`/add` track a wallet (address, plus your own name for it)\n"
            "`/remove` stop tracking one · `/wallets` list them\n"
            "`/pause` mute one without removing it · `/resume` unmute it\n"
            "`/large_position` minimum move size · `/accumulation` tune it\n"
            "`/radar` platform-wide whale alerts · `/status` your setup\n"
            "`/here` send alerts to this channel · `/dm` back to direct messages"
        ),
        inline=False,
    )
    if is_admin:
        embed.add_field(
            name="Operator commands",
            value=(
                "`/interval` polling frequency (bot-wide)\n"
                "`/pending` `/users` `/openaccess` `/ban` `/unban`"
            ),
            inline=False,
        )
    embed.add_field(
        name="Reading an alert",
        value=(
            "⚡ **Order: Taker** — they crossed the spread to get filled now. "
            "Someone in a hurry.\n"
            "🪝 **Order: Maker** — their resting order got traded against. "
            "Patient, and often just a market maker's inventory, so it's the "
            "weaker signal of the two.\n"
            "💼 **Position** is everything they hold on that outcome, the "
            "trade you're reading included."
        ),
        inline=False,
    )
    embed.add_field(
        name="Good to know",
        value=(
            "• A new wallet is tracked from the moment you add it: no flood of "
            "old trades.\n"
            "• Each move produces exactly one alert, never duplicates.\n"
            "• Alerts arrive by DM. If Discord blocks my DMs, run `/here` in a "
            "channel I can post to and they'll go there instead."
        ),
        inline=False,
    )
    return embed
