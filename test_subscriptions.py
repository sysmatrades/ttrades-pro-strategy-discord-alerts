"""Tests for the on-demand subscription store and parsing."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from subscriptions import (
    BOTH_DIRECTIONS,
    DEFAULT_ALLOWED_SYMBOLS,
    SubscriptionError,
    SubscriptionStore,
    normalize_direction,
    normalize_symbols,
    normalize_timeframes,
    parse_mixed_request,
    parse_signal_request,
)


class NormalizationTests(unittest.TestCase):
    def test_timeframe_aliases_are_limited_to_control_frames(self):
        self.assertEqual(
            normalize_timeframes("15,30m,1h"), ["M15", "M30", "H1"]
        )
        for bad in ("M1", "M3", "M5", "H4", "D1"):
            with self.assertRaises(SubscriptionError):
                normalize_timeframes(bad)
        self.assertEqual(normalize_timeframes(""), [])

    def test_symbols_are_upper_and_deduped(self):
        self.assertEqual(
            normalize_symbols("xauusd, eurusd XAUUSD SPOTCRUDE"),
            ["XAUUSD", "EURUSD", "SPOTCRUDE"],
        )
        with self.assertRaises(SubscriptionError):
            normalize_symbols("bad symbol!")

    def test_direction_aliases_and_validation(self):
        self.assertEqual(normalize_direction("bullish"), "BULLISH")
        self.assertEqual(normalize_direction("Bear"), "BEARISH")
        self.assertEqual(normalize_direction("long"), "BULLISH")
        self.assertEqual(normalize_direction("short"), "BEARISH")
        for bad in ("", "sideways", "both"):
            with self.assertRaises(SubscriptionError):
                normalize_direction(bad)


class ParseMixedRequestTests(unittest.TestCase):
    def test_splits_symbols_and_timeframes(self):
        self.assertEqual(
            parse_mixed_request("xauusd, eurusd 30m M15"),
            (["XAUUSD", "EURUSD"], ["M30", "M15"]),
        )
        self.assertEqual(
            parse_mixed_request("h1 nas100 SPOTBRENT"),
            (["NAS100", "SPOTBRENT"], ["H1"]),
        )

    def test_parses_optional_bullish_or_bearish(self):
        self.assertEqual(
            parse_signal_request("xauusd eurusd 30m 15m bullish"),
            (["XAUUSD", "EURUSD"], ["M30", "M15"], "BULLISH"),
        )
        self.assertEqual(
            parse_signal_request("BTCUSD H1 bearish"),
            (["BTCUSD"], ["H1"], "BEARISH"),
        )
        self.assertEqual(parse_signal_request("XAUUSD M30"), (["XAUUSD"], ["M30"], None))

    def test_rejects_conflicting_directions(self):
        with self.assertRaises(SubscriptionError):
            parse_signal_request("XAUUSD M30 bullish bearish")

    def test_rejects_unsupported_timeframe_explicitly(self):
        with self.assertRaises(SubscriptionError):
            parse_mixed_request("XAUUSD M1")


class SubscriptionStoreTests(unittest.TestCase):
    def make_store(self, tmp: str, allowed=("XAUUSD", "EURUSD", "NAS100")):
        return SubscriptionStore(
            Path(tmp) / "subs.json",
            allowed,
            ("M15", "M30", "H1"),
            missing_ok=True,
        )

    def test_add_groups_pairs_and_preserves_requesters(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(tmp)
            added, existing = store.add(
                "XAUUSD,EURUSD", "M30,M15", "alice", "BULLISH", now=1000.0
            )
            self.assertEqual(len(added), 4)
            self.assertEqual(existing, [])
            added2, existing2 = store.add(
                ["XAUUSD"], ["M30"], "bob", "BEARISH", now=1100.0
            )
            self.assertEqual(len(added2), 1)
            self.assertEqual(existing2, [])

            pairs = store.active_pairs()
            by_key = {(p.symbol, p.timeframe): p for p in pairs}
            self.assertEqual(len(by_key), 4)
            pair = by_key[("XAUUSD", "M30")]
            self.assertEqual(pair.user_ids, ("alice", "bob"))
            self.assertEqual(pair.since, 1000.0)
            self.assertEqual(
                dict(pair.user_since),
                {"alice": 1000.0, "bob": 1100.0},
            )
            self.assertEqual(
                [(w.user_id, w.direction, w.since) for w in pair.waiters],
                [
                    ("alice", "BULLISH", 1000.0),
                    ("bob", "BEARISH", 1100.0),
                ],
            )
            self.assertEqual(by_key[("EURUSD", "M15")].user_ids, ("alice",))

    def test_duplicate_request_is_reported_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(tmp)
            store.add("XAUUSD", "M30", "alice", "BULLISH", now=1.0)
            added, existing = store.add("XAUUSD", "M30", "alice", "bullish", now=2.0)
            self.assertEqual(added, [])
            self.assertEqual(len(existing), 1)
            self.assertEqual(len(store.all()), 1)

            # Same user, same pair, other direction is a separate request.
            added_other, existing_other = store.add(
                "XAUUSD", "M30", "alice", "BEARISH", now=3.0
            )
            self.assertEqual(len(added_other), 1)
            self.assertEqual(existing_other, [])
            self.assertEqual(len(store.all()), 2)

    def test_stop_filters_by_pair_direction_and_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(tmp)
            store.add("XAUUSD,EURUSD", "M30,M15", "alice", "BULLISH", now=1.0)
            store.add("XAUUSD", "M30", "alice", "BEARISH", now=1.5)
            store.add("XAUUSD", "M30", "bob", "BULLISH", now=2.0)

            removed = store.stop(
                symbols=["XAUUSD"],
                timeframes=["M30"],
                direction="BULLISH",
                user_id="alice",
            )
            self.assertEqual(
                [(r.symbol, r.timeframe, r.direction, r.user_id) for r in removed],
                [("XAUUSD", "M30", "BULLISH", "alice")],
            )
            # Alice's bearish request, Bob's identical bullish pair and Alice's
            # other pairs remain.
            remaining = {(r.symbol, r.timeframe, r.direction, r.user_id) for r in store.all()}
            self.assertIn(("XAUUSD", "M30", "BEARISH", "alice"), remaining)
            self.assertIn(("XAUUSD", "M30", "BULLISH", "bob"), remaining)
            self.assertIn(("XAUUSD", "M15", "BULLISH", "alice"), remaining)
            self.assertNotIn(("XAUUSD", "M30", "BULLISH", "alice"), remaining)

            # Without a direction, both of Alice's remaining/other directions
            # for that pair are stopped.
            removed_pair = store.stop(symbols=["XAUUSD"], timeframes=["M30"], user_id="alice")
            self.assertEqual(len(removed_pair), 1)
            self.assertEqual(removed_pair[0].direction, "BEARISH")

    def test_stop_direction_only_and_all_for_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(tmp)
            store.add("XAUUSD", "H1,M30,M15", "alice", "BULLISH", now=1.0)
            store.add("XAUUSD", "M30", "alice", "BEARISH", now=1.2)
            store.add("EURUSD", "M30", "bob", "BULLISH", now=2.0)

            removed = store.stop(timeframes=["M30"], user_id="alice")
            self.assertEqual(len(removed), 2)
            self.assertEqual(len(store.all()), 3)

            removed_bull = store.stop(direction="BULLISH", user_id="alice")
            self.assertEqual(len(removed_bull), 2)  # remaining XAUUSD H1+M15
            self.assertTrue(all(r.direction == "BULLISH" for r in removed_bull))
            self.assertEqual(len(store.all()), 1)  # Bob untouched

            removed_all = store.stop(user_id="bob", everything=True)
            self.assertEqual(len(removed_all), 1)
            self.assertEqual(store.all(), [])

    def test_unknown_symbol_timeframe_or_direction_rejected_before_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(tmp)
            with self.assertRaises(SubscriptionError):
                store.add("XAUUSD,UNKNOWN", "M30", "alice", "BULLISH")
            with self.assertRaises(SubscriptionError):
                store.add("XAUUSD", "M1", "alice", "BULLISH")
            with self.assertRaises(SubscriptionError):
                store.add("XAUUSD", "M30", "alice", "sideways")
            self.assertEqual(store.all(), [])

    def test_store_persists_and_reloads_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(tmp)
            store.add("XAUUSD", "M30", "alice", "BEARISH", now=42.0)
            raw = json.loads((Path(tmp) / "subs.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["version"], 1)
            entry = raw["subscriptions"][0]
            self.assertEqual(entry["symbol"], "XAUUSD")
            self.assertEqual(entry["direction"], "BEARISH")
            self.assertEqual(entry["created_at"], 42.0)
            reopened = self.make_store(tmp)
            items = reopened.all("alice")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].timeframe, "M30")
            self.assertEqual(items[0].direction, "BEARISH")

    def test_legacy_entry_without_direction_matches_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "subs.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "subscriptions": [
                            {"symbol": "XAUUSD", "timeframe": "M30", "user_id": "a", "created_at": 1},
                            {"symbol": "XAUUSD", "timeframe": "M5", "user_id": "a", "created_at": 1},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            store = self.make_store(tmp)
            items = store.all()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].direction, BOTH_DIRECTIONS)
            # A direction-specific stop catches a legacy entry too.
            removed = store.stop(direction="BEARISH", user_id="a")
            self.assertEqual(len(removed), 1)

    def test_default_symbols_are_the_confirmed_watchlist(self):
        self.assertEqual(
            DEFAULT_ALLOWED_SYMBOLS,
            ("XAUUSD", "XAUEUR", "XAGUSD", "EURUSD", "GBPUSD", "BTCUSD", "ETHUSD"),
        )


if __name__ == "__main__":
    unittest.main()
