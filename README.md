<img src="logo.png" alt="" width="96" align="right">

# Predict.fun Smart Tracker

A self-hosted **Discord bot** that watches a hand-picked set of predict.fun
wallets (whales / smart money) and sends a clean, timely alert whenever one of
them makes a move worth knowing about — across **every market** they trade.

It reads only **public predict.fun data** through the official REST API,
filters aggressively to cut noise, and is fully reconfigurable with slash
commands. Designed to run 24/7 on a small VPS.

---

## What it does

- **Tracks selected wallets** via Predict's public match feed
  (`GET /v1/orders/matches`), which needs only an API key — no JWT, no wallet,
  no private key. Everything is read-only.
- **Every market, one uniform rule** — no topic special-casing; the same
  detection logic runs on every market a tracked wallet touches.
- **Three ways to catch a signal:**
  - **Size** — a fill (or a same-market/same-side batch) whose notional clears
    a USD threshold → *🐋 Large position*.
  - **Cadence** — several limit orders filling on the same market/side within
    a few minutes → *♻️ Rapid accumulation* on the buy side, *📉 Rapid
    sell-off* on the sell side, reported as a single aggregated alert even
    when each fill is small.
  - **Radar** — *any* wallet on the platform trading above a size you choose,
    tracked or not. One shared request per poll, however many wallets you
    follow. This is how you **find** whales instead of only following them.
- **Noise control** — sub-threshold dust never fires; each qualifying
  market/side move produces exactly one message; already-seen fills are
  de-duplicated across polls and restarts.
- **Maker or taker** — every alert says whether they crossed the spread to get
  filled now (⚡ taker) or sat on the book and let the market come to them
  (🪝 maker). Same notional, different intent: a resting fill is also what a
  market maker's inventory looks like, so it's the weaker signal of the two.
- **Clear notifications** — who traded, which market, side, outcome,
  notional, size, average price and **how much of the outcome they now hold**,
  with links to the market page and the trader's predict.fun portfolio.

### Example alert

```
🟢 BUY · 🐋 Large position

👤 Whale One
📊 Will Russia and Ukraine sign a ceasefire in 2026?
🎯 Outcome: Yes
💵 Notional: $42.0k  ·  84,000 shares @ 0.500
💼 Position: 120,000 Yes
⚡ Order: Taker  ·  🔁 4 fills in 3m
```

The `👤` line shows **the name you gave the wallet** with `/add`, which asks
for one every time — a hex string tells you nothing at a glance. Leave it
blank and it falls back to the account's name on Predict's points leaderboard,
and finally to the address. The name links to that wallet's predict.fun
portfolio; on testnet, where there is no site to link to, it points at the BNB
Chain explorer instead.

---

## Quick start

You can run the whole bot **today, without a Predict API key**: the BNB
testnet needs none. Point it at mainnet later by filling in one variable.

### 1. Create the Discord bot

1. Go to <https://discord.com/developers/applications> → **New Application**.
2. **Bot** tab → **Reset Token** → copy it. That's `DISCORD_BOT_TOKEN`.
   No privileged intents are needed — leave them all off.
3. **OAuth2** tab → URL generator → scopes **`bot`** and
   **`applications.commands`**, permissions **View Channel**, **Send
   Messages**, **Embed Links**. Or just use this, with your application id:

   ```
   https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot%20applications.commands&permissions=19456
   ```

