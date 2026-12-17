"""Notification dispatcher (Telegram / Discord / generic Webhook)."""

from __future__ import annotations

from typing import Any
import httpx
from pydantic import BaseModel

from ..system.proxy import apply_httpx_proxy_kwargs


class NotificationConfig(BaseModel):
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    discord_webhook_url: str = ""
    generic_webhook_url: str = ""
    proxy: str = ""


class Notifier:
    def __init__(self, config: NotificationConfig) -> None:
        self.config = config

    def send(self, title: str, body: str, *, extra: dict[str, Any] | None = None) -> list[str]:
        """Send notification across all configured channels; returns list of delivered channels."""
        delivered: list[str] = []
        kwargs: dict[str, Any] = {"timeout": 15.0}
        apply_httpx_proxy_kwargs(kwargs, self.config.proxy)

        with httpx.Client(**kwargs) as client:
            if self.config.telegram_bot_token and self.config.telegram_chat_id:
                url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
                resp = client.post(
                    url,
                    json={
                        "chat_id": self.config.telegram_chat_id,
                        "text": f"{title}\n\n{body}",
                        "disable_web_page_preview": False,
                    },
                )
                resp.raise_for_status()
                delivered.append("telegram")

            if self.config.discord_webhook_url:
                resp = client.post(
                    self.config.discord_webhook_url,
                    json={"content": f"**{title}**\n{body}"},
                )
                resp.raise_for_status()
                delivered.append("discord")

            if self.config.generic_webhook_url:
                payload = {"title": title, "body": body, "extra": extra or {}}
                resp = client.post(self.config.generic_webhook_url, json=payload)
                resp.raise_for_status()
                delivered.append("webhook")

        return delivered
