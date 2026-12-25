"""Discord command bot for on-demand Ttrades Pro Strategy alerts.

Users request the pairs, timeframes (M15/M30/H1) and direction (Bullish or
Bearish) they want watched and stop them again.  The runner reads the same
``subscriptions.json`` and evaluates only those pairs, mentioning the
requester when a matching CISD + Projection Formed alert fires.
"""

from __future__ import annotations

import logging
import os

import discord
from discord import app_commands
from discord.ext import commands

from config import Config, ConfigError
from subscriptions import (
    BOTH_DIRECTIONS,
    CONTROL_TIMEFRAMES,
    DIRECTIONS,
    SubscriptionError,
    SubscriptionStore,
    direction_label,
    normalize_direction,
    normalize_symbols,
    normalize_timeframes,
    parse_signal_request,
)

log = logging.getLogger("ttrades-pro-alerts-bot")

DIRECTION_CHOICES = [
    app_commands.Choice(name="Bullish", value="BULLISH"),
    app_commands.Choice(name="Bearish", value="BEARISH"),
]

HELP_TEXT = (
    "**Pine signal alerts — CISD + Projection Formed**\n"
    "`/signal symbols:XAUUSD,EURUSD timeframes:M30,H1 direction:Bullish` — "
    "request alerts\n"
    "`/alerts` — show your active requests\n"
    "`/stop symbols:XAUUSD timeframes:M15 direction:Bullish` — stop matching requests\n"
    "`/stop all:true` — stop everything you requested\n"
    "`/symbols` — show enabled symbols and timeframes\n"
    "Prefix alternatives: `!signal XAUUSD,EURUSD M30,H1 bullish`, `!alerts`, "
    "`!stop XAUUSD M30 bullish`, `!stop all`, `!symbols`.\n"
    "Timeframes: M15, M30, H1. Direction: Bullish or Bearish."
)


