"""Discord delivery for Ttrades Pro Strategy alerts (webhook or bot REST, no gateway)."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from signals import Signal

log = logging.getLogger(__name__)

COLORS = {
    "BUY": 0x2ECC71,
    "SELL": 0xE74C3C,
    "INFO": 0x95A5A6,
}


class DiscordError(RuntimeError):
    pass


class DiscordPoster:
    def __init__(
        self,
        *,
        webhook_url: str = "",
        bot_token: str = "",
        channel_id: str = "",
        dry_run: bool = False,
        timeout: float = 20.0,
        mention_role_ids: tuple[str, ...] = (),
        tz_offset_hours: float = -5.0,
    ) -> None:
        self.webhook_url = webhook_url.strip()
        self.bot_token = bot_token.strip()
        self.channel_id = channel_id.strip()
        self.dry_run = dry_run
        self.timeout = timeout
        self.mention_role_ids = tuple(str(role) for role in mention_role_ids if role)
        self.tz_offset_hours = float(tz_offset_hours)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "ttrades-pro-alerts/1.0 (https://github.com/sysmatrades/ttrades-pro-strategy-discord-alerts)",
        })
        if not self.dry_run and not self.webhook_url and not (
            self.bot_token and self.channel_id
        ):
            raise DiscordError(
                "no Discord destination: set DISCORD_WEBHOOK_URL or "
                "DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID"
            )

    # ---------- payload ----------

    def build_payload(
        self,
        signal: Signal,
        *,
        symbol: str,
        timeframe: str,
        bar_close: int,
        chart_price: float,
        indicator_title: str = "",
        message_template: str = "",
        title_prefix: str = "",
        footer_note: str = "",
        bar_close_label: str = "",
        mention_user_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        when = datetime.fromtimestamp(int(bar_close), tz=timezone.utc)
        when_local = when + timedelta(hours=self.tz_offset_hours)
        local_label = when_local.strftime("%Y-%m-%d %H:%M")
        utc_label = when.strftime("%Y-%m-%d %H:%M")
        description = signal.message.strip() or signal.title.strip() or signal.kind
        if not bar_close_label:
            # Live alerts carry no time in the Pine message; put the New York
            # close first so the channel matches a NY chart without conversion.
            description = f"{description}\n\n🕒 {local_label} NY ({utc_label} UTC)"
        title = f"{title_prefix}{signal.kind}  {symbol}  {timeframe}"
        fields = [
            {"name": "Signal", "value": signal.title or signal.kind, "inline": True},
            {"name": "Price", "value": f"{chart_price:g}", "inline": True},
            {
                "name": "Bar close",
                "value": bar_close_label or f"{local_label} NY ({utc_label} UTC)",
                "inline": True,
            },
        ]
        if indicator_title:
            fields.append({"name": "Indicator", "value": indicator_title, "inline": False})
        if message_template and message_template.strip() != description:
            fields.append({"name": "Message", "value": message_template.strip()[:1000], "inline": False})
        footer = f"OpenPineScript • {signal.source}"
        if footer_note:
            footer = f"{footer} • {footer_note}"
        payload: dict[str, Any] = {
            "username": "Pine Alerts",
            "embeds": [
                {
                    "title": title[:256],
                    "description": description[:4000],
                    "color": COLORS.get(signal.kind, COLORS["INFO"]),
                    "fields": fields,
                    "footer": {"text": footer},
                    "timestamp": when.isoformat(),
                }
            ],
            "allowed_mentions": {
                "parse": [],
                "roles": list(self.mention_role_ids),
                "users": [str(uid) for uid in mention_user_ids],
            },
        }
        pings = [f"<@&{role}>" for role in self.mention_role_ids]
        pings.extend(f"<@{uid}>" for uid in mention_user_ids)
        if pings:
            payload["content"] = " ".join(pings)
        return payload

    # ---------- delivery ----------

    def send(
        self,
        signal: Signal,
        *,
        symbol: str,
        timeframe: str,
        bar_close: int,
        chart_price: float,
        indicator_title: str = "",
        message_template: str = "",
        title_prefix: str = "",
        footer_note: str = "",
        bar_close_label: str = "",
        mention_user_ids: tuple[str, ...] = (),
    ) -> None:
        payload = self.build_payload(
            signal,
            symbol=symbol,
            timeframe=timeframe,
            bar_close=bar_close,
            chart_price=chart_price,
            indicator_title=indicator_title,
            message_template=message_template,
            title_prefix=title_prefix,
            footer_note=footer_note,
            bar_close_label=bar_close_label,
            mention_user_ids=mention_user_ids,
        )
        if self.dry_run:
            log.info("DRY RUN Discord payload: %s", json.dumps(payload, ensure_ascii=False))
            return
        self._post(payload)

    def send_content(self, content: str, *, role_ids: tuple[str, ...] = ()) -> None:
        """Post a plain message, optionally pinging specific roles."""
        allowed: dict[str, Any] = {"parse": []}
        if role_ids:
            allowed["roles"] = [str(role) for role in role_ids]
        payload = {"content": content, "allowed_mentions": allowed}
        if self.dry_run:
            log.info("DRY RUN Discord payload: %s", json.dumps(payload, ensure_ascii=False))
            return
        self._post(payload)

    def _post(self, payload: dict[str, Any]) -> None:
        if self.webhook_url:
            url = self.webhook_url
            headers = {"Content-Type": "application/json"}
        else:
            url = f"https://discord.com/api/v10/channels/{self.channel_id}/messages"
            headers = {
                "Authorization": f"Bot {self.bot_token}",
                "Content-Type": "application/json",
            }

        for attempt in range(4):
            response = self.session.post(
                url, headers=headers, json=payload, timeout=self.timeout
            )
            if response.status_code in (200, 204):
                return
            if response.status_code == 429:
                try:
                    retry_after = float(response.json().get("retry_after", 2))
                except (ValueError, TypeError):
                    retry_after = 2.0
                log.warning("Discord rate limited; retrying in %.1fs", retry_after)
                time.sleep(min(30.0, retry_after + 0.25))
                continue
            if response.status_code >= 500 and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise DiscordError(
                f"Discord returned {response.status_code}: {response.text[:500]}"
            )
        raise DiscordError("Discord delivery failed after retries")
