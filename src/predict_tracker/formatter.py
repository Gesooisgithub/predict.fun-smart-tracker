"""Render alerts as Discord embeds.

Discord renders markdown — including masked links — inside an embed
description, so one embed carries the whole alert as a compact card. Two
escaping rules matter and are handled by :func:`safe`:

* market questions and account names are untrusted text that must not be able
  to inject markdown, and
* a ``]`` or ``)`` inside a masked link's label silently breaks the link, so
  brackets are neutralised rather than merely escaped.
"""

from __future__ import annotations

from urllib.parse import quote

import discord

from .detector import Alert

_SIDE_EMOJI = {"BUY": "🟢", "SELL": "🔴"}

_COLOUR = {"BUY": discord.Colour.green(), "SELL": discord.Colour.red()}
_RADAR_COLOUR = discord.Colour.gold()

_EXPLORER = {
    "mainnet": "https://bscscan.com/address/",
    "testnet": "https://testnet.bscscan.com/address/",
}

# Set once at startup by ``configure``. Predict has no public profile pages,
# so a trader links to the BNB Chain explorer instead — and which explorer
# depends on the network the bot is pointed at.
_CONFIG = {"network": "mainnet", "ref_code": "", "ref_param": "ref"}


def configure(network: str, ref_code: str = "", ref_param: str = "ref") -> None:
    _CONFIG["network"] = network if network in _EXPLORER else "mainnet"
    _CONFIG["ref_code"] = ref_code
    _CONFIG["ref_param"] = ref_param or "ref"


def with_ref(url: str) -> str:
    """Append the operator's referral code to a predict.fun URL, if set."""
    code = _CONFIG["ref_code"]
    if not code:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{_CONFIG['ref_param']}={quote(code, safe='')}"


def market_url(slug: str) -> str:
    """Public page for a market's category (the event page traders see)."""
    if not slug:
        return "https://predict.fun"
    return with_ref(f"https://predict.fun/markets/{quote(slug, safe='-_')}")


def account_url(address: str) -> str:
    return f"{_EXPLORER[_CONFIG['network']]}{quote(address, safe='')}"


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}" if len(addr) > 12 else addr


def safe(text: str, limit: int = 220) -> str:
    """Escape untrusted text for use inside a masked link label."""
    # escape_markdown leaves brackets alone, and a stray one would end the
    # link label early — turning the rest of the question into loose text and
    # the URL into something the reader can't see. Swap them for parentheses.
    cleaned = discord.utils.escape_markdown(text).replace("[", "(").replace("]", ")")
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _usd(value: float) -> str:
    if abs(value) >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if abs(value) >= 1_000:
        return f"${value / 1_000:.1f}k"
    return f"${value:,.0f}"


def _signed_usd(value: float) -> str:
    return f"{'+' if value >= 0 else '−'}{_usd(abs(value))}"


def _tag(alert: Alert) -> str:
    if alert.kind == "radar":
        return "🔭 Radar"
    if alert.kind == "accumulation":
        return "📉 Rapid sell-off" if alert.side == "SELL" else "♻️ Rapid accumulation"
    return "🐋 Large position"


def _position_line(alert: Alert) -> str:
    """The wallet's standing position, with entry price and PnL when known."""
    parts = [f"💼 Position: **{alert.position_size:,.0f} {safe(alert.outcome, 40)}**"]
    # A wallet that just opened a position can legitimately report a 0 average
    # (the API fills it in once the buy settles), so both extras are shown
    # only when they carry information.
    if alert.position_avg_price:
        parts.append(f"avg {alert.position_avg_price:.3f}")
    if alert.position_pnl:
        parts.append(f"PnL {_signed_usd(alert.position_pnl)}")
    return "  ·  ".join(parts)


def _execution_line(alert: Alert) -> str:
    """How the trade got done, and over how many fills.

    Crossing the spread and resting on the book are different intentions
    wearing the same notional: a taker wanted it now and paid for the
    privilege, while a maker sat there and let the market come — which is
    also exactly what a market maker's inventory looks like, and is worth
    far less as a directional signal.
    """
    parts: list[str] = []
    if alert.taker_usd is not None and alert.total_usd:
        share = alert.taker_usd / alert.total_usd
        if share >= 0.9:
            parts.append("⚡ Hit the bid" if alert.side == "SELL"
                         else "⚡ Took the offer")
        elif share <= 0.1:
            parts.append("🪝 Filled on the book")
        else:
            parts.append(f"⚡ {share:.0%} aggressive")
    if alert.count > 1:
        mins = max(alert.window_secs // 60, 0)
        span = f"{mins}m" if mins else f"{alert.window_secs}s"
        parts.append(f"🔁 {alert.count} fills in {span}")
    return "  ·  ".join(parts)


def alert_description(alert: Alert) -> str:
    """The body of the alert, as Discord markdown."""
    # Whatever the owner chose to call this wallet, falling back to the
    # account's leaderboard name and finally to the address. Resolved per
    # owner in bot.py, so two people tracking the same whale each see their
    # own name for it.
    identity = safe(alert.username, 60) if alert.username else short(alert.wallet)

    lines = [
        f"👤 **[{identity}]({account_url(alert.wallet)})**",
        f"📊 **[{safe(alert.title)}]({market_url(alert.category_slug)})**",
        f"🎯 Outcome: **{safe(alert.outcome, 60) or '—'}**",
        f"💵 Notional: **{_usd(alert.total_usd)}**"
        f"  ·  {alert.total_size:,.0f} shares @ {alert.avg_price:.3f}",
    ]
    if alert.position_size is not None:
        lines.append(_position_line(alert))
    execution = _execution_line(alert)
    if execution:
        lines.append(execution)
    if alert.kind == "radar":
        lines.append(f"➕ Follow with `/add wallet:{alert.wallet}`")
    return "\n".join(lines)


def alert_embed(alert: Alert) -> discord.Embed:
    embed = discord.Embed(
        title=f"{_SIDE_EMOJI.get(alert.side, '⚪')} {alert.side} · {_tag(alert)}",
        description=alert_description(alert),
        colour=_RADAR_COLOUR if alert.kind == "radar"
        else _COLOUR.get(alert.side, discord.Colour.blurple()),
    )
    if _CONFIG["network"] != "mainnet":
        # Testnet money isn't money: never let a test alert pass for a real one.
        embed.set_footer(text=f"predict.fun · {_CONFIG['network']}")
    return embed
