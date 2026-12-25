"""On-demand Pine alert subscriptions.

The runner used to alert on a fixed ``SYMBOLS x TIMEFRAMES`` grid.  This store
flips that around: a Discord user requests which symbols/timeframes to watch,
and the runner evaluates only the active pairs until they are stopped.

The bot and the runner are separate processes, so the store is a small JSON
file written atomically and re-read by the runner on every pass.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)

CONTROL_TIMEFRAMES: tuple[str, ...] = ("M15", "M30", "H1")
DIRECTIONS: tuple[str, ...] = ("BULLISH", "BEARISH")
# Internal marker for legacy entries written before direction was required;
# they match both directions.  New user requests must pick BULLISH or BEARISH.
BOTH_DIRECTIONS = "BOTH"

# Confirmed watchlist from the user.  Override with ALLOWED_SYMBOLS in .env.
DEFAULT_ALLOWED_SYMBOLS: tuple[str, ...] = (
    "XAUUSD",
    "XAUEUR",
    "XAGUSD",
    "EURUSD",
    "GBPUSD",
    "BTCUSD",
    "ETHUSD",
)

_TIMEFRAME_ALIASES = {
    "15": "M15",
    "15M": "M15",
    "M15": "M15",
    "30": "M30",
    "30M": "M30",
    "M30": "M30",
    "60": "H1",
    "60M": "H1",
    "1H": "H1",
    "H1": "H1",
}
_DIRECTION_ALIASES = {
    "BULL": "BULLISH",
    "BULLISH": "BULLISH",
    "BUY": "BULLISH",
    "LONG": "BULLISH",
    "UP": "BULLISH",
    "BEAR": "BEARISH",
    "BEARISH": "BEARISH",
    "SELL": "BEARISH",
    "SHORT": "BEARISH",
    "DOWN": "BEARISH",
}
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9._/#-]{0,31}$")
_USER_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,80}$")


class SubscriptionError(ValueError):
    """The user's request cannot be stored (bad symbol, timeframe, etc.)."""


def normalize_symbol(value: str) -> str:
    symbol = str(value or "").strip().upper().replace(" ", "")
    if not _SYMBOL_RE.match(symbol):
        raise SubscriptionError(f"invalid symbol {value!r}")
    return symbol


def _iter_parts(raw: str | Iterable[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[\s,]+", raw.strip())
    else:
        parts = []
        for item in raw:
            parts.extend(re.split(r"[\s,]+", str(item or "").strip()))
    return [part for part in parts if part]


def normalize_symbols(raw: str | Iterable[str] | None) -> list[str]:
    out: list[str] = []
    for part in _iter_parts(raw):
        symbol = normalize_symbol(part)
        if symbol not in out:
            out.append(symbol)
    return out


def normalize_timeframe(value: str) -> str:
    key = str(value or "").strip().upper()
    try:
        return _TIMEFRAME_ALIASES[key]
    except KeyError as exc:
        raise SubscriptionError(
            f"unsupported timeframe {value!r}; use M15, M30 or H1"
        ) from exc


def normalize_timeframes(raw: str | Iterable[str] | None) -> list[str]:
    out: list[str] = []
    for part in _iter_parts(raw):
        timeframe = normalize_timeframe(part)
        if timeframe not in out:
            out.append(timeframe)
    return out


def normalize_direction(value: str) -> str:
    """Return BULLISH or BEARISH for a user-supplied direction."""
    key = str(value or "").strip().upper()
    try:
        return _DIRECTION_ALIASES[key]
    except KeyError as exc:
        raise SubscriptionError(
            f"unsupported direction {value!r}; use Bullish or Bearish"
        ) from exc


def direction_label(direction: str) -> str:
    if direction == BOTH_DIRECTIONS:
        return "Both"
    return "Bullish" if direction == "BULLISH" else "Bearish"


def _clean_user_id(user_id: str) -> str:
    value = str(user_id or "").strip()
    if not _USER_RE.match(value):
        raise SubscriptionError(f"invalid user id {user_id!r}")
    return value


def _validate_allowed(
    symbol: str, timeframe: str, allowed_symbols: set[str]
) -> None:
    if symbol not in allowed_symbols:
        allowed = ", ".join(sorted(allowed_symbols)) or "(none configured)"
        raise SubscriptionError(
            f"{symbol} is not enabled for alerts; allowed: {allowed}"
        )
    if timeframe not in CONTROL_TIMEFRAMES:
        raise SubscriptionError(
            f"unsupported timeframe {timeframe}; use M15, M30 or H1"
        )


def parse_signal_request(
    query: str,
) -> tuple[list[str], list[str], str | None]:
    """Split symbols, timeframes and optional direction from a mixed request."""
    symbols: list[str] = []
    frames: list[str] = []
    direction: str | None = None
    for token in _iter_parts(query):
        upper = token.upper()
        if upper in _DIRECTION_ALIASES:
            parsed = _DIRECTION_ALIASES[upper]
            if direction is not None and direction != parsed:
                raise SubscriptionError(
                    "only one direction per request; use Bullish or Bearish"
                )
            direction = parsed
            continue
        if re.fullmatch(r"[0-9]+[mMhH]?|[mMhH][0-9]+", token):
            frame = normalize_timeframe(token)
            if frame not in frames:
                frames.append(frame)
            continue
        symbols.extend(
            symbol for symbol in normalize_symbols(token) if symbol not in symbols
        )
    return symbols, frames, direction


def parse_mixed_request(query: str) -> tuple[list[str], list[str]]:
    """Split a mixed ``XAUUSD M30`` word list into (symbols, timeframes)."""
    symbols, frames, _ = parse_signal_request(query)
    return symbols, frames


@dataclass(frozen=True)
class Subscription:
    symbol: str
    timeframe: str
    user_id: str
    created_at: float
    direction: str = BOTH_DIRECTIONS

    @property
    def key(self) -> str:
        return f"{self.symbol}|{self.timeframe}|{self.user_id}|{self.direction}"

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "user_id": self.user_id,
            "direction": self.direction,
            "created_at": float(self.created_at),
        }


@dataclass(frozen=True)
class AlertWaiter:
    """One requester waiting on a pair, with the direction they asked for."""

    user_id: str
    direction: str
    since: float


@dataclass(frozen=True)
class AlertPair:
    """One symbol/timeframe to evaluate, plus every user waiting on it."""

    symbol: str
    timeframe: str
    waiters: tuple[AlertWaiter, ...] = ()
    since: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.symbol}|{self.timeframe}"

    @property
    def user_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(waiter.user_id for waiter in self.waiters))

    @property
    def user_since(self) -> tuple[tuple[str, float], ...]:
        earliest: dict[str, float] = {}
        for waiter in self.waiters:
            previous = earliest.get(waiter.user_id)
            if previous is None or waiter.since < previous:
                earliest[waiter.user_id] = waiter.since
        return tuple(sorted(earliest.items()))


