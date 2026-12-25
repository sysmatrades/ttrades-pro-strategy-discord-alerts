# Ttrades Pro Strategy Discord Alerts

[![Python](https://img.shields.io/badge/Python-3.10%2B-0b8f75?style=for-the-badge&logo=python&logoColor=white)](#requirements)
[![Pine Script](https://img.shields.io/badge/Pine_Script-v6-15c8a0?style=for-the-badge)](#how-it-works)
[![Discord](https://img.shields.io/badge/Discord-Slash_commands-04120e?style=for-the-badge&logo=discord&logoColor=white)](#discord-commands)
[![License](https://img.shields.io/badge/License-MIT-15c8a0?style=for-the-badge)](LICENSE)

**On-demand Discord alerts for the Ttrades Pro Strategy (Fractal Model) Pine v6 indicator.** Users request the symbols, timeframes and direction they want watched. The service evaluates the indicator against broker bars from [GuardRails](https://github.com/sysmatrades/GuardRails) and posts **CISD + Projection Formed** alerts only for pairs that have an active request.

This repository is the open-source, self-hosted alert service for the Ttrades Pro Strategy indicator. It contains no production credentials, private infrastructure details or operator identifiers.

---

## Features

- **On-demand only:** no watchers, no evaluation, no noise. Only bars that close after a request qualifies.
- **Per-user subscriptions:** symbols, timeframes (`M15`, `M30`, `H1`) and direction (`Bullish` / `Bearish`) are part of each request.
- **Requester mentions:** alert delivery mentions the member who requested the setup; optional role mentions are controlled by `DISCORD_MENTION_ROLE_IDS`.
- **Multiple delivery modes:** Discord webhook or bot token + channel ID.
- **Local Pine evaluation:** runs the supplied Pine v6 indicator through [OpenPineScript](https://www.npmjs.com/package/openpinescript) in a warm Node worker with higher-timeframe data.
- **Stateless between passes:** only the latest closed bar is evaluated; per-bar dedupe lives in `state.json`, so restarts do not replay history.
- **Tested:** Python unit tests cover subscription storage, direction filtering, command formatting and mention behavior.

> **Risk disclaimer:** This project is for education and research, not financial advice. Trading involves substantial risk. Alerts can be delayed, missed, or incorrect; never rely on them as your only risk control.

---

## Architecture

```text
GuardRails bars (cTrader / MT5)
        |
        v
OpenPineScript worker (js/pine_worker.mjs, js/run_pine.mjs)
        |
        v
alert() + alertcondition() on the newest closed bar
        |
        v
subscriptions.json  <---  bot.py  (Discord slash commands)
        |
        v
per-bar dedupe (state.json) -> Discord REST -> requester mentioned
```

### How it works

1. An authorized Discord user runs `/signal` with symbols, timeframes and direction. `subscriptions.py` stores the request atomically in `subscriptions.json`.
2. `runner.py` wakes on a timer, reads active subscriptions and fetches only the needed broker bars from GuardRails.
3. `pine_engine.py` runs the Pine indicator in Node with `request.security()` higher-timeframe data supplied for the requested charts.
4. Only **CISD + Projection Formed** events on bars that closed after the request are delivered. `discord_client.py` sends the message and mentions the requester; `state.json` prevents duplicates.

---

## Discord commands

Slash commands are registered by `bot.py` (sync instantly to one guild with `DISCORD_GUILD_ID`, otherwise globally):

| Command | Effect |
| --- | --- |
| `/signal symbols:XAUUSD,EURUSD timeframes:M30,H1 direction:Bullish` | Request alerts for those pairs and direction. `symbols`, `timeframes` and `direction` are required. |
| `/alerts` | Show your active requests, including direction. |
| `/stop symbols:XAUUSD timeframes:M15 direction:Bullish` | Stop matching requests you made. |
| `/stop all:true` | Stop everything you requested. |
| `/symbols` | List enabled symbols/timeframes and active watchers. |

Optional prefix commands (`COMMAND_PREFIX`, default `!`) are off unless `PREFIX_COMMANDS=1` (requires the Discord Message Content privileged intent): `!signal XAUUSD,EURUSD M30,H1 bullish`, `!alerts`, `!stop XAUUSD M15 bullish`, `!stop all`, `!symbols`, `!help`.

### Rules

- Timeframes are **M15, M30 and H1 only**. With the indicator's default automatic pairing: M15 pairs with H4; M30 and H1 use the 1H–1D pair bucket.
- Symbols are limited to `ALLOWED_SYMBOLS`; the default list is `XAUUSD,XAUEUR,XAGUSD,EURUSD,GBPUSD,BTCUSD,ETHUSD`.
- Only users in `OWNER_USER_IDS` or members of roles in `CONTROL_ROLE_IDS` may request or stop alerts. At least one must be configured.
- A request starts watching at acceptance time. Bars that closed before the request are baseline only; the first completed setup after the request is delivered.
- Multiple users can watch the same pair; each requester is mentioned only for bars that closed after their own request.
- A `Bullish` request receives only Bullish alerts; a `Bearish` request receives only Bearish alerts. A user may hold both directions on the same pair as separate requests.
- `/stop` removes only your matching requests; `/stop all:true` clears all of yours.
- Economic/news alerts are not part of this service.

---

## Requirements

- Python 3.10+ (3.12 recommended)
- Node.js 20+ for Pine evaluation (or install `nodejs-wheel-binaries` via `requirements.txt`)
- A running GuardRails backend with the Mobile API token, or any compatible bars feed
- A Discord application with a bot token (and the Message Content intent only if using prefix commands)

---

## Configuration

Copy `.env.example` to `.env` and fill in the values. The minimum set for a dry run is `GUARDRAILS_URL`, `GUARDRAILS_TOKEN` and a Discord delivery target. See `.env.example` for every supported variable.

| Variable | Purpose |
| --- | --- |
| `GUARDRAILS_URL` | Base URL of the GuardRails backend that serves broker bars. |
| `GUARDRAILS_TOKEN` | GuardRails Mobile API token. |
| `DATA_SOURCE` | `ctrader` or `mt5` (broker bars source). |
| `GUARDRAILS_ACCOUNT` | GuardRails account key when required, e.g. `ctrader:10000005`. |
| `ON_DEMAND_ALERTS` | `1` for request-based alerts (default), `0` for legacy fixed-grid mode. |
| `ALLOWED_SYMBOLS` | Comma-separated symbols users may request. |
| `DISCORD_WEBHOOK_URL` **or** `DISCORD_BOT_TOKEN` + `DISCORD_CHANNEL_ID` | Alert delivery target. |
| `DISCORD_GUILD_ID` | Optional guild for instant slash-command sync. |
| `OWNER_USER_IDS`, `CONTROL_ROLE_IDS` | Who may control requests. |
| `DISCORD_MENTION_ROLE_IDS` | Optional role IDs pinged on each alert. |
| `DRY_RUN` | `1` logs payloads instead of posting (set `0` for live delivery). |

`SYMBOLS`, `SYMBOL` and `TIMEFRAMES` are ignored while `ON_DEMAND_ALERTS=1`; they remain only for legacy fixed-grid mode (`ON_DEMAND_ALERTS=0`).

---

## Running locally

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows:      .venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env    # fill in your values

cd js
npm ci
cd ..

# Unit tests (no network or Discord needed)
python -m unittest test_subscriptions test_on_demand test_bot test_mentions

# Run the alert worker (dry run)
python runner.py --once --dry-run

# Run continuously
python runner.py
# In a second terminal, start the Discord control bot
python bot.py
```

### Production (systemd)

Both processes share the same working directory and `.env`:

```ini
# ttrades-pro-alerts-bot.service
ExecStart=/opt/ttrades-pro-alerts/.venv/bin/python -u bot.py
WorkingDirectory=/opt/ttrades-pro-alerts

# ttrades-pro-alerts.service
ExecStart=/opt/ttrades-pro-alerts/.venv/bin/python -u runner.py
WorkingDirectory=/opt/ttrades-pro-alerts
```

Start with `DRY_RUN=1`, verify payloads, then set `DRY_RUN=0`.

---

## Repository layout

```text
.
├── bot.py                  Discord slash/prefix control bot
├── config.py               Environment configuration and validation
├── discord_client.py       Webhook/bot REST delivery and mentions
├── feeds.py                GuardRails bar client and Bar model
├── pine_engine.py          Node worker bridge for OpenPineScript
├── indicator.pine          Ttrades Pro Strategy (Fractal Model) Pine v6 source
├── runner.py               Poll subscriptions, evaluate, deliver alerts
├── signals.py              Signal parsing and direction matching
├── state.py                Per-bar dedupe state
├── subscriptions.py        Atomic subscriptions.json store and validation
├── js/                     OpenPineScript runner + warm worker
├── test_*.py               Unit tests
├── .env.example
├── LICENSE
├── SECURITY.md
└── CONTRIBUTING.md
```

---

## Contributing

Issues and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR and [SECURITY.md](SECURITY.md) before reporting a vulnerability. Never include tokens, webhook URLs, account credentials or personal data in issues, logs or commits.

## License

Released under the [MIT License](LICENSE). The Pine source in `indicator.pine` is included for use with this project; respect TradingView's terms and any rights of the original indicator author where applicable. This project is not affiliated with TradingView, cTrader, MetaQuotes or Discord.
