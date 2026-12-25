"""Configuration for the Pine alert runner.

Secrets and machine-specific values live in ``.env`` (or the process
environment).  Everything has a sensible default so a local dry run only
needs ``GUARDRAILS_TOKEN`` and a Pine file.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from subscriptions import DEFAULT_ALLOWED_SYMBOLS, SubscriptionError, normalize_symbols

# Only M15/M30/H1 are supported across the on-demand bot and legacy grid.
VALID_TIMEFRAMES = ("M15", "M30", "H1")


class ConfigError(RuntimeError):
    pass


def load_dotenv(path: Path) -> None:
    """Minimal .env loader; does not overwrite real environment variables."""
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8-sig")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name, str(default))
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "1" if default else "0").lower()
    return raw in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = _env(name, str(default))
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _split_csv(raw: str) -> list[str]:
    return [item.strip().upper() for item in raw.split(",") if item.strip()]


@dataclass
class Config:
    symbols: list[str]
    chart_symbols: dict[str, str]
    timeframes: list[str]
    pine_file: Path
    data_source: str
    guardrails_url: str
    guardrails_token: str
    guardrails_account: str
    discord_webhook_url: str
    discord_bot_token: str
    discord_channel_id: str
    discord_guild_id: str = ""
    discord_mention_role_ids: tuple[str, ...] = ()
    csv_tz_offset_hours: float = -5.0
    poll_seconds: int = 30
    bars: int = 500
    htf_bars: int = 500
    state_file: Path = Path("state.json")
    inputs: dict = field(default_factory=dict)
    alert_mode: str = "cross"
    dry_run: bool = False
    prime_on_start: bool = True
    log_level: str = "INFO"
    clock_offset_seconds: int = 0
    mt5_time_shift_seconds: int = 0
    # Shift bar timestamps only inside the Pine engine so its UTC-aligned
    # timeframe buckets match the broker's session.  Display/state times stay
    # in the feed's own timezone.  cTrader's forex H4 candles open at 22:00
    # UTC, so 7200 moves them onto 00:00/04:00/... for the engine.
    pine_time_shift_seconds: int = 0
    # Per-symbol overrides; TradingView aligns H4 to each market's session
    # start, which differs from cTrader's server-day alignment.
    pine_time_shifts: dict[str, int] = field(default_factory=dict)
    min_bars: int = 60
    max_signal_age_seconds: int = 0  # 0 = 2 bars
    on_demand: bool = True
    subscriptions_file: Path = Path("subscriptions.json")
    allowed_symbols: list[str] = field(default_factory=list)
    owner_user_ids: tuple[str, ...] = ()
    control_role_ids: tuple[str, ...] = ()
    command_prefix: str = "!"
    prefix_commands: bool = True

    @property
    def symbol(self) -> str:
        """First configured symbol, kept for single-symbol callers."""
        return self.symbols[0]

    def chart_symbol_for(self, symbol: str) -> str:
        """TradingView-style chart symbol for one feed symbol."""
        return self.chart_symbols.get(symbol.upper(), symbol.upper())

    def pine_shift_for(self, symbol: str) -> int:
        """Pine timestamp shift for one symbol, falling back to the global."""
        return int(
            self.pine_time_shifts.get(symbol.upper(), self.pine_time_shift_seconds)
        )

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "Config":
        base = (base_dir or Path(__file__).resolve().parent).resolve()
        load_dotenv(base / ".env")

        symbols_raw = _env("SYMBOLS", "") or _env("SYMBOL", "XAUUSD")
        symbols: list[str] = []
        for item in _split_csv(symbols_raw):
            if item not in symbols:
                symbols.append(item)
        if not symbols:
            raise ConfigError("SYMBOLS is empty")
        timeframes = _split_csv(_env("TIMEFRAMES", "M15,M30,H1"))
        bad = [tf for tf in timeframes if tf not in VALID_TIMEFRAMES]
        if bad:
            raise ConfigError(
                f"unsupported TIMEFRAMES {bad}; use any of {', '.join(VALID_TIMEFRAMES)}"
            )
        if not timeframes:
            raise ConfigError("TIMEFRAMES is empty")

        pine_file = Path(_env("PINE_FILE", "indicator.pine"))
        if not pine_file.is_absolute():
            pine_file = base / pine_file

        source = _env("DATA_SOURCE", "ctrader").lower()
        if source not in ("ctrader", "mt5"):
            raise ConfigError("DATA_SOURCE must be ctrader or mt5")

        account = _env("GUARDRAILS_ACCOUNT", "")
        if source == "ctrader" and not account:
            # The GuardRails UI uses the bare login for cTrader accounts.
            account = _env("CTRADER_ACCOUNT", "")

        inputs: dict = {}
        inputs_raw = _env("PINE_INPUTS_JSON", "")
        if inputs_raw:
            try:
                inputs = json.loads(inputs_raw)
            except json.JSONDecodeError as exc:
                raise ConfigError(f"PINE_INPUTS_JSON is not valid JSON: {exc}") from exc
            if not isinstance(inputs, dict):
                raise ConfigError("PINE_INPUTS_JSON must be a JSON object")

        # Optional per-symbol TradingView-style chart symbols for syminfo /
        # SMT auto-pairing.  The feed still uses the broker's symbol names.
        chart_symbols: dict[str, str] = {}
        chart_map_raw = _env("CHART_SYMBOLS_JSON", "")
        if chart_map_raw:
            try:
                chart_map = json.loads(chart_map_raw)
            except json.JSONDecodeError as exc:
                raise ConfigError(f"CHART_SYMBOLS_JSON is not valid JSON: {exc}") from exc
            if not isinstance(chart_map, dict):
                raise ConfigError("CHART_SYMBOLS_JSON must be a JSON object")
            chart_symbols = {
                str(key).upper(): str(value).upper()
                for key, value in chart_map.items()
            }
        single_chart = _env("CHART_SYMBOL", "").upper()
        if single_chart:
            if len(symbols) > 1:
                raise ConfigError(
                    "CHART_SYMBOL only applies to a single symbol; "
                    "use CHART_SYMBOLS_JSON with multiple symbols"
                )
            chart_symbols[symbols[0]] = single_chart

        state_file = Path(_env("STATE_FILE", "state.json"))
        if not state_file.is_absolute():
            state_file = base / state_file

        # Optional per-symbol Pine timestamp shifts.  TradingView buckets H4
        # from each market's session start; cTrader buckets from its server
        # day (22:00 UTC).  Values are seconds to add to bar timestamps only
        # inside the Pine engine.
        pine_time_shifts: dict[str, int] = {}
        shifts_raw = _env("PINE_TIME_SHIFT_SECONDS_JSON", "")
        if shifts_raw:
            try:
                shift_map = json.loads(shifts_raw)
            except json.JSONDecodeError as exc:
                raise ConfigError(
                    f"PINE_TIME_SHIFT_SECONDS_JSON is not valid JSON: {exc}"
                ) from exc
            if not isinstance(shift_map, dict):
                raise ConfigError("PINE_TIME_SHIFT_SECONDS_JSON must be a JSON object")
            for key, value in shift_map.items():
                try:
                    pine_time_shifts[str(key).upper()] = int(value)
                except (TypeError, ValueError) as exc:
                    raise ConfigError(
                        f"PINE_TIME_SHIFT_SECONDS_JSON[{key!r}] must be an integer"
                    ) from exc

        mention_roles = tuple(
            item.strip()
            for item in _env("DISCORD_MENTION_ROLE_IDS", "").split(",")
            if item.strip()
        )

        subscriptions_file = Path(_env("SUBSCRIPTIONS_FILE", "subscriptions.json"))
        if not subscriptions_file.is_absolute():
            subscriptions_file = base / subscriptions_file

        allowed_raw = _env("ALLOWED_SYMBOLS", "") or ",".join(DEFAULT_ALLOWED_SYMBOLS)
        try:
            allowed_symbols = normalize_symbols(_split_csv(allowed_raw))
        except SubscriptionError as exc:
            raise ConfigError(f"ALLOWED_SYMBOLS is invalid: {exc}") from exc
        if not allowed_symbols:
            raise ConfigError("ALLOWED_SYMBOLS is empty")

        owner_ids = tuple(
            item.strip()
            for item in _env("OWNER_USER_IDS", "").split(",")
            if item.strip()
        )
        control_roles = tuple(
            item.strip()
            for item in _env("CONTROL_ROLE_IDS", "").split(",")
            if item.strip()
        )
        prefix = _env("COMMAND_PREFIX", "!") or "!"
        on_demand = _env_bool("ON_DEMAND_ALERTS", True)

        cfg = cls(
            symbols=symbols,
            chart_symbols=chart_symbols,
            timeframes=timeframes,
            pine_file=pine_file,
            data_source=source,
            guardrails_url=_env("GUARDRAILS_URL", "http://127.0.0.1:8000"),
            guardrails_token=_env("GUARDRAILS_TOKEN", ""),
            guardrails_account=account,
            discord_webhook_url=_env("DISCORD_WEBHOOK_URL", ""),
            discord_bot_token=_env("DISCORD_BOT_TOKEN", ""),
            discord_channel_id=_env("DISCORD_CHANNEL_ID", ""),
            discord_guild_id=_env("DISCORD_GUILD_ID", ""),
            discord_mention_role_ids=mention_roles,
            csv_tz_offset_hours=_env_float("CSV_TZ_OFFSET_HOURS", -5.0),
            poll_seconds=max(5, _env_int("POLL_SECONDS", 30)),
            bars=max(20, min(500, _env_int("BARS", 500))),
            htf_bars=max(20, min(500, _env_int("HTF_BARS", 500))),
            state_file=state_file,
            inputs=inputs,
            alert_mode=_env("ALERT_MODE", "cross").lower(),
            dry_run=_env_bool("DRY_RUN", False),
            prime_on_start=_env_bool("PRIME_ON_START", True),
            on_demand=on_demand,
            subscriptions_file=subscriptions_file,
            allowed_symbols=allowed_symbols,
            owner_user_ids=owner_ids,
            control_role_ids=control_roles,
            command_prefix=prefix,
            prefix_commands=_env_bool("PREFIX_COMMANDS", False),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            clock_offset_seconds=_env_int("CLOCK_OFFSET_SECONDS", 0),
            mt5_time_shift_seconds=_env_int("MT5_TIME_SHIFT_SECONDS", 0),
            pine_time_shift_seconds=_env_int("PINE_TIME_SHIFT_SECONDS", 0),
            pine_time_shifts=pine_time_shifts,
            min_bars=max(2, _env_int("MIN_BARS", 60)),
            max_signal_age_seconds=max(0, _env_int("MAX_SIGNAL_AGE_SECONDS", 0)),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not self.pine_file.is_file():
            raise ConfigError(
                f"Pine file not found: {self.pine_file}. "
                "Set PINE_FILE to the exported indicator source."
            )
        if not self.guardrails_token:
            raise ConfigError("GUARDRAILS_TOKEN is empty; copy the MOBILE_API_TOKEN value")
        if self.data_source in ("ctrader", "mt5") and not self.guardrails_account:
            raise ConfigError(
                f"GUARDRAILS_ACCOUNT is empty for DATA_SOURCE={self.data_source}"
            )
        if self.alert_mode not in ("cross", "every"):
            raise ConfigError("ALERT_MODE must be cross or every")
        if not self.dry_run and not self.discord_webhook_url:
            if not (self.discord_bot_token and self.discord_channel_id):
                raise ConfigError(
                    "Set DISCORD_WEBHOOK_URL, or DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID"
                )
