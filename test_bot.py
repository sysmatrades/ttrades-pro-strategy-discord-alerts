"""Bot command registration tests (skipped when discord.py is not installed)."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    import discord  # noqa: F401
    from bot import AlertCommands, AlertControlBot
    HAS_DISCORD = True
except ImportError:  # pragma: no cover - local machines without requirements
    HAS_DISCORD = False


def _cfg(tmp: str):
    return SimpleNamespace(
        discord_bot_token="dummy-token",
        command_prefix="!",
        prefix_commands=True,
        on_demand=True,
        subscriptions_file=Path(tmp) / "subscriptions.json",
        allowed_symbols=["XAUUSD", "EURUSD", "NAS100"],
        owner_user_ids=("111",),
        control_role_ids=("222",),
        discord_guild_id="",
        discord_mention_role_ids=(),
        csv_tz_offset_hours=-5,
        dry_run=True,
        log_level="INFO",
    )


@unittest.skipUnless(HAS_DISCORD, "discord.py is installed on the VPS")
class BotRegistrationTests(unittest.TestCase):
    def test_cog_registers_prefix_and_slash_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            bot = AlertControlBot(cfg)

            async def load():
                await bot.add_cog(AlertCommands(bot))

            asyncio.run(load())
            self.assertEqual(
                sorted(c.name for c in bot.commands),
                ["alerts", "help", "signal", "stop", "symbols"],
            )
            self.assertEqual(
                sorted(c.name for c in bot.tree.get_commands()),
                ["alerts", "signal", "stop", "symbols"],
            )
            signal = bot.tree.get_command("signal")
            self.assertIsNotNone(signal)
            self.assertEqual(
                sorted(opt.name for opt in signal.parameters),
                ["direction", "symbols", "timeframes"],
            )
            self.assertTrue(all(opt.required for opt in signal.parameters))
            direction_opt = next(
                opt for opt in signal.parameters if opt.name == "direction"
            )
            self.assertEqual(
                [(c.name, c.value) for c in direction_opt.choices],
                [("Bullish", "BULLISH"), ("Bearish", "BEARISH")],
            )
            # Add/stop helpers work, include the direction and are scoped to
            # the requesting user.
            msg = bot.add_request(["XAUUSD"], ["M30"], "111", "BULLISH")
            self.assertIn("<@111>", msg)
            self.assertIn("Bullish", msg)
            self.assertEqual(len(bot.store.all("111")), 1)
            self.assertEqual(bot.store.all("111")[0].direction, "BULLISH")

            msg_bear = bot.add_request(["XAUUSD"], ["M30"], "111", "BEARISH")
            self.assertIn("Bearish", msg_bear)
            self.assertEqual(len(bot.store.all("111")), 2)

            stopped_bull = bot.stop_request(
                symbols=["XAUUSD"],
                frames=["M30"],
                direction="BULLISH",
                user_id="111",
                everything=False,
            )
            self.assertIn("Stopped", stopped_bull)
            self.assertIn("Bullish", stopped_bull)
            remaining = bot.store.all("111")
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0].direction, "BEARISH")

            stopped_all = bot.stop_request(
                symbols=[], frames=[], user_id="111", everything=True
            )
            self.assertIn("Stopped", stopped_all)
            self.assertEqual(bot.store.all("111"), [])

    def test_authorization_accepts_owner_and_control_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = AlertControlBot(_cfg(tmp))
            owner = SimpleNamespace(id=111)
            stranger = SimpleNamespace(id=999)
            member = SimpleNamespace(
                id=999, roles=[SimpleNamespace(id=222)]
            )
            self.assertTrue(bot.authorized(owner))
            self.assertFalse(bot.authorized(stranger))
            self.assertTrue(bot.authorized(stranger, member))


if __name__ == "__main__":
    unittest.main()