4. Open that link and invite the bot to a server. **A private server of your
   own is the right call** — see [Where alerts land](#where-alerts-land).

### 2. Find your user id

Discord → Settings → **Advanced** → **Developer Mode** on. Right-click your
own name → **Copy User ID**. That's `ADMIN_IDS`.

### 3. Configure

```bash
cp .env.example .env
# edit .env: DISCORD_BOT_TOKEN, ADMIN_IDS, and optionally DISCORD_GUILD_ID
# (your server id — only used to clear the duplicate, server-scoped copy of
#  the commands that older builds registered there)
```

> `.env` and the `data/` folder are git-ignored — **secrets never get committed.**

### 4. Run

**Plain Python (3.10+):**

```bash
python -m venv .venv && .venv/Scripts/activate
pip install -r requirements.txt
set PYTHONPATH=src && python -m predict_tracker
```

**Docker (recommended for a VPS):**

```bash
docker compose up -d --build
docker compose logs -f
```

On Windows, after creating the venv and installing requirements:

- **`start_bot_hidden.vbs`** — double-click to run the bot fully hidden (no
  window, no taskbar icon). Recommended.
- **`start_bot.bat`** — same, but in a visible console window; closing that
  window kills the bot.
- **`stop_bot.bat`** — stops the bot (the only way when it runs hidden).
- **`keep_bot_running.vbs`** — starts the bot only if it isn't already
  running, and stays silent if it is. Point a Scheduled Task at it (at
  logon, repeating every few minutes) and the bot comes back on its own
  after a reboot or a crash:

  ```powershell
  $dir = (Get-Location).Path   # run this from the project folder
  Register-ScheduledTask -TaskName "Predict.fun Smart Tracker" -Force `
    -Action (New-ScheduledTaskAction -Execute wscript.exe `
        -Argument "`"$dir\keep_bot_running.vbs`"" -WorkingDirectory $dir) `
    -Trigger (New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"),
             (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
                 -RepetitionInterval (New-TimeSpan -Minutes 5)) `
    -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew)
  ```

These launchers must stay in the project folder (they use paths relative
to it) — put a shortcut on the Desktop if you want them handy. Logs go to
`data/bot.log` either way.

Then run **`/menu`** in any channel the bot can see, or in a DM with it.

### 5. Switch to mainnet

```bash
# in .env
PREDICT_API_KEY=your-key-from-developers.predict.fun
PREDICT_NETWORK=mainnet
```

Restart. Nothing else changes. Testnet alerts carry a `testnet` footer so you
can never mistake one for the real thing.

---

## Commands

Everything is a slash command, and every reply is **ephemeral** — only you see
it, even in a busy channel.

| Command | Description |
|---|---|
| `/menu` | Your setup, with buttons |
| `/status` | Current configuration (admins also see the API budget) |
| `/wallets` | List the wallets you track |
| `/add wallet: name:` | Track a wallet. `wallet` is a `0x…` address, or a leaderboard account name. `name` is what alerts will call it — both are asked for |
| `/remove wallet:` | Stop tracking one (autocompletes on your own list) |
| `/pause wallet:` | Mute a wallet without removing it: no alerts from it (radar included), and it stops costing API requests. It keeps its name and its place on your list |
| `/resume wallet:` | Unmute it. Alerts pick up from its next trade — nothing it did while paused is replayed |
| `/large_position usd:` | Minimum move size worth an alert |
| `/accumulation fills: minutes: usd:` | Tune how repeated fills add up; all three are asked for |
| `/radar usd:` | Platform-wide whale alerts; `0` turns it off |
| `/here` / `/dm` | Send your alerts to this channel / back to DMs |
| `/test` | Send yourself a sample alert |
| `/help` | How it works |

Operator-only: `/interval seconds:` (bot-wide poll frequency), `/pending`,
`/users`, `/openaccess`, `/ban`, `/unban`.

---

## Where alerts land

This is the one thing Discord makes harder than Telegram, and it's worth
understanding before you wonder why nothing arrives.

**A bot may only DM someone it shares a server with**, and only if that
person's privacy settings allow DMs from server members. So:

1. Invite the bot to a server you're in (a private one of your own is ideal).
2. Leave **Settings → Privacy & Safety → Allow direct messages from server
   members** on for that server.
3. Run `/test`. If it arrives, you're done.

If DMs are blocked — yours or a friend's — run **`/here`** in a channel the
bot can post to and that person's alerts go there instead. `/dm` switches
back. Each person's destination is their own: two people in the same server
can have alerts in different places.

---

## Private tracking for other people

Beyond the shared admin config, **anyone who runs a command can get their own
fully independent tracker**: their own wallets, their own threshold, their own
cadence, their own radar, and their own alerts — invisible to and unaffected
by everyone else's setup, admins included.

Access is gated so a stranger can't just start using your API quota:

1. Someone new runs any command. If `OPEN_SIGNUP` is off (the default),
   they're told their request is pending, and every `ADMIN_IDS` user gets a DM
   with **✅ Approve** / **🚫 Deny** buttons (or run `/pending` any time).
   Those buttons keep working after a restart.
2. Once approved they get the same commands as an admin, minus the operator
   ones — and every change only ever touches *their own* settings.
3. `/users` lists everyone approved; `/ban` revokes access and `/unban`
   restores it. A ban keeps their settings, so unbanning doesn't lose their
   wallets — and their tracking restarts from "now", never dumping everything
   they missed while they were locked out.
4. `/openaccess on` makes the bot public: anyone who runs a command is
   approved immediately.

The poll interval stays a **single bot-wide setting** — it drives one shared
polling loop for everyone, so it's admin-only. Everything else is per-person.
A wallet tracked by several people is still only fetched from Predict **once**
per poll.

Because every distinct wallet costs one API request per poll no matter who
asked for it, each private user is capped at `MAX_WALLETS_PER_USER` (10 by
default). Admins aren't capped.

---

## Speed, and the rate limit

Alerts are **not** pushed: Predict's WebSocket only streams *your own* wallet's
events (it's scoped to your JWT), so third-party wallets have to be polled —
exactly like the Polymarket tracker.

Latency is `poll interval` + indexing lag + Discord delivery (<1s):

| Setup | Polls every | Latency |
|---|---|---|
| 1–20 wallets, automatic (the default) | 10s | 0–10s, average ~5s |
| 180 wallets, automatic | 60s | 0–60s, average ~30s |
| A fixed interval you asked for | 45s | 0–45s, average ~22s |

The ceiling is whatever quota your key has — **240/minute** by default,
and the bot reads the real figure off the API's own `ratelimit-limit`
header. It budgets 75% of that, and needs `unique wallets (+1 for the
radar) × 60 / interval` per minute. A paused wallet doesn't count unless
someone else still tracks it unpaused.

`poll_interval` is therefore a **target, not a promise**: the rate limit is a
floor under it, recomputed after every tick. Add wallets past what your
interval supports and the loop slows itself to the fastest pace that still
fits, rather than collecting 429s; remove them and it speeds back up on its
own. `/status` says which pace it settled on and why.

**Automatic is the default**, and `/interval seconds:0` returns to it — as
fast as the limit allows, re-tuned as wallets come and go. With one wallet
that's every 10s; with 180, every 60s. Give `/interval` any other number to
pin a slower pace on purpose.

---

## How it works

```
GET /orders/matches   ──►  PredictClient  ──►  Detector (per owner)  ──►  Embed  ──►  Discord
 (one fetch per            (normalise        (threshold + cadence,      (formatter)   (DM or
  unique wallet,            fills, page       dedup, noise — each                      bound
  shared across             the cursor)       owner's own settings)                    channel)
  every owner)
GET /orders/matches   ──►  one shared     ──►  Radar (per owner)     ──►  Embed  ──►  Discord
 (no wallet filter,         platform-wide      (size only)
  minValueUsdtWei)          fetch
```

- **`predictfun.py`** — the API client. Pages the match feed with an
  `executedAfter` cursor, normalises each fill, and reads positions and the
  leaderboard name index.
- **`detector.py`** — buffers unreported fills per wallet, groups by
  market/side/outcome, fires on size or cadence, drops stale dust,
  de-duplicates. One instance per owner. `Radar` is its size-only sibling for
  the platform-wide feed.
- **`tracker.py`** — state, the shared-fetch fan-out, the rate budget, and who
  is allowed in.
- **`formatter.py` / `panels.py`** — alert embeds, and the bot's own screens.
- **`delivery.py`** — each person's destination (DM or bound channel) and the
  send itself.
- **`commands.py` / `views.py`** — slash commands, buttons, approvals.
- **`bot.py`** — the Discord client, the polling timer and the outbox drain.
- State (cursors, seen fills, buffers) and settings are persisted atomically
  to `DATA_DIR`, so a restart never replays history or double-sends.

### Two API details worth knowing

Both are handled in `predictfun.py`, and both are easy to get wrong if you
extend it:

- **Predict matches complementary orders.** A bid on *Yes* is filled against a
  bid on *No*, so the two sides of one match carry **different outcomes and
  different prices**, and both are `Bid`. Every fill is therefore read through
  its own fields — never the counterparty's. Which side of the match a fill
  sits on (`taker` vs an entry in `makers`) is also what tells you whether
  that wallet was the aggressor.
- **Everything is 18-decimal wei**, collateral included (USDT on BNB Chain has
  18 decimals), so a notional is `amount × price / 1e36`.

### Project layout

```
src/predict_tracker/
  config.py      env secrets + persisted Settings (wallets/thresholds/radar)
  users.py       private-user records (pending/approved/banned) + open signup
  predictfun.py  Predict REST client
  detector.py    signal detection & de-dup (one instance per owner)
  tracker.py     polling core, shared fetch, rate budget, access resolution
  delivery.py    destinations (DM or channel) + sending
  formatter.py   alert embeds
  panels.py      status / wallets / help embeds
  views.py       buttons (menu, approve/deny)
  commands.py    slash commands
  bot.py         Discord client + monitor loop + outbox drain
  __main__.py    entry point
tests/           pure-logic unit tests (no network, no gateway)
Dockerfile, docker-compose.yml
```

---

## Testing

```bash
pip install pytest
set PYTHONPATH=src && pytest -q
```

101 tests cover fill parsing (including the complementary-match case),
paging and all-or-nothing error handling, thresholds, accumulation, side and
outcome separation, de-duplication across polls and restarts, the radar,
markdown escaping in embeds, the delivery queue's retry/drop behaviour, the
multi-owner fan-out, pausing and resuming wallets, and the rate budget with
its self-adjusting poll pace — all without touching the network.

---

## Notes & limits

- Uses Predict's **official public REST API** with an issued key. It does not
  scrape predict.fun, and doesn't touch the site's internal endpoints.
- The bot reports **filled trades**, not resting orders — which is exactly
  what you want for "smart money actually did X".
- Only *trades* are public. Splits, merges and redemptions live behind
  `/account/activity`, which is scoped to your own JWT.
- Account names come from the **points leaderboard**, the only public pairing
  of an address with a name — so `/add` by name only works for ranked
  accounts. Everything else works with the `0x…` address.
- If Predict changes the feed, `predictfun.py` is the single place to adjust;
  parsing is defensive and won't crash on missing fields.

## License

MIT