class AlertControlBot(commands.Bot):
    def __init__(self, cfg: Config) -> None:
        intents = discord.Intents.default()
        if cfg.prefix_commands:
            intents.message_content = True
        super().__init__(
            command_prefix=cfg.command_prefix
            if cfg.prefix_commands
            else commands.when_mentioned,
            intents=intents,
            help_command=None,
        )
        self.cfg = cfg
        self.store = SubscriptionStore(
            cfg.subscriptions_file,
            cfg.allowed_symbols,
            CONTROL_TIMEFRAMES,
        )
        self.allowed_frames = tuple(
            frame
            for frame in CONTROL_TIMEFRAMES
            if frame in self.store.allowed_timeframes
        )

    # ----- authorization & helpers --------------------------------------
    def authorized(self, user: discord.abc.User, member: object = None) -> bool:
        if str(user.id) in self.cfg.owner_user_ids:
            return True
        role_ids = {
            int(role) for role in self.cfg.control_role_ids if str(role).isdigit()
        }
        if not role_ids:
            return False
        actor = member if member is not None else user
        roles = getattr(actor, "roles", None) or []
        return bool(
            {int(role.id) for role in roles if getattr(role, "id", None)} & role_ids
        )

    def denied_text(self) -> str:
        if not self.cfg.owner_user_ids and not self.cfg.control_role_ids:
            return (
                "Alert control is not configured yet. Set OWNER_USER_IDS or "
                "CONTROL_ROLE_IDS in .env."
            )
        return "You are not authorized to control Ttrades Pro alerts."

    @staticmethod
    def format_subscriptions(items) -> str:
        return ", ".join(
            f"`{item.symbol} {item.timeframe}` ({direction_label(item.direction)})"
            for item in items
        )

    def watch_summary(self) -> str:
        pairs = self.store.active_pairs()
        if not pairs:
            return "Currently watching: nothing."
        lines: list[str] = []
        for pair in pairs:
            by_direction: dict[str, list[str]] = {}
            for waiter in pair.waiters:
                bucket = by_direction.setdefault(waiter.direction, [])
                if waiter.user_id not in bucket:
                    bucket.append(waiter.user_id)
            parts: list[str] = []
            for direction in (*DIRECTIONS, BOTH_DIRECTIONS):
                users = by_direction.get(direction) or []
                if users:
                    parts.append(
                        f"{direction_label(direction)}: "
                        + " ".join(f"<@{uid}>" for uid in users)
                    )
            lines.append(f"`{pair.symbol} {pair.timeframe}` — " + ", ".join(parts))
        return "Currently watching:\n" + "\n".join(lines)

    def help_text(self) -> str:
        return (
            HELP_TEXT
            + f"\nAllowed symbols: `{', '.join(self.cfg.allowed_symbols)}`"
        )

    def add_request(
        self,
        symbols: list[str],
        frames: list[str],
        user_id: str,
        direction: str,
    ) -> str:
        added, existing = self.store.add(symbols, frames, user_id, direction)
        if not added and existing:
            return f"Already watching {self.format_subscriptions(existing)}."
        label = direction_label(normalize_direction(direction))
        text = (
            f"<@{user_id}> watching {self.format_subscriptions(added)}. "
            f"{label} CISD + Projection Formed alerts will mention you here. "
            "Bars that already closed were skipped."
        )
        if existing:
            text += f"\nAlready watching: {self.format_subscriptions(existing)}."
        return text

    def stop_request(
        self,
        *,
        symbols: list[str] | None,
        frames: list[str] | None,
        direction: str | None = None,
        user_id: str,
        everything: bool,
    ) -> str:
        removed = self.store.stop(
            symbols=symbols or None,
            timeframes=frames or None,
            direction=direction or None,
            user_id=user_id,
            everything=everything,
        )
        if not removed:
            return "Nothing matched your active requests."
        return f"Stopped {self.format_subscriptions(removed)}."

    async def setup_hook(self) -> None:
        if not self.cfg.discord_bot_token:
            raise ConfigError("DISCORD_BOT_TOKEN is required for the control bot")
        if not self.cfg.owner_user_ids and not self.cfg.control_role_ids:
            raise ConfigError(
                "Set OWNER_USER_IDS and/or CONTROL_ROLE_IDS before starting the bot"
            )
        await self.add_cog(AlertCommands(self))
        guild_raw = (
            self.cfg.discord_guild_id or os.environ.get("DISCORD_GUILD_ID", "")
        ).strip()
        try:
            if guild_raw:
                guild = discord.Object(id=int(guild_raw))
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
                log.info("synced slash commands to guild %s", guild_raw)
            else:
                await self.tree.sync()
                log.info("synced global slash commands")
        except Exception:  # noqa: BLE001 - prefix commands still work
            log.exception("slash-command sync failed; prefix commands remain available")
        log.info(
            "control bot ready: allowed symbols=%s timeframes=%s store=%s",
            ",".join(self.cfg.allowed_symbols),
            ",".join(self.allowed_frames),
            self.store.path,
        )

    async def on_ready(self) -> None:
        if self.user:
            log.info("logged in as %s (%s)", self.user.name, self.user.id)