class SubscriptionStore:
    """Thread-safe JSON-backed subscription store for one service."""

    VERSION = 1

    def __init__(
        self,
        path: Path,
        allowed_symbols: Iterable[str],
        allowed_timeframes: Iterable[str] = CONTROL_TIMEFRAMES,
        *,
        missing_ok: bool = True,
    ) -> None:
        self.path = Path(path)
        self.allowed_symbols = set(normalize_symbols(list(allowed_symbols)))
        frames = [normalize_timeframe(tf) for tf in allowed_timeframes]
        self.allowed_timeframes = tuple(dict.fromkeys(frames))
        self._lock = threading.RLock()
        self._items: list[Subscription] = []
        self._load(missing_ok=missing_ok)

    def _load(self, *, missing_ok: bool) -> None:
        if not self.path.is_file():
            if missing_ok:
                return
            raise SubscriptionError(f"subscription file not found: {self.path}")
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SubscriptionError(
                f"cannot read subscriptions from {self.path}: {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise SubscriptionError(f"{self.path} root is not an object")
        # Read again only through _parse_payload so a malformed version fails
        # loudly instead of silently dropping every subscription.
        self._items = self._parse_payload(raw)

    def _parse_payload(self, raw: dict) -> list[Subscription]:
        items = raw.get("subscriptions")
        if not isinstance(items, list):
            raise SubscriptionError(f"{self.path} has no subscriptions list")
        out: list[Subscription] = []
        seen: set[str] = set()
        for entry in items:
            try:
                if not isinstance(entry, dict):
                    raise SubscriptionError("entry is not an object")
                symbol = normalize_symbol(str(entry.get("symbol") or ""))
                timeframe = normalize_timeframe(str(entry.get("timeframe") or ""))
                user_id = _clean_user_id(str(entry.get("user_id") or ""))
                created_at = float(entry.get("created_at"))
                raw_direction = entry.get("direction")
                if raw_direction is None or str(raw_direction).strip() == "":
                    direction = BOTH_DIRECTIONS
                elif str(raw_direction).strip().upper() == BOTH_DIRECTIONS:
                    direction = BOTH_DIRECTIONS
                else:
                    direction = normalize_direction(str(raw_direction))
                _validate_allowed(symbol, timeframe, self.allowed_symbols)
                if timeframe not in self.allowed_timeframes:
                    raise SubscriptionError(f"timeframe {timeframe} is not enabled")
                created_at = max(0.0, created_at)
            except (SubscriptionError, TypeError, ValueError) as exc:
                log.warning("ignoring invalid subscription %r: %s", entry, exc)
                continue
            item = Subscription(symbol, timeframe, user_id, created_at, direction)
            if item.key in seen:
                continue
            seen.add(item.key)
            out.append(item)
        out.sort(
            key=lambda item: (
                item.symbol,
                item.timeframe,
                item.direction,
                item.created_at,
                item.user_id,
            )
        )
        return out

    def _save(self) -> None:
        payload = {
            "version": self.VERSION,
            "subscriptions": [item.to_dict() for item in self._items],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temp_name, 0o600)
            except OSError:
                pass
            os.replace(temp_name, self.path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def reload(self) -> list[Subscription]:
        with self._lock:
            self._load(missing_ok=True)
            return list(self._items)

    def all(self, user_id: str | None = None) -> list[Subscription]:
        with self._lock:
            self._load(missing_ok=True)
            if user_id is None:
                return list(self._items)
            who = _clean_user_id(user_id)
            return [item for item in self._items if item.user_id == who]

    def add(
        self,
        symbols: str | Iterable[str],
        timeframes: str | Iterable[str],
        user_id: str,
        direction: str,
        *,
        now: float | None = None,
    ) -> tuple[list[Subscription], list[Subscription]]:
        """Add each symbol/timeframe pair for one direction; return (added, existing)."""
        wanted_symbols = normalize_symbols(symbols)
        wanted_frames = normalize_timeframes(timeframes)
        wanted_direction = normalize_direction(direction)
        if not wanted_symbols:
            raise SubscriptionError("no symbols supplied")
        if not wanted_frames:
            raise SubscriptionError("no timeframes supplied")
        for symbol in wanted_symbols:
            for timeframe in wanted_frames:
                _validate_allowed(symbol, timeframe, self.allowed_symbols)
                if timeframe not in self.allowed_timeframes:
                    raise SubscriptionError(f"timeframe {timeframe} is not enabled")
        who = _clean_user_id(user_id)
        stamp = time.time() if now is None else float(now)
        added: list[Subscription] = []
        existing: list[Subscription] = []
        with self._lock:
            self._load(missing_ok=True)
            current = {item.key: item for item in self._items}
            for symbol in wanted_symbols:
                for timeframe in wanted_frames:
                    key = f"{symbol}|{timeframe}|{who}|{wanted_direction}"
                    if key in current:
                        existing.append(current[key])
                        continue
                    item = Subscription(
                        symbol, timeframe, who, stamp, wanted_direction
                    )
                    current[key] = item
                    added.append(item)
            self._items = sorted(
                current.values(),
                key=lambda item: (
                    item.symbol,
                    item.timeframe,
                    item.direction,
                    item.created_at,
                    item.user_id,
                ),
            )
            if added:
                self._save()
        return added, existing

    def stop(
        self,
        *,
        symbols: str | Iterable[str] | None = None,
        timeframes: str | Iterable[str] | None = None,
        direction: str | None = None,
        user_id: str | None = None,
        everything: bool = False,
    ) -> list[Subscription]:
        """Remove matching active subscriptions and return what was removed."""
        wanted_symbols = normalize_symbols(symbols) if symbols else []
        wanted_frames = normalize_timeframes(timeframes) if timeframes else []
        wanted_direction = normalize_direction(direction) if direction else None
        if (
            not everything
            and not wanted_symbols
            and not wanted_frames
            and not wanted_direction
        ):
            raise SubscriptionError(
                "say what to stop: symbols, timeframes, direction or everything"
            )
        who = _clean_user_id(user_id) if user_id is not None else None
        removed: list[Subscription] = []
        keep: list[Subscription] = []
        with self._lock:
            self._load(missing_ok=True)
            for item in self._items:
                matches = True
                if not everything:
                    if wanted_symbols and item.symbol not in wanted_symbols:
                        matches = False
                    if wanted_frames and item.timeframe not in wanted_frames:
                        matches = False
                    if wanted_direction and item.direction not in (
                        wanted_direction,
                        BOTH_DIRECTIONS,
                    ):
                        matches = False
                if who is not None and item.user_id != who:
                    matches = False
                if matches:
                    removed.append(item)
                else:
                    keep.append(item)
            if removed:
                self._items = keep
                self._save()
        return removed

    def active_pairs(self) -> list[AlertPair]:
        """Group active subscriptions by pair, preserving request start time."""
        grouped: dict[tuple[str, str], list[Subscription]] = {}
        with self._lock:
            self._load(missing_ok=True)
            for item in self._items:
                grouped.setdefault((item.symbol, item.timeframe), []).append(item)
        pairs: list[AlertPair] = []
        for (symbol, timeframe) in sorted(grouped):
            group = grouped[(symbol, timeframe)]
            waiters = tuple(
                AlertWaiter(item.user_id, item.direction, item.created_at)
                for item in sorted(
                    group,
                    key=lambda item: (
                        item.created_at,
                        item.user_id,
                        item.direction,
                    ),
                )
            )
            pairs.append(
                AlertPair(
                    symbol=symbol,
                    timeframe=timeframe,
                    waiters=waiters,
                    since=min(item.created_at for item in group),
                )
            )
        return pairs


def active_pairs_from_file(
    path: Path,
    allowed_symbols: Iterable[str],
) -> list[AlertPair]:
    """Read-only helper used by the runner on every pass."""
    return SubscriptionStore(path, allowed_symbols).active_pairs()
