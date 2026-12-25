"""Check that on-demand alerts ping only the users waiting on the pair."""

from __future__ import annotations

import unittest

try:
    from discord_client import DiscordPoster
    from signals import Signal
    HAS_REQUESTS = True
except ImportError:  # requests is installed on the VPS
    HAS_REQUESTS = False


@unittest.skipUnless(HAS_REQUESTS, "requests is installed on the VPS")
class MentionPayloadTests(unittest.TestCase):
    def test_requester_is_mentioned_and_allowed(self):
        poster = DiscordPoster(dry_run=True, tz_offset_hours=-5)
        signal = Signal(
            kind="BUY", title="Bullish CISD", message="Bullish CISD on XAUUSD M30",
            source="alert", price=2000.0, bar_time=1_700_000_000,
        )
        payload = poster.build_payload(
            signal, symbol="XAUUSD", timeframe="M30", bar_close=1_700_000_000,
            chart_price=2000.0, mention_user_ids=("111", "222"),
        )
        self.assertEqual(payload["content"], "<@111> <@222>")
        self.assertEqual(payload["allowed_mentions"]["users"], ["111", "222"])
        self.assertEqual(payload["allowed_mentions"]["parse"], [])

    def test_no_mentions_when_none_waiting(self):
        poster = DiscordPoster(dry_run=True)
        signal = Signal("SELL", "Bearish C3", "Bearish C3", "alert", 1.0, 1)
        payload = poster.build_payload(
            signal, symbol="EURUSD", timeframe="M15", bar_close=1,
            chart_price=1.0, mention_user_ids=(),
        )
        self.assertNotIn("content", payload)
        self.assertEqual(payload["allowed_mentions"]["users"], [])


if __name__ == "__main__":
    unittest.main()
