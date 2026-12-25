"""Run a Pine indicator against broker bars and post new signals to Discord.

Examples
--------
    python runner.py --once --dry-run
    python runner.py

The process is deliberately stateless between bars except for ``state.json``:
it only evaluates the latest *closed* bar, so a restart cannot replay history.
"""

from __future__ import annotations

import argparse
import logging
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from config import Config, ConfigError
from discord_client import DiscordError, DiscordPoster
from feeds import (
    PINE_TIMEFRAMES,
    TIMEFRAME_SECONDS,
    Bar,
    FeedError,
    GuardrailsFeed,
    closed_bars,
)
from pine_engine import PineEngine, PineError
from signals import (
    Signal,
    extract_signals,
    filter_enabled,
    only_confirmed_cisd_projection,
    render_message,
)
from state import State
from subscriptions import (
    BOTH_DIRECTIONS,
    CONTROL_TIMEFRAMES,
    AlertPair,
    AlertWaiter,
    SubscriptionError,
    SubscriptionStore,
)

log = logging.getLogger("ttrades-pro-alerts")

PINE_TO_APP = {value: key for key, value in PINE_TIMEFRAMES.items()}
PINE_TO_APP.update({"1D": "D1", "1W": "W1", "1H": "H1", "4H": "H4"})
APP_TO_PINE = dict(PINE_TIMEFRAMES)


class RunnerError(RuntimeError):
    pass


def pine_to_app(resolution: str) -> str | None:
    key = str(resolution or "").strip().upper()
    return PINE_TO_APP.get(key)


def timeframes_above(chart_timeframe: str) -> list[str]:
    chart_seconds = TIMEFRAME_SECONDS[chart_timeframe]
    return [
        tf
        for tf, seconds in TIMEFRAME_SECONDS.items()
        if seconds > chart_seconds
    ]


def signal_key(signal: Signal) -> str:
    return "|".join(str(part) for part in signal.key())


class FeedCache:
    """Tiny TTL cache so one pass does not fetch the same series twice."""

    def __init__(
        self,
        feed: GuardrailsFeed,
        ttl: float = 20.0,
        *,
        require_fresh: bool = True,
    ) -> None:
        self.feed = feed
        self.ttl = ttl
        self.require_fresh = require_fresh
        self._items: dict[tuple[str, str, int], tuple[float, list[Bar]]] = {}
        self._lock = threading.Lock()

    def fetch(self, symbol: str, timeframe: str, count: int) -> list[Bar]:
        """Fetch fresh bars without consulting the per-pass TTL cache."""
        return self.feed.get_bars(
            symbol, timeframe, count, require_fresh=self.require_fresh
        )

    def get(self, symbol: str, timeframe: str, count: int) -> list[Bar]:
        key = (symbol.upper(), timeframe.upper(), int(count))
        now = time.monotonic()
        with self._lock:
            hit = self._items.get(key)
            if hit and now - hit[0] <= self.ttl:
                return hit[1]
        bars = self.feed.get_bars(
            symbol, timeframe, count, require_fresh=self.require_fresh
        )
        with self._lock:
            self._items[key] = (now, bars)
        return bars

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


def _now(cfg: Config) -> float:
    return time.time() + cfg.clock_offset_seconds


def _bar_close(bar: Bar, timeframe: str) -> int:
    return int(bar.time) + TIMEFRAME_SECONDS[timeframe]


def _format_bar(bar: Bar) -> str:
    when = datetime.fromtimestamp(int(bar.time), tz=timezone.utc)
    return when.strftime("%Y-%m-%d %H:%M UTC")


def bars_through_now(bars: list[Bar], now: float) -> list[Bar]:
    """Keep bars that have opened by ``now``, including the forming bar.

    ``request.security(..., lookahead_on)`` needs the bar containing the
    current chart time.  Dropping the forming HTF bar would shift every
    ``high[1]`` / ``low[1]`` lookup back by one candle and change SMT/PSP.
    """
    out = [b for b in bars if b.time <= now]
    out.sort(key=lambda b: b.time)
    return out


