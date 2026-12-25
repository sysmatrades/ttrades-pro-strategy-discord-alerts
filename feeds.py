"""Market data feeds for the Pine alert runner.

The runner reads bars from the GuardRails backend:

* ``ctrader``  -> ``/api/mobile/candles`` (cTrader Open API via the connector)
* ``mt5``      -> ``/api/mobile/candles`` (MT5 EA bridge, broker server time)

Only closed bars are returned to the caller.  The cTrader endpoint answers
from a cache and queues a fresh ``CANDLES`` command when the cache is stale,
so ``get_bars`` polls briefly until the connector has answered.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Iterable

import requests

log = logging.getLogger(__name__)

TIMEFRAME_SECONDS: dict[str, int] = {
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}

# cTrader / app timeframe -> Pine Script timeframe string.
PINE_TIMEFRAMES: dict[str, str] = {
    "M15": "15",
    "M30": "30",
    "H1": "60",
    "H4": "240",
    "D1": "D",
}


class FeedError(RuntimeError):
    """A market-data request failed or returned no usable bars."""


@dataclass(frozen=True)
class Bar:
    time: int  # bar open time, Unix seconds (UTC for cTrader)
    open: float
    high: float
    low: float
    close: float
    volume: float

    def to_pine(self) -> dict:
        """Candle shape expected by the OpenPineScript library (time in ms)."""
        return {
            "time": int(self.time) * 1000,
            "open": float(self.open),
            "high": float(self.high),
            "low": float(self.low),
            "close": float(self.close),
            "volume": float(self.volume),
        }


def _as_bar(raw: dict) -> Bar | None:
    try:
        return Bar(
            time=int(float(raw["time"])),
            open=float(raw["open"]),
            high=float(raw["high"]),
            low=float(raw["low"]),
            close=float(raw["close"]),
            volume=float(raw.get("volume") or 0),
        )
    except (KeyError, TypeError, ValueError):
        return None


def closed_bars(
    bars: Iterable[Bar],
    timeframe: str,
    *,
    now: float | None = None,
    grace: float = 5.0,
) -> list[Bar]:
    """Drop the forming bar and any bar whose close is in the future."""
    seconds = TIMEFRAME_SECONDS[timeframe]
    cutoff = (now if now is not None else time.time()) - grace
    out = [b for b in bars if b.time + seconds <= cutoff]
    out.sort(key=lambda b: b.time)
    return out


class GuardrailsFeed:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        account: str = "",
        source: str = "ctrader",
        timeout: float = 30.0,
        poll_interval: float = 5.0,
        max_wait: float = 25.0,
        time_shift: int = 0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.account = account.strip()
        self.source = source.strip().lower()
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.max_wait = max_wait
        # MT5's EA reports broker-server time.  A negative shift converts it
        # to UTC (e.g. -7200 for a GMT+2 server).  cTrader bars are UTC.
        self.time_shift = int(time_shift)
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": "ttrades-pro-alerts/1.0",
        })
        # The runner prefetches several series at once.  requests.Session is
        # not guaranteed to be thread-safe, so serialise the HTTP call only;
        # the freshness polling sleeps happen outside this lock.
        self._request_lock = threading.Lock()

    # ---------- account discovery ----------

    def list_accounts(self) -> list[dict]:
        response = self.session.get(f"{self.base_url}/api/mobile/accounts", timeout=self.timeout)
        response.raise_for_status()
        return list(response.json().get("accounts") or [])

    def ctrader_account(self) -> str:
        """Return the first cTrader account key, e.g. ``ctrader:49628091``."""
        for account in self.list_accounts():
            if str(account.get("platform") or "").lower() == "ctrader":
                login = str(account.get("login") or "").strip()
                if login:
                    return login
        return ""

    # ---------- bars ----------

    def get_bars(
        self,
        symbol: str,
        timeframe: str,
        count: int = 500,
        *,
        require_fresh: bool = True,
    ) -> list[Bar]:
        timeframe = timeframe.strip().upper()
        if timeframe not in TIMEFRAME_SECONDS:
            raise FeedError(f"unsupported timeframe {timeframe!r}")

        if self.source not in ("ctrader", "mt5"):
            raise FeedError(f"unsupported data source {self.source!r}")
        if not self.account:
            raise FeedError(
                "GUARDRAILS_ACCOUNT is empty; run the cTrader link first"
            )
        return self._shift(
            self._get_broker(symbol, timeframe, count, require_fresh=require_fresh)
        )

    def _shift(self, bars: list[Bar]) -> list[Bar]:
        if not self.time_shift:
            return bars
        return [
            Bar(
                time=b.time + self.time_shift,
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=b.volume,
            )
            for b in bars
        ]

    def _get_broker(
        self,
        symbol: str,
        timeframe: str,
        count: int,
        *,
        require_fresh: bool,
    ) -> list[Bar]:
        params = {
            "account": self.account,
            "symbol": symbol,
            "timeframe": timeframe,
            "count": max(1, min(500, int(count))),
        }
        deadline = time.monotonic() + self.max_wait
        last_payload: dict = {}
        last_error: Exception | None = None

        while True:
            try:
                with self._request_lock:
                    response = self.session.get(
                        f"{self.base_url}/api/mobile/candles",
                        params=params,
                        timeout=self.timeout,
                    )
                response.raise_for_status()
                last_payload = response.json()
                last_error = None
            except Exception as exc:  # noqa: BLE001 - retry until the deadline
                last_error = exc
                last_payload = {}

            raw_bars = last_payload.get("candles") or []
            bars = [b for b in (_as_bar(raw) for raw in raw_bars) if b]
            fresh = bool(bars) and not bool(last_payload.get("stale"))

            if bars and (fresh or not require_fresh):
                bars.sort(key=lambda b: b.time)
                return bars
            if time.monotonic() >= deadline:
                if bars:
                    log.warning(
                        "%s %s: serving stale bars after %.0fs (stale=%s)",
                        symbol, timeframe, self.max_wait, last_payload.get("stale"),
                    )
                    bars.sort(key=lambda b: b.time)
                    return bars
                if last_error:
                    raise FeedError(
                        f"no bars for {symbol} {timeframe}: {last_error}"
                    ) from last_error
                raise FeedError(
                    f"no bars for {symbol} {timeframe} after {self.max_wait:.0f}s"
                )
            time.sleep(self.poll_interval)
