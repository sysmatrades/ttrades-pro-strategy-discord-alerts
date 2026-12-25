"""Small JSON state store for per-bar deduplication."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict = {"version": 1, "bars": {}, "posted": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("root is not an object")
            self.data["bars"] = dict(raw.get("bars") or {})
            self.data["posted"] = dict(raw.get("posted") or {})
        except (OSError, ValueError, TypeError) as exc:
            backup = self.path.with_suffix(self.path.suffix + f".bad-{int(time.time())}")
            log.warning("State file %s is unreadable (%s); moving to %s", self.path, exc, backup)
            try:
                self.path.replace(backup)
            except OSError:
                pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def _bar_key(symbol: str, timeframe: str) -> str:
        return f"{symbol.upper()}|{timeframe.upper()}"

    @staticmethod
    def _signal_key(symbol: str, timeframe: str, bar_time: int) -> str:
        return f"{symbol.upper()}|{timeframe.upper()}|{int(bar_time)}"

    def last_bar(self, symbol: str, timeframe: str) -> int | None:
        value = self.data["bars"].get(self._bar_key(symbol, timeframe))
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def mark_bar(self, symbol: str, timeframe: str, bar_time: int) -> None:
        self.data["bars"][self._bar_key(symbol, timeframe)] = int(bar_time)

    def posted_keys(self, symbol: str, timeframe: str, bar_time: int) -> set[str]:
        key = self._signal_key(symbol, timeframe, bar_time)
        return set(self.data["posted"].get(key) or [])

    def mark_posted(
        self,
        symbol: str,
        timeframe: str,
        bar_time: int,
        signal_keys: Iterable[str],
    ) -> None:
        key = self._signal_key(symbol, timeframe, bar_time)
        existing = set(self.data["posted"].get(key) or [])
        existing.update(signal_keys)
        self.data["posted"][key] = sorted(existing)

    def prune(self, *, keep_seconds: int = 14 * 86400) -> None:
        """Drop bar/signal records older than ``keep_seconds``."""
        cutoff = int(time.time()) - keep_seconds
        bars = self.data["bars"]
        for key, value in list(bars.items()):
            try:
                if int(value) < cutoff:
                    bars.pop(key, None)
            except (TypeError, ValueError):
                bars.pop(key, None)
        posted = self.data["posted"]
        for key, value in list(posted.items()):
            try:
                bar_time = int(key.rsplit("|", 1)[1])
            except (IndexError, ValueError):
                posted.pop(key, None)
                continue
            if bar_time < cutoff:
                posted.pop(key, None)
