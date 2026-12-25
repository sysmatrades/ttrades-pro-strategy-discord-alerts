"""On-demand filtering and request-time boundary tests for runner.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from feeds import Bar, FeedError, TIMEFRAME_SECONDS
from runner import (
    Schedule,
    SeriesWork,
    _signal_mentions,
    finish_series,
    prepare_series,
    run_once,
)
from signals import Signal, only_confirmed_cisd_projection
from state import State
from subscriptions import AlertWaiter, SubscriptionStore


class ConfirmedSignalFilterTests(unittest.TestCase):
    def test_only_combined_cisd_projection_is_kept(self):
        signals = [
            Signal("BUY", "Bullish CISD + Projection Formed", "Bullish CISD + Projection Formed @ 1.0", "alert", 1.0, 1),
            Signal("BUY", "Bullish CISD", "Bullish CISD @ 1.0", "alert", 1.0, 1),
            Signal("BUY", "TTFM° Bullish Projection", "Fractal Model° [Pro+]: Bullish Projection Formed", "alert", 1.0, 1),
            Signal("BUY", "Bullish Early CISD", "Bullish Early CISD (C2) + Projection Formed", "alert", 1.0, 1),
        ]
        kept = only_confirmed_cisd_projection(signals)
        self.assertEqual([s.title for s in kept], ["Bullish CISD + Projection Formed"])


def _bars(last_time: int, count: int = 80, step: int = 300) -> list[Bar]:
    start = last_time - (count - 1) * step
    out = []
    for i in range(count):
        price = 100.0 + i * 0.01
        out.append(Bar(start + i * step, price, price + 0.2, price - 0.2, price + 0.05, 10))
    return out


def _cfg(**overrides):
    base = dict(
        symbols=["XAUUSD"],
        timeframes=["M15"],
        pine_file=Path(__file__).with_name("test.pine"),
        on_demand=True,
        subscriptions_file=Path("unused.json"),
        allowed_symbols=["XAUUSD", "EURUSD", "NAS100"],
        min_bars=60,
        bars=80,
        prime_on_start=True,
        max_signal_age_seconds=0,
        inputs={},
        chart_symbols={},
        alert_mode="cross",
        dry_run=True,
        data_source="ctrader",
    )
    base.update(overrides)
    cfg = SimpleNamespace(**base)
    cfg.chart_symbol_for = lambda symbol: cfg.chart_symbols.get(symbol, symbol)
    cfg.pine_shift_for = lambda symbol: 0
    return cfg


class PrepareSeriesOnDemandTests(unittest.TestCase):
    def test_bar_closed_before_request_only_baselines(self):
        cfg = _cfg()
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            last = 1_000_000
            now = last + 1800 + 5
            # The request arrived just before the current bar ends, so the
            # newest closed bar predates the request and must not alert.
            work = prepare_series(
                cfg, state, schedule, "XAUUSD", "M30", _bars(last, step=1800),
                now=now, user_ids=("alice",), since=now - 3,
            )
            self.assertIsNone(work)
            self.assertEqual(state.last_bar("XAUUSD", "M30"), last)

    def test_first_bar_closing_after_request_is_evaluated_with_mentions(self):
        cfg = _cfg(prime_on_start=True)
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            last = 1_000_000
            now = last + 1800 + 5
            # Request arrived while the prior bar was still forming; that bar
            # closes after the request and is the first eligible alert bar.
            since = last - 60
            work = prepare_series(
                cfg, state, schedule, "XAUUSD", "M30", _bars(last, step=1800),
                now=now, user_ids=("alice", "bob"), since=since,
            )
            self.assertIsNotNone(work)
            self.assertEqual(work.user_ids, ("alice", "bob"))
            self.assertEqual(work.since, since)
            self.assertIsNone(state.last_bar("XAUUSD", "M30"))


    def test_late_joiner_is_not_mentioned_for_bar_closed_before_their_request(self):
        cfg = _cfg(prime_on_start=True)
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            last = 1_000_000
            now = last + 1800 + 5
            # Alice asked before the bar closed; Bob asked after it closed.
            work = prepare_series(
                cfg, state, schedule, "XAUUSD", "M30", _bars(last, step=1800),
                now=now,
                user_ids=("alice", "bob"),
                user_since=(("alice", last + 100), ("bob", last + 1800)),
                since=last + 100,
            )
            self.assertIsNotNone(work)
            self.assertEqual(work.user_ids, ("alice",))

    def test_waiters_are_grouped_by_direction_for_mentions(self):
        cfg = _cfg(prime_on_start=True)
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            last = 1_000_000
            now = last + 1800 + 5
            work = prepare_series(
                cfg, state, schedule, "XAUUSD", "M30", _bars(last, step=1800),
                now=now,
                waiters=(
                    AlertWaiter("alice", "BULLISH", last + 100),
                    AlertWaiter("bob", "BEARISH", last + 100),
                    AlertWaiter("carol", "BULLISH", last + 200),
                    AlertWaiter("dave", "BEARISH", last + 1800),
                ),
                since=last + 100,
            )
            self.assertIsNotNone(work)
            bull = Signal("BUY", "Bullish CISD + Projection Formed", "", "alert", 1.0, last)
            bear = Signal("SELL", "Bearish CISD + Projection Formed", "", "alert", 1.0, last)
            self.assertEqual(_signal_mentions(work, bull), (("alice", "carol"), True))
            self.assertEqual(_signal_mentions(work, bear), (("bob",), True))

    def test_direction_without_a_waiter_is_not_delivered(self):
        cfg = _cfg(prime_on_start=True)
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            last = 1_000_000
            now = last + 1800 + 5
            work = prepare_series(
                cfg, state, schedule, "XAUUSD", "M30", _bars(last, step=1800),
                now=now,
                waiters=(AlertWaiter("alice", "BULLISH", last + 100),),
                since=last + 100,
            )
            self.assertIsNotNone(work)
            bear = Signal("SELL", "Bearish CISD + Projection Formed", "", "alert", 1.0, last)
            self.assertEqual(_signal_mentions(work, bear), ((), False))


class FinishSeriesDirectionTests(unittest.TestCase):
    def _result(self, last_time: int, direction: str) -> dict:
        return {
            "alerts": [
                {
                    "time": last_time * 1000,
                    "bar": 0,
                    "message": (
                        f"Fractal Model° [Pro+] | XAUUSD | 1H-1D | "
                        f"{direction} CISD + Projection Formed @ 1.0"
                    ),
                }
            ],
            "inputs": [
                {"title": "CISD", "current": True},
                {"title": "Projection", "current": True},
            ],
            "meta": {"title": "Fractal Model° [Pro+]"},
        }

    def test_unrequested_direction_is_not_posted(self):
        cfg = _cfg()
        last = 1_000_000
        bars = _bars(last, step=1800)
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            sent: list[tuple] = []

            class Poster:
                def send(self, *args, **kwargs):
                    sent.append((args, kwargs))

            work = SeriesWork(
                symbol="XAUUSD",
                timeframe="M30",
                bars=bars,
                now=last + 1805,
                user_ids=("alice",),
                since=last + 100,
                mentions_by_direction=(("BULLISH", ("alice",)),),
            )
            finish_series(
                cfg, Poster(), state, schedule, work,
                self._result(last, "Bearish"),
            )
            self.assertEqual(sent, [])
            self.assertEqual(state.last_bar("XAUUSD", "M30"), last)

    def test_matching_direction_is_posted_with_only_its_requesters(self):
        cfg = _cfg()
        last = 1_000_000
        bars = _bars(last, step=1800)
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            sent: list[tuple] = []

            class Poster:
                def send(self, sig, **kwargs):
                    sent.append((sig, kwargs))

            work = SeriesWork(
                symbol="XAUUSD",
                timeframe="M30",
                bars=bars,
                now=last + 1805,
                user_ids=("alice", "bob"),
                since=last + 100,
                mentions_by_direction=(
                    ("BULLISH", ("alice",)),
                    ("BEARISH", ("bob",)),
                ),
            )
            finish_series(
                cfg, Poster(), state, schedule, work,
                self._result(last, "Bearish"),
            )
            self.assertEqual(len(sent), 1)
            sig, kwargs = sent[0]
            self.assertEqual(sig.kind, "SELL")
            self.assertEqual(kwargs["mention_user_ids"], ("bob",))


class RunOnceFilteringTests(unittest.TestCase):
    def test_run_once_fetches_only_requested_pairs(self):
        cfg = _cfg()
        with tempfile.TemporaryDirectory() as tmp:
            subs_path = Path(tmp) / "subs.json"
            store = SubscriptionStore(subs_path, cfg.allowed_symbols, ("M15", "M30", "H1"))
            store.add("EURUSD", "M30", "alice", "BULLISH", now=100.0)
            cfg.subscriptions_file = subs_path
            state = State(Path(tmp) / "state.json")
            schedule = Schedule()
            fetched: list[tuple[str, str]] = []

            class FakeFeed:
                def fetch(self, symbol, timeframe, count):
                    fetched.append((symbol, timeframe))
                    raise FeedError("fake feed")

            from concurrent.futures import Future

            class Pool:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def submit(self, fn, *args, **kwargs):
                    future: Future = Future()
                    try:
                        future.set_result(fn(*args, **kwargs))
                    except Exception as exc:  # noqa: BLE001
                        future.set_exception(exc)
                    return future

            import runner as runner_mod
            old_pool = runner_mod.ThreadPoolExecutor
            runner_mod.ThreadPoolExecutor = lambda **kwargs: Pool()
            try:
                run_once(
                    cfg,
                    FakeFeed(),
                    object(),
                    object(),
                    state,
                    schedule,
                    object(),
                    now=200.0,
                )
            finally:
                runner_mod.ThreadPoolExecutor = old_pool

            # Only the active M30 request is fetched; H1/M15 and the default
            # SYMBOLS/TIMEFRAMES grid are not.
            self.assertEqual(fetched, [("EURUSD", "M30")])


if __name__ == "__main__":
    unittest.main()
