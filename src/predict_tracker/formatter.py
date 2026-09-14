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

_NETWORKS = ("mainnet", "testnet")

# On mainnet a trader links to their predict.fun portfolio — the public page
# for an address, and what a reader actually wants. Testnet has no site at all
# (the host doesn't even resolve), so there the name falls back to the BNB
# Chain explorer.
_TESTNET_EXPLORER = "https://testnet.bscscan.com/address/"

# Set once at startup by ``configure``.
_CONFIG = {"network": "mainnet", "ref_code": "", "ref_param": "ref"}


def configure(network: str, ref_code: str = "", ref_param: str = "ref") -> None:
    _CONFIG["network"] = network if network in _NETWORKS else "mainnet"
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
    """The market's own page — ``/market/<slug>``, singular.

    ``/markets/<slug>`` is the category listing and answers 200 for anything
    at all, so getting this wrong doesn't 404: it quietly drops the reader on
    the generic market list with no sign that a link was meant.
    """
    if not slug:
        return "https://predict.fun"
    return with_ref(f"https://predict.fun/market/{quote(slug, safe='-_')}")


def account_url(address: str) -> str:
    """Where a trader's name points: their portfolio, or the explorer."""
    if _CONFIG["network"] == "testnet":
        return f"{_TESTNET_EXPLORER}{quote(address, safe='')}"
    return with_ref(f"https://predict.fun/portfolio/{quote(address, safe='')}")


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


def _tag(alert: Alert) -> str:
    if alert.kind == "radar":
        return "🔭 Radar"
    if alert.kind == "accumulation":
        return "📉 Rapid sell-off" if alert.side == "SELL" else "♻️ Rapid accumulation"
    return "🐋 Large position"


def _position_line(alert: Alert) -> str:
    """How much of the outcome the wallet is holding, and nothing else.

    The average entry and unrealised PnL the API returns alongside it are
    still carried on the Alert, but not printed: they describe a whole
    position built over time, which reads as a claim about *this* trade and
    goes visibly wrong on a fresh one.
    """
    return f"💼 Position: **{alert.position_size:,.0f} {safe(alert.outcome, 40)}**"


def _execution_line(alert: Alert) -> str:
    """How the trade got done, and over how many fills.

    Taking and making are different intentions wearing the same notional: a
    taker crossed the spread because they wanted it now, while a maker sat on
    the book and let the market come — which is also exactly what a market
    maker's inventory looks like, and is worth far less as a directional
    signal.

    A batch can mix the two, and the label follows whichever moved more
    money; an even split counts as taking, since crossing the spread at all
    is the notable half.
    """
    parts: list[str] = []
    if alert.taker_usd is not None and alert.total_usd:
        took = alert.taker_usd / alert.total_usd >= 0.5
        parts.append("⚡ Order: Taker" if took else "🪝 Order: Maker")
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
