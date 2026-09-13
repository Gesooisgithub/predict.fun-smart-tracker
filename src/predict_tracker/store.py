"""Tiny JSON persistence for detector state (cursors, seen keys, buffers).

Written atomically so a crash mid-write can never corrupt the file. Best-effort
by design: if the state file is lost the bot simply re-primes cursors to "now"
and resumes without replaying history.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)


class StateStore:
    def __init__(self, path: Path):
        self._path = path

    def load(self) -> dict:
        if not self._path.exists():
            return {}
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("could not read state (%s); starting fresh", exc)
            return {}

    def save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except (OSError, ValueError) as exc:
            # Same net as load(): persistence is best-effort and must never be
            # the reason a poll fails. A serialisation error escaping from here
            # would otherwise take down every tick until the process restarts.
            log.warning("could not persist state: %s", exc)