class AlertCommands(commands.Cog):
    def __init__(self, bot: AlertControlBot) -> None:
        self.bot = bot

    # ----- prefix commands ----------------------------------------------
    @commands.command(name="signal", aliases=["alert", "watch"])
    async def prefix_alert(self, ctx: commands.Context, *, query: str = "") -> None:
        if not self.bot.authorized(ctx.author, ctx.author):
            await ctx.reply(self.bot.denied_text(), mention_author=False)
            return
        try:
            symbols, frames, direction = parse_signal_request(query)
        except SubscriptionError as exc:
            await ctx.reply(f"Could not parse request: {exc}", mention_author=False)
            return
        if not symbols or not frames:
            await ctx.reply(
                "Say symbols, timeframes and direction: `!signal XAUUSD M30 bullish`.\n"
                + self.bot.help_text(),
                mention_author=False,
            )
            return
        if direction is None:
            await ctx.reply(
                "Specify the direction: `bullish` or `bearish`.\n"
                "Example: `!signal XAUUSD M30 bullish`.",
                mention_author=False,
            )
            return
        try:
            text = self.bot.add_request(
                symbols, frames, str(ctx.author.id), direction
            )
        except SubscriptionError as exc:
            await ctx.reply(f"Could not add alert: {exc}", mention_author=False)
            return
        await ctx.reply(text, mention_author=False)

    @commands.command(name="stop")
    async def prefix_stop(self, ctx: commands.Context, *, query: str = "") -> None:
        if not self.bot.authorized(ctx.author, ctx.author):
            await ctx.reply(self.bot.denied_text(), mention_author=False)
            return
        query = query.strip()
        if not query:
            await ctx.reply(
                "Tell me what to stop: `!stop XAUUSD M30 bullish`, `!stop M15`, "
                "`!stop bullish`, or `!stop all`.",
                mention_author=False,
            )
            return
        user_id = str(ctx.author.id)
        if query.lower() in ("all", "everything", "*"):
            try:
                text = self.bot.stop_request(
                    symbols=[], frames=[], user_id=user_id, everything=True
                )
            except SubscriptionError as exc:
                await ctx.reply(str(exc), mention_author=False)
                return
            await ctx.reply(text, mention_author=False)
            return
        try:
            symbols, frames, direction = parse_signal_request(query)
        except SubscriptionError as exc:
            await ctx.reply(f"Could not parse stop request: {exc}", mention_author=False)
            return
        if not symbols and not frames and direction is None:
            await ctx.reply(
                "Tell me what to stop: `!stop XAUUSD M30 bullish`, `!stop M15`, "
                "`!stop bullish`, or `!stop all`.",
                mention_author=False,
            )
            return
        try:
            text = self.bot.stop_request(
                symbols=symbols,
                frames=frames,
                direction=direction,
                user_id=user_id,
                everything=False,
            )
        except SubscriptionError as exc:
            await ctx.reply(f"Could not stop alerts: {exc}", mention_author=False)
            return
        await ctx.reply(text, mention_author=False)

    @commands.command(name="alerts", aliases=["watching"])
    async def prefix_alerts(self, ctx: commands.Context) -> None:
        if not self.bot.authorized(ctx.author, ctx.author):
            await ctx.reply(self.bot.denied_text(), mention_author=False)
            return
        items = self.bot.store.all(str(ctx.author.id))
        if not items:
            await ctx.reply("You have no active alert requests.", mention_author=False)
            return
        await ctx.reply(
            "Your active alerts: " + self.bot.format_subscriptions(items),
            mention_author=False,
        )

    @commands.command(name="symbols")
    async def prefix_symbols(self, ctx: commands.Context) -> None:
        if not self.bot.authorized(ctx.author, ctx.author):
            await ctx.reply(self.bot.denied_text(), mention_author=False)
            return
        await ctx.reply(
            f"Allowed symbols: `{', '.join(self.bot.cfg.allowed_symbols)}`\n"
            f"Timeframes: `{', '.join(self.bot.allowed_frames)}`\n"
            + self.bot.watch_summary(),
            mention_author=False,
        )

    @commands.command(name="help")
    async def prefix_help(self, ctx: commands.Context) -> None:
        await ctx.reply(self.bot.help_text(), mention_author=False)

    # ----- slash commands ------------------------------------------------
    @app_commands.command(
        name="signal",
        description="Request CISD + Projection alerts for symbol(s), timeframe(s) and direction",
    )
    @app_commands.describe(
        symbols="Required: one or more symbols, e.g. XAUUSD,EURUSD",
        timeframes="Required: one or more timeframes (M15, M30, H1), e.g. M30,H1",
        direction="Required: Bullish or Bearish",
    )
    @app_commands.choices(direction=DIRECTION_CHOICES)
    async def slash_alert(
        self,
        interaction: discord.Interaction,
        symbols: str,
        timeframes: str,
        direction: str,
    ) -> None:
        if not self.bot.authorized(
            interaction.user, getattr(interaction, "member", None)
        ):
            await interaction.response.send_message(
                self.bot.denied_text(), ephemeral=True
            )
            return
        try:
            syms = normalize_symbols(symbols)
            frames = normalize_timeframes(timeframes)
            wanted_direction = normalize_direction(direction)
            if not syms or not frames:
                await interaction.response.send_message(
                    self.bot.help_text(), ephemeral=True
                )
                return
            text = self.bot.add_request(
                syms, frames, str(interaction.user.id), wanted_direction
            )
        except SubscriptionError as exc:
            await interaction.response.send_message(
                f"Could not add alert: {exc}", ephemeral=True
            )
            return
        await interaction.response.send_message(text, ephemeral=False)

    @app_commands.command(name="stop", description="Stop your requested Ttrades Pro alerts")
    @app_commands.describe(
        symbols="Optional comma/space list of symbols to stop",
        timeframes="Optional comma/space list of M15, M30, H1 to stop",
        direction="Optional direction to stop (Bullish or Bearish)",
        all="Stop every alert you requested",
    )
    @app_commands.choices(direction=DIRECTION_CHOICES)
    async def slash_stop(
        self,
        interaction: discord.Interaction,
        symbols: str = "",
        timeframes: str = "",
        direction: str = "",
        all: bool = False,
    ) -> None:
        member = getattr(interaction, "member", None)
        if not self.bot.authorized(interaction.user, member):
            await interaction.response.send_message(
                self.bot.denied_text(), ephemeral=True
            )
            return
        try:
            syms = normalize_symbols(symbols) if symbols.strip() else []
            frames = normalize_timeframes(timeframes) if timeframes.strip() else []
            wanted_direction = (
                normalize_direction(direction) if direction.strip() else None
            )
            if not all and not syms and not frames and wanted_direction is None:
                await interaction.response.send_message(
                    "Provide symbols, timeframes, direction or set `all` to true.",
                    ephemeral=True,
                )
                return
            text = self.bot.stop_request(
                symbols=syms,
                frames=frames,
                direction=wanted_direction,
                user_id=str(interaction.user.id),
                everything=bool(all),
            )
        except SubscriptionError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.send_message(text, ephemeral=False)

    @app_commands.command(name="alerts", description="Show your active Pine alert requests")
    async def slash_alerts(self, interaction: discord.Interaction) -> None:
        member = getattr(interaction, "member", None)
        if not self.bot.authorized(interaction.user, member):
            await interaction.response.send_message(
                self.bot.denied_text(), ephemeral=True
            )
            return
        items = self.bot.store.all(str(interaction.user.id))
        text = (
            "Your active alerts: " + self.bot.format_subscriptions(items)
            if items
            else "You have no active alert requests."
        )
        await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(name="symbols", description="List allowed symbols and timeframes")
    async def slash_symbols(self, interaction: discord.Interaction) -> None:
        member = getattr(interaction, "member", None)
        if not self.bot.authorized(interaction.user, member):
            await interaction.response.send_message(
                self.bot.denied_text(), ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Allowed symbols: `{', '.join(self.bot.cfg.allowed_symbols)}`\n"
            f"Timeframes: `{', '.join(self.bot.allowed_frames)}`\n"
            + self.bot.watch_summary(),
            ephemeral=True,
        )


def main() -> int:
    try:
        cfg = Config.load()
    except ConfigError as exc:
        print(f"config error: {exc}")
        return 2
    if not cfg.on_demand:
        print("ON_DEMAND_ALERTS=0; enable it to use the control bot")
        return 2
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    if not cfg.discord_bot_token:
        print("config error: DISCORD_BOT_TOKEN is required")
        return 2
    bot = AlertControlBot(cfg)
    try:
        bot.run(cfg.discord_bot_token, log_handler=None)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
