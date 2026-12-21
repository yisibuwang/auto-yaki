"""Notification dispatcher (Telegram / Discord / Feishu / DingTalk / WeCom / generic Webhook)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from ..system.proxy import apply_httpx_proxy_kwargs


class NotificationConfig(BaseModel):
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    discord_webhook_url: str = ""
    generic_webhook_url: str = ""
    proxy: str = ""


def build_webhook_request(url: str, title: str, body: str, extra: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """Auto-detect Feishu/Lark, DingTalk, WeCom, or generic Webhook and build the proper JSON payload."""
    host = (urlparse(url).hostname or "").lower()
    full_text = f"{title}\n\n{body}".strip() if body else title

    # 飞书 / Lark 群自定义机器人
    if "feishu.cn" in host or "larksuite.com" in host or "larkoffice.com" in host:
        return "feishu", {
            "msg_type": "text",
            "content": {"text": full_text},
        }

    # 钉钉群自定义机器人
    if "dingtalk.com" in host:
        return "dingtalk", {
            "msgtype": "text",
            "text": {"content": full_text},
        }

    # 企业微信群机器人
    if "qyapi.weixin.qq.com" in host:
        return "wecom", {
            "msgtype": "text",
            "text": {"content": full_text},
        }

    return "webhook", {
        "title": title,
        "body": body,
        "text": full_text,
        "extra": extra or {},
    }


def _check_webhook_business_error(kind: str, resp: httpx.Response) -> None:
    """Feishu / DingTalk / WeCom return HTTP 200 even on business errors; validate JSON status codes."""
    try:
        data = resp.json()
    except ValueError:
        return
    if not isinstance(data, dict):
        return

    if kind == "feishu":
        code = data.get("code", data.get("StatusCode", 0))
        if code not in (0, None, "0"):
            msg = data.get("msg") or data.get("StatusMessage") or str(data)
            raise RuntimeError(f"飞书机器人返回错误（code={code}）：{msg}")
    elif kind in {"dingtalk", "wecom"}:
        errcode = data.get("errcode", 0)
        if errcode not in (0, None, "0"):
            errmsg = data.get("errmsg") or str(data)
            label = "钉钉" if kind == "dingtalk" else "企业微信"
            raise RuntimeError(f"{label}机器人返回错误（errcode={errcode}）：{errmsg}")


class Notifier:
    def __init__(self, config: NotificationConfig) -> None:
        self.config = config

    def send(self, title: str, body: str, *, extra: dict[str, Any] | None = None) -> list[str]:
        """Send notification across all configured channels; returns list of delivered channels."""
        delivered: list[str] = []
        errors: list[str] = []
        kwargs: dict[str, Any] = {"timeout": 15.0}
        apply_httpx_proxy_kwargs(kwargs, self.config.proxy)

        with httpx.Client(**kwargs) as client:
            tg_token = self.config.telegram_bot_token.strip()
            tg_chat = self.config.telegram_chat_id.strip()
            if tg_token and tg_chat:
                try:
                    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                    resp = client.post(
                        url,
                        json={
                            "chat_id": tg_chat,
                            "text": f"{title}\n\n{body}"[:4000],
                            "disable_web_page_preview": False,
                        },
                    )
                    resp.raise_for_status()
                    try:
                        tg_data = resp.json()
                        if isinstance(tg_data, dict) and tg_data.get("ok") is False:
                            raise RuntimeError(f"Telegram 推送失败：{tg_data.get('description') or tg_data}")
                    except ValueError:
                        pass
                    delivered.append("telegram")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"telegram: {exc}")

            discord_url = self.config.discord_webhook_url.strip()
            if discord_url:
                try:
                    resp = client.post(
                        discord_url,
                        json={"content": f"**{title}**\n{body}"[:1950]},
                    )
                    resp.raise_for_status()
                    delivered.append("discord")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"discord: {exc}")

            webhook_url = self.config.generic_webhook_url.strip()
            if webhook_url:
                try:
                    kind, payload = build_webhook_request(webhook_url, title, body, extra)
                    resp = client.post(webhook_url, json=payload)
                    resp.raise_for_status()
                    _check_webhook_business_error(kind, resp)
                    delivered.append(kind)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"webhook: {exc}")

        if not delivered and errors:
            raise RuntimeError("；".join(errors))
        return delivered
