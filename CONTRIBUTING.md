# Contributing to Ttrades Pro Strategy Discord Alerts

Issues and pull requests are welcome.

## Before you start

- Open an issue describing the change, whether it affects the control bot
  (`bot.py`), the alert runner (`runner.py`), the Pine engine bridge
  (`pine_engine.py`, `js/`), or Discord delivery.
- Keep pull requests focused; avoid unrelated reformatting.
- Changes to `indicator.pine` should preserve the alert contract
  (`CISD` / `Projection Formed` and direction). The indicator is included for
  local evaluation; respect TradingView's terms and the original author's
  rights.

## Development

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cd js && npm ci && cd ..

# No network or Discord needed:
python -m unittest test_subscriptions test_on_demand test_bot test_mentions

# Dry run against a local GuardRails backend:
python runner.py --once --dry-run
```

Node.js 20+ is required for `pine_engine.py` (or install the bundled wheel via
`requirements.txt`). Include the commands you ran and their results in the PR.

## House rules

- **Never commit credentials, tokens, webhook URLs, account logins, guild or
  channel IDs from production, server addresses or personal data.** Use
  synthetic values like `10000005` and `replace-me`.
- Do not commit `.env`, `state*.json`, `subscriptions*.json`, `.venv/`,
  `js/node_modules/`, `__pycache__/` or logs.
- Document new or changed environment variables in `.env.example` and the
  README.
- Keep tests deterministic and offline where possible; mock HTTP and Discord.
- By contributing you agree that your contribution is licensed under the MIT
  License in this repository.
