"""Entry point: ``python -m predict_tracker``."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # dotenv is optional; env may be provided by the host
    pass

import discord

from . import formatter
from .bot import TrackerClient
from .config import Secrets, Settings


class _NoVoiceWarnings(logging.Filter):
    """Drop discord.py's "voice will NOT be supported" pair.

    It fires twice at every start because PyNaCl isn't installed — which is
    correct and intended: this bot posts messages and never touches a voice
    channel. Left in, it's the first thing the operator reads in the log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return "voice will NOT be supported" not in record.getMessage()


def _hold_single_instance_lock(data_dir: Path):
    """Refuse to start when another instance is already running.

    Two instances would post every alert twice and fight over the state file.
    The OS releases the lock when the process dies — even on a hard crash —
    so it can never go stale. The returned handle must stay open for the
    whole process lifetime.
    """
    path = data_dir / "bot.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise SystemExit(
            "Another instance of the bot is already running: refusing to "
            "start a second one (it would post duplicate alerts)."
        )
    return fh


def main() -> None:
    # Market questions, account names and our own separators are all
    # non-ASCII, and a redirected stream (start_bot.bat pipes to data/bot.log)
    # defaults to the ANSI code page on Windows — which mangles them and can
    # make logging itself raise. Pin both streams to UTF-8 before the first
    # record.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # Quiet the chatty libraries: discord's gateway keepalive and httpx's
    # per-request line would bury the handful of lines that actually matter.
    for noisy in ("httpx", "discord.gateway", "discord.client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("discord.client").addFilter(_NoVoiceWarnings())

    data_dir = Path(os.getenv("DATA_DIR", "./data")).resolve()
    lock = _hold_single_instance_lock(data_dir)  # held until the process exits
    secrets = Secrets.from_env()
    settings = Settings.load(data_dir / "settings.json")
    formatter.configure(
        secrets.network,
        ref_code=os.getenv("PREDICT_REF_CODE", "").strip(),
        ref_param=os.getenv("PREDICT_REF_PARAM", "ref").strip(),
    )

    client = TrackerClient(secrets, settings, data_dir)
    try:
        # log_handler=None: keep the logging we configured above instead of
        # letting discord.py install its own root handler.
        client.run(secrets.bot_token, log_handler=None)
    except discord.LoginFailure:
        raise SystemExit(
            "Discord refused the bot token. Check DISCORD_BOT_TOKEN in .env — "
            "it's the token from the Bot tab of your application at "
            "https://discord.com/developers/applications, not the client "
            "secret or the application id."
        )
    finally:
        lock.close()


if __name__ == "__main__":
    main()
