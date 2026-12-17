"""Bilibili TV QR code login compatible with biliup-rs `cookies.json` format.

Uses the exact BiliTV appkey/appsec signing flow and `LoginInfo` JSON layout
expected by `biliup-rs` (`crates/biliup/src/uploader/credential.rs`), so scanned
credentials work out of the box with `biliup upload` and automatic token renewal.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import segno

from ..system.proxy import apply_httpx_proxy_kwargs

_BILITV_APPKEY = "4409e2ce8ffd12b8"
_BILITV_APPSEC = "59b43e04ad6965f34319062b478f83dd"

_QR_START_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/auth_code"
_QR_POLL_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/poll"

_DEFAULT_HEADERS = {
    "Referer": "https://www.bilibili.com/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


def sign_bili_params(params: dict[str, Any], appsec: str = _BILITV_APPSEC) -> str:
    """Compute MD5 signature over alphabetically sorted URL-encoded parameters + appsec."""
    sorted_items = sorted((str(k), str(v)) for k, v in params.items())
    query = urlencode(sorted_items)
    return hashlib.md5((query + appsec).encode("utf-8")).hexdigest()


def render_qr_svg_data_uri(url: str) -> str:
    """Render a crisp vector QR code as a `data:image/svg+xml;base64,...` URI."""
    qr = segno.make(url, error="m")
    return str(qr.svg_data_uri(scale=6, border=2, dark="#111111", light="#ffffff"))


def _build_client(proxy: str = "", timeout: float = 15.0) -> httpx.Client:
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": _DEFAULT_HEADERS,
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)
    return httpx.Client(**kwargs)


def request_tv_qrcode(*, proxy: str = "", timeout: float = 15.0) -> dict[str, str]:
    """Request a fresh Bilibili TV login QR code and return `{auth_code, qr_url, qr_image_data_url}`."""
    form: dict[str, Any] = {
        "appkey": _BILITV_APPKEY,
        "local_id": "0",
        "ts": str(int(time.time())),
    }
    form["sign"] = sign_bili_params(form)

    with _build_client(proxy=proxy, timeout=timeout) as client:
        resp = client.post(_QR_START_URL, data=form)
        resp.raise_for_status()
        payload = resp.json()

    if int(payload.get("code", -1)) != 0:
        raise RuntimeError(f"申请 B 站登录二维码失败：{payload.get('message') or payload}")

    data = payload.get("data") or {}
    auth_code = str(data.get("auth_code") or "").strip()
    qr_url = str(data.get("url") or "").strip()
    if not auth_code or not qr_url:
        raise RuntimeError("B 站接口未返回有效的二维码数据")

    return {
        "auth_code": auth_code,
        "qr_url": qr_url,
        "qr_image_data_url": render_qr_svg_data_uri(qr_url),
    }


def poll_tv_qrcode(
    auth_code: str,
    cookies_dest: Path,
    *,
    proxy: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Poll Bilibili TV QR login status; persists `biliup_cookies.json` on confirmation."""
    code_str = auth_code.strip()
    if not code_str:
        raise ValueError("auth_code 不能为空")

    form: dict[str, Any] = {
        "appkey": _BILITV_APPKEY,
        "auth_code": code_str,
        "local_id": "0",
        "ts": str(int(time.time())),
    }
    form["sign"] = sign_bili_params(form)

    with _build_client(proxy=proxy, timeout=timeout) as client:
        resp = client.post(_QR_POLL_URL, data=form)
        resp.raise_for_status()
        payload = resp.json()

    code = int(payload.get("code", -1))
    if code == 86039:
        return {"status": "waiting", "code": code, "mid": 0, "message": "请使用手机哔哩哔哩 App 扫描二维码"}
    if code == 86090:
        return {"status": "scanned", "code": code, "mid": 0, "message": "已扫码，请在手机端点击「确认登录」"}
    if code == 86038:
        return {"status": "expired", "code": code, "mid": 0, "message": "二维码已过期，请点击刷新重新生成"}
    if code != 0:
        return {
            "status": "error",
            "code": code,
            "mid": 0,
            "message": f"扫码登录返回异常（{code}）：{payload.get('message') or '请重试'}",
        }

    data = payload.get("data") or {}
    cookie_info = data.get("cookie_info")
    token_info = data.get("token_info")
    if not cookie_info or not token_info:
        return {
            "status": "error",
            "code": code,
            "mid": 0,
            "message": "登录响应缺少 cookie_info 或 token_info，请重试",
        }

    login_info = {
        "cookie_info": cookie_info,
        "sso": data.get("sso") or [],
        "token_info": token_info,
        "platform": "BiliTV",
    }
    cookies_dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = cookies_dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(login_info, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(cookies_dest)

    mid = int((token_info or {}).get("mid") or 0)
    return {
        "status": "confirmed",
        "code": 0,
        "mid": mid,
        "message": f"B 站扫码登录成功{f'（UID: {mid}）' if mid else ''}，凭据已保存！",
    }