def _ensure_current_bar(bars: list[Bar], seconds: int, now: float) -> list[Bar]:
    """Append a placeholder for the current HTF candle when the feed lags.

    The placeholder only anchors ``[1]`` / ``[2]`` offsets for lookahead-on
    requests; its OHLC is the last known close.
    """
    if not bars:
        return bars
    period_start = int(now // seconds) * seconds
    if bars[-1].time >= period_start:
        return bars
    last = bars[-1].close
    return bars + [Bar(period_start, last, last, last, last, 0.0)]


def _shift_bars(bars: list[Bar], seconds: int) -> list[Bar]:
    """Return bars with their timestamps shifted for the Pine engine only."""
    if not seconds:
        return bars
    return [
        Bar(
            time=int(bar.time) + seconds,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=bar.volume,
        )
        for bar in bars
    ]


def run_pine(
    cfg: Config,
    engine: PineEngine,
    feed: FeedCache,
    source: str,
    symbol: str,
    chart_symbol: str,
    chart_timeframe: str,
    primary: list[Bar],
    *,
    now: float,
    all_alerts: bool = False,
) -> dict:
    # The model's HTF candles are aggregated from the chart bars by the Pine
    # engine itself.  Only external symbols (SMT/PSP) need extra series.
    securities: dict[tuple[str, str], list[Bar]] = {}
    unavailable: set[tuple[str, str]] = set()
    shift = cfg.pine_shift_for(symbol)
    for attempt in range(6):
        result = engine.run(
            source,
            chart_symbol,
            chart_timeframe,
            _shift_bars(primary, shift),
            {
                key: _shift_bars(value, shift)
                for key, value in securities.items()
            },
            inputs=cfg.inputs,
            tail=3,
            all_alerts=all_alerts,
        )
        if shift:
            # Alert times are matched against the unshifted feed bar in
            # extract_signals(); bar indexes stay valid either way.
            for alert in result.get("alerts") or []:
                if "time" in alert:
                    alert["time"] = int(alert["time"]) - shift * 1000
        missing = result.get("missing") or []
        if not missing:
            return result

        added = False
        for item in missing:
            requested_symbol = (
                str(item.get("symbol") or chart_symbol).strip() or chart_symbol
            )
            resolution = str(item.get("resolution") or "").strip()
            app_tf = pine_to_app(resolution)
            if app_tf is None and resolution.upper() in ("W", "1W"):
                # The mobile candle endpoint exposes M1-D1 only.  Weekly SMT
                # needs W1; let the engine compute na SMT and keep the core
                # model alerts instead of failing the whole timeframe.
                log.warning(
                    "%s %s: weekly data is not available; SMT will be na",
                    requested_symbol, resolution,
                )
                unavailable.add((requested_symbol, resolution.upper()))
                continue
            if app_tf not in TIMEFRAME_SECONDS:
                raise RunnerError(
                    f"indicator requests unsupported timeframe {resolution!r}; "
                    "cTrader supports M1-M30, H1, H4, D1"
                )
            key = (requested_symbol, app_tf)
            if key in securities:
                continue
            fetch_symbol = requested_symbol.split(":")[-1] or symbol
            count = cfg.htf_bars if app_tf in timeframes_above(chart_timeframe) else cfg.bars
            try:
                bars = feed.get(fetch_symbol, app_tf, count)
            except FeedError as exc:
                raise RunnerError(
                    f"cannot supply {requested_symbol} {resolution}: {exc}"
                ) from exc
            if requested_symbol == chart_symbol:
                bars = closed_bars(bars, app_tf, now=now)
            else:
                # SMT uses lookahead_on: keep the forming HTF bar so [1]/[2]
                # line up with TradingView's security series.
                bars = bars_through_now(bars, now)
                bars = _ensure_current_bar(
                    bars, TIMEFRAME_SECONDS[app_tf], now
                )
            if not bars:
                raise RunnerError(
                    f"no {requested_symbol} {resolution} bars for request.security"
                )
            securities[key] = bars
            added = True

        if not added:
            if all(
                (str(item.get("symbol") or chart_symbol).strip() or chart_symbol,
                 str(item.get("resolution") or "").strip().upper()) in unavailable
                for item in missing
            ):
                log.warning(
                    "returning with unavailable weekly series: %s",
                    ", ".join(
                        f"{item.get('symbol')}@{item.get('resolution')}"
                        for item in missing
                    ),
                )
                return result
            keys = ", ".join(
                f"{item.get('symbol')}@{item.get('resolution')}" for item in missing
            )
            raise RunnerError(f"Pine still requests missing data: {keys}")

    raise RunnerError("Pine requested too many nested timeframes")


GRACE_SECONDS = 5.0
RETRY_SECONDS = 5.0
FEED_RETRY_SECONDS = 30.0


@dataclass(frozen=True)
class SeriesWork:
    symbol: str
    timeframe: str
    bars: list[Bar]
    now: float
    user_ids: tuple[str, ...] = ()
    since: float = 0.0
    # Eligible requesters grouped by requested direction:
    # ((BULLISH|BEARISH|BOTH), (user_id, ...)), only for this bar's close.
    mentions_by_direction: tuple[tuple[str, tuple[str, ...]], ...] = ()


class Schedule:
    """Remember when each series can next have a newly closed bar.

    Without this the runner re-fetched every symbol/timeframe on every pass,
    even when its bar had not closed.  On cTrader the connector serialises
    candle refreshes, so that wasted a large part of the pass and delayed the
    series that did have a new bar.
    """

    def __init__(self) -> None:
        self._next: dict[tuple[str, str], float] = {}

    def due(self, state: State, symbol: str, timeframe: str, now: float) -> bool:
        key = (symbol.upper(), timeframe.upper())
        if now < self._next.get(key, 0.0):
            return False
        last_seen = state.last_bar(symbol, timeframe)
        if last_seen is None:
            return True
        return now >= last_seen + TIMEFRAME_SECONDS[timeframe] + GRACE_SECONDS * 2

    def after_bar(self, symbol: str, timeframe: str, bar_time: int) -> None:
        # Check shortly after the *next* bar closes; the feed/cache may need a
        # few seconds before that bar appears, and prepare_series retries if it
        # is still serving the previous one.
        self._next[(symbol.upper(), timeframe.upper())] = (
            int(bar_time) + TIMEFRAME_SECONDS[timeframe] + GRACE_SECONDS * 2
        )

    def next_boundary(
        self, symbol: str, timeframe: str, bar_time: int, now: float
    ) -> None:
        seconds = TIMEFRAME_SECONDS[timeframe]
        elapsed = max(0.0, now - int(bar_time))
        steps = int(elapsed // seconds) + 1
        self._next[(symbol.upper(), timeframe.upper())] = (
            int(bar_time) + steps * seconds + GRACE_SECONDS * 2
        )

    def retry(
        self,
        symbol: str,
        timeframe: str,
        now: float,
        delay: float = RETRY_SECONDS,
    ) -> None:
        self._next[(symbol.upper(), timeframe.upper())] = now + delay


def prepare_series(
    cfg: Config,
    state: State,
    schedule: Schedule,
    symbol: str,
    timeframe: str,
    raw: list[Bar],
    *,
    now: float,
    user_ids: tuple[str, ...] = (),
    user_since: tuple[tuple[str, float], ...] = (),
    waiters: tuple[AlertWaiter, ...] = (),
    since: float = 0.0,
) -> SeriesWork | None:
    """Validate the newest closed bar, or defer this series until later."""
    bars = closed_bars(raw, timeframe, now=now)
    if len(bars) < cfg.min_bars:
        log.warning(
            "%s %s: only %d closed bars (need %d)",
            symbol, timeframe, len(bars), cfg.min_bars,
        )
        schedule.retry(symbol, timeframe, now, 60.0)
        return None

    last = bars[-1]
    bar_close = _bar_close(last, timeframe)
    last_seen = state.last_bar(symbol, timeframe)

    # A new request starts watching from its acceptance time: bars that had
    # already closed before the user asked are history, not live alerts.
    if since > 0 and bar_close <= since:
        log.info(
            "%s %s: baselining at %s (closed before request), watching next bar",
            symbol, timeframe, _format_bar(last),
        )
        state.mark_bar(symbol, timeframe, last.time)
        state.save()
        schedule.after_bar(symbol, timeframe, int(last.time))
        return None

    if last_seen is not None and int(last.time) <= last_seen:
        # A new bar may already be due but the cTrader cache can still be
        # serving the previous one.  Retry briefly instead of sleeping until
        # the next full bar and missing this one entirely.
        next_close = bar_close + TIMEFRAME_SECONDS[timeframe]
        if now - next_close < 2 * TIMEFRAME_SECONDS[timeframe]:
            schedule.retry(symbol, timeframe, now, RETRY_SECONDS)
        else:
            schedule.next_boundary(
                symbol, timeframe, max(int(last.time), last_seen), now
            )
        return None

    age = now - bar_close
    max_age = cfg.max_signal_age_seconds or 2 * TIMEFRAME_SECONDS[timeframe]

    if last_seen is None and cfg.prime_on_start and since <= 0:
        log.info(
            "%s %s: priming at %s (%s), no alert on first run",
            symbol, timeframe, _format_bar(last), f"close {last.close:g}",
        )
        state.mark_bar(symbol, timeframe, last.time)
        state.save()
        schedule.after_bar(symbol, timeframe, int(last.time))
        return None

    if age > max_age:
        log.info(
            "%s %s: newest closed bar %s is %.0fs old; skipping stale signal",
            symbol, timeframe, _format_bar(last), age,
        )
        state.mark_bar(symbol, timeframe, last.time)
        state.save()
        schedule.after_bar(symbol, timeframe, int(last.time))
        return None

    # A user who requested after this bar closed should not be mentioned for
    # it, even when an earlier requester is already watching the same pair.
    # Waiters are grouped by the direction they asked for (Bullish/Bearish).
    if waiters:
        eligible = [
            (waiter.direction, waiter.user_id)
            for waiter in waiters
            if waiter.since < bar_close
        ]
    elif user_since:
        eligible = [
            (BOTH_DIRECTIONS, uid)
            for uid, accepted_at in user_since
            if accepted_at < bar_close
        ]
    else:
        eligible = [(BOTH_DIRECTIONS, uid) for uid in user_ids]

    if (waiters or user_since) and not eligible:
        state.mark_bar(symbol, timeframe, last.time)
        state.save()
        schedule.after_bar(symbol, timeframe, int(last.time))
        return None

    mentions_by_direction = tuple(
        (
            direction,
            tuple(
                dict.fromkeys(
                    uid for item_direction, uid in eligible if item_direction == direction
                )
            ),
        )
        for direction in sorted({direction for direction, _ in eligible})
    )

    log.info(
        "%s %s: evaluating closed bar %s close=%g (%d bars)",
        symbol, timeframe, _format_bar(last), last.close, len(bars),
    )
    return SeriesWork(
        symbol=symbol,
        timeframe=timeframe,
        bars=bars,
        now=now,
        user_ids=tuple(dict.fromkeys(uid for _, uid in eligible)),
        since=since,
        mentions_by_direction=mentions_by_direction,
    )


def _signal_direction(sig: Signal) -> str:
    """Map a classified signal to BULLISH or BEARISH for request matching."""
    if sig.kind == "BUY":
        return "BULLISH"
    if sig.kind == "SELL":
        return "BEARISH"
    blob = f"{sig.title} {sig.message}".lower()
    bull = any(word in blob for word in ("bull", "buy", "long"))
    bear = any(word in blob for word in ("bear", "sell", "short"))
    if bull and not bear:
        return "BULLISH"
    if bear and not bull:
        return "BEARISH"
    return BOTH_DIRECTIONS


def _signal_mentions(work: SeriesWork, sig: Signal) -> tuple[tuple[str, ...], bool]:
    """Return (mentioned user IDs, whether this signal was requested)."""
    if not work.mentions_by_direction:
        return work.user_ids, True
    wanted = _signal_direction(sig)
    users: list[str] = []
    for direction, uids in work.mentions_by_direction:
        if direction in (wanted, BOTH_DIRECTIONS):
            for uid in uids:
                if uid not in users:
                    users.append(uid)
    return tuple(users), bool(users)


def finish_series(
    cfg: Config,
    poster: DiscordPoster,
    state: State,
    schedule: Schedule,
    work: SeriesWork,
    result: dict,
) -> None:
    symbol = work.symbol
    timeframe = work.timeframe
    bars = work.bars
    last = bars[-1]
    bar_close = _bar_close(last, timeframe)

    signals = extract_signals(
        result,
        last_bar_time_ms=int(last.time) * 1000,
        last_bar_index=len(bars) - 1,
        price=float(last.close),
        mode=cfg.alert_mode,
    )
    input_values = {
        str(item.get("title") or ""): item.get("current")
        for item in result.get("inputs") or []
    }
    signals = filter_enabled(signals, input_values)
    signals = only_confirmed_cisd_projection(signals)
    indicator_title = str((result.get("meta") or {}).get("title") or "")
    posted = state.posted_keys(symbol, timeframe, last.time)
    fresh = [sig for sig in signals if signal_key(sig) not in posted]

    if not signals:
        log.info("%s %s: no signal on this bar", symbol, timeframe)
    elif not fresh:
        log.info(
            "%s %s: %d signal(s) already posted for this bar",
            symbol, timeframe, len(signals),
        )
    else:
        for sig in fresh:
            mention_users, requested = _signal_mentions(work, sig)
            if not requested:
                log.info(
                    "%s %s: %s %s skipped (not requested)",
                    symbol, timeframe, sig.kind, sig.title or sig.message,
                )
                state.mark_posted(
                    symbol, timeframe, last.time, [signal_key(sig)]
                )
                state.save()
                continue
            message = render_message(
                sig.message,
                symbol=symbol,
                timeframe=timeframe,
                price=float(last.close),
            )
            poster.send(
                sig,
                symbol=symbol,
                timeframe=timeframe,
                bar_close=bar_close,
                chart_price=float(last.close),
                indicator_title=indicator_title,
                message_template=message,
                mention_user_ids=mention_users,
            )
            # Persist each delivery immediately: if a later signal fails, the
            # ones already posted must not be sent again on the retry.
            state.mark_posted(symbol, timeframe, last.time, [signal_key(sig)])
            state.save()
            log.info(
                "posted %s %s %s: %s",
                sig.kind, symbol, timeframe, message or sig.title,
            )

    state.mark_bar(symbol, timeframe, last.time)
    state.save()
    schedule.after_bar(symbol, timeframe, int(last.time))


def run_once(
    cfg: Config,
    feed: FeedCache,
    engine: PineEngine,
    poster: DiscordPoster,
    state: State,
    schedule: Schedule,
    pine_pool: ThreadPoolExecutor,
    *,
    now: float | None = None,
) -> None:
    source = cfg.pine_file.read_text(encoding="utf-8-sig")
    now = _now(cfg) if now is None else now

    if cfg.on_demand:
        try:
            pairs = SubscriptionStore(
                cfg.subscriptions_file,
                cfg.allowed_symbols,
                allowed_timeframes=CONTROL_TIMEFRAMES,
            ).active_pairs()
        except SubscriptionError as exc:
            log.error("cannot read subscriptions: %s", exc)
            return
        pair_for = {(pair.symbol, pair.timeframe): pair for pair in pairs}
    else:
        pairs = [
            AlertPair(symbol=symbol, timeframe=timeframe)
            for symbol in cfg.symbols
            for timeframe in cfg.timeframes
        ]

    due: list[AlertPair] = [
        pair
        for pair in pairs
        if schedule.due(state, pair.symbol, pair.timeframe, now)
    ]
    if not due:
        return

    pine_jobs: dict[Future[dict], SeriesWork] = {}
    # Fetch all due series at once.  On cTrader the connector may still queue
    # some refreshes behind others, but overlapping the waits keeps one slow
    # symbol from delaying every later symbol.
    with ThreadPoolExecutor(
        max_workers=len(due), thread_name_prefix="feed"
    ) as fetch_pool:
        fetchers = {
            fetch_pool.submit(
                feed.fetch, pair.symbol, pair.timeframe, cfg.bars
            ): pair
            for pair in due
        }
        for future in as_completed(fetchers):
            pair = fetchers[future]
            symbol, timeframe = pair.symbol, pair.timeframe
            try:
                raw = future.result()
            except FeedError as exc:
                log.warning("%s %s: feed unavailable: %s", symbol, timeframe, exc)
                schedule.retry(symbol, timeframe, now, FEED_RETRY_SECONDS)
                continue
            except Exception as exc:  # noqa: BLE001 - keep other series alive
                log.exception("%s %s: feed failed: %s", symbol, timeframe, exc)
                schedule.retry(symbol, timeframe, now, FEED_RETRY_SECONDS)
                continue

            work = prepare_series(
                cfg,
                state,
                schedule,
                symbol,
                timeframe,
                raw,
                now=now,
                user_ids=pair.user_ids,
                user_since=pair.user_since,
                waiters=pair.waiters if cfg.on_demand else (),
                since=pair.since if cfg.on_demand else 0.0,
            )
            if work is None:
                continue
            pine_future = pine_pool.submit(
                run_pine,
                cfg,
                engine,
                feed,
                source,
                work.symbol,
                cfg.chart_symbol_for(work.symbol),
                work.timeframe,
                work.bars,
                now=work.now,
            )
            pine_jobs[pine_future] = work

    # Pine jobs started as soon as their candles arrived; collect them here so
    # posting and state updates stay on the main thread.
    for future in as_completed(pine_jobs):
        work = pine_jobs[future]
        try:
            result = future.result()
        except (PineError, RunnerError, FeedError) as exc:
            log.error("%s %s: %s", work.symbol, work.timeframe, exc)
            schedule.retry(
                work.symbol, work.timeframe, now, FEED_RETRY_SECONDS
            )
            continue
        except Exception as exc:  # noqa: BLE001 - keep other series alive
            log.exception("%s %s: %s", work.symbol, work.timeframe, exc)
            schedule.retry(
                work.symbol, work.timeframe, now, FEED_RETRY_SECONDS
            )
            continue

        try:
            finish_series(cfg, poster, state, schedule, work, result)
        except (DiscordError, FeedError, RunnerError) as exc:
            log.error("%s %s: %s", work.symbol, work.timeframe, exc)
            schedule.retry(
                work.symbol, work.timeframe, now, FEED_RETRY_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 - keep other series alive
            log.exception("%s %s: %s", work.symbol, work.timeframe, exc)
            schedule.retry(
                work.symbol, work.timeframe, now, FEED_RETRY_SECONDS
            )

    state.prune()
    state.save()


def build_runtime(cfg: Config) -> tuple[FeedCache, PineEngine, DiscordPoster, State]:
    account = cfg.guardrails_account
    feed = GuardrailsFeed(
        cfg.guardrails_url,
        cfg.guardrails_token,
        account=account,
        source=cfg.data_source,
        time_shift=cfg.mt5_time_shift_seconds if cfg.data_source == "mt5" else 0,
    )
    if cfg.data_source == "ctrader" and not account:
        discovered = feed.ctrader_account()
        if not discovered:
            raise ConfigError(
                "no cTrader account is connected; re-authorize cTrader in "
                "GuardRails or set DATA_SOURCE=mt5 for the MT5 bridge"
            )
        feed.account = discovered
        log.info("using cTrader account %s", discovered)

    engine = PineEngine(Path(__file__).resolve().parent / "js" / "run_pine.mjs")
    poster = DiscordPoster(
        webhook_url=cfg.discord_webhook_url,
        bot_token=cfg.discord_bot_token,
        channel_id=cfg.discord_channel_id,
        dry_run=cfg.dry_run,
        mention_role_ids=cfg.discord_mention_role_ids,
        tz_offset_hours=cfg.csv_tz_offset_hours,
    )
    state = State(cfg.state_file)
    return FeedCache(feed), engine, poster, state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pine -> Discord alert runner")
    parser.add_argument("--once", action="store_true", help="evaluate one pass and exit")
    parser.add_argument("--dry-run", action="store_true", help="print Discord payloads")
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)

    try:
        cfg = Config.load()
    except ConfigError as exc:
        print(f"config error: {exc}")
        return 2
    if args.dry_run:
        cfg.dry_run = True
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    log.info(
        "starting: %s %s source=%s dry_run=%s pine=%s",
        "on-demand" if cfg.on_demand else ",".join(cfg.symbols),
        f"subscriptions={cfg.subscriptions_file}" if cfg.on_demand
        else ",".join(cfg.timeframes),
        cfg.data_source, cfg.dry_run, cfg.pine_file.name,
    )
    if cfg.on_demand:
        try:
            active = SubscriptionStore(
                cfg.subscriptions_file,
                cfg.allowed_symbols,
                allowed_timeframes=CONTROL_TIMEFRAMES,
            ).active_pairs()
        except SubscriptionError as exc:
            log.error("cannot read subscriptions: %s", exc)
            return 2
        log.info(
            "allowed symbols: %s; active now: %s",
            ",".join(cfg.allowed_symbols),
            ", ".join(pair.key for pair in active) or "none (waiting for requests)",
        )
    try:
        feed, engine, poster, state = build_runtime(cfg)
    except (ConfigError, PineError, DiscordError) as exc:
        log.error("startup failed: %s", exc)
        return 2

    schedule = Schedule()
    pine_workers = max(1, min(2, os.cpu_count() or 1))
    pine_pool = ThreadPoolExecutor(
        max_workers=pine_workers, thread_name_prefix="pine"
    )
    try:
        if args.once:
            run_once(cfg, feed, engine, poster, state, schedule, pine_pool)
            return 0

        while True:
            try:
                run_once(cfg, feed, engine, poster, state, schedule, pine_pool)
            except KeyboardInterrupt:
                log.info("stopped")
                return 0
            except Exception:  # noqa: BLE001 - keep the alert loop alive
                log.exception("pass failed; retrying in %ss", cfg.poll_seconds)
            time.sleep(cfg.poll_seconds)
    finally:
        pine_pool.shutdown(wait=True)
        engine.close()


if __name__ == "__main__":
    raise SystemExit(main())
