# Security Policy

## Reporting a vulnerability

Please **do not** open a public issue for security problems, leaked secrets, or
personal data. Report them privately through GitHub Security Advisories on this
repository (**Security → Report a vulnerability**) or contact
[@sysmatrades](https://github.com/sysmatrades).

Include the affected component, reproduction steps, and potential impact.
Please allow time for a fix before public disclosure.

## Deployment notes

This service can read broker bars from a GuardRails backend and post to
Discord. Keep these points in mind when deploying:

- Protect `.env`, `DISCORD_BOT_TOKEN`, `DISCORD_WEBHOOK_URL` and
  `GUARDRAILS_TOKEN`. They are git-ignored and must never be committed or
  pasted into issues.
- Restrict `OWNER_USER_IDS` and/or `CONTROL_ROLE_IDS` to people you trust.
  Leave `PREFIX_COMMANDS=0` unless you need prefix commands; enabling them
  requires the Message Content privileged intent.
- Run the service behind a trusted network or on the same host as GuardRails.
  Do not expose an unauthenticated control endpoint.
- Start with `DRY_RUN=1` and review payloads before enabling live delivery.
- Rotate any token or webhook URL that may have been exposed.

Use synthetic values such as `10000005` and `example.com` in examples and
tests. Never include production channel, guild or user IDs in the repository.
