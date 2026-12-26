"""Bilibili TV QR code login compatible with biliup-rs `cookies.json` format.

Uses the exact BiliTV appkey/appsec signing flow and `LoginInfo` JSON layout
expected by `biliup-rs` (`crates/biliup/src/uploader/credential.rs`), so scanned
credentials work out of the box with `biliup upload` and automatic token renewal.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone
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


def _parse_json_dict(resp: httpx.Response, label: str) -> dict[str, Any]:
    try:
        payload = resp.json()
    except ValueError as exc:
        snippet = (resp.text or "").strip()[:160]
        raise RuntimeError(f"{label}返回了非 JSON 响应：{snippet or exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label}返回了无效的 JSON 结构")
    return payload


def _safe_int(value: Any, default: int = -1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _atomic_write_secret_json(dest: Path, payload: dict[str, Any]) -> None:
    """Atomically write secret JSON with restricted permissions on POSIX and Windows lock retries."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        last_exc: OSError | None = None
        for attempt in range(5):
            try:
                tmp.replace(dest)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def inspect_biliup_cookies(path: Path) -> dict[str, Any]:
    """Inspect `biliup_cookies.json` for presence, UID (`mid`), and SESSDATA/token expiry."""
    result: dict[str, Any] = {
        "configured": False,
        "line_count": 0,
        "mid": 0,
        "expires_at": "",
        "expired": False,
        "expiring_soon": False,
        "warning": "",
    }
    if not path.is_file():
        return result
    try:
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
        parsed = json.loads(text)
    except (OSError, ValueError):
        return result

    count = len(parsed) if isinstance(parsed, (dict, list)) else 1
    result["line_count"] = count
    result["configured"] = count > 0

    cookie_entries: list[dict[str, Any]] = []
    flat_map: dict[str, str] = {}
    token_info: dict[str, Any] = {}
    if isinstance(parsed, dict):
        if isinstance(parsed.get("token_info"), dict):
            token_info = parsed["token_info"]
        elif isinstance(parsed.get("data"), dict) and isinstance(parsed["data"].get("token_info"), dict):
            token_info = parsed["data"]["token_info"]

        ci = parsed.get("cookie_info")
        if not isinstance(ci, dict) and isinstance(parsed.get("data"), dict):
            ci = parsed["data"].get("cookie_info")
        if isinstance(ci, dict):
            raw_c = ci.get("cookies")
            if isinstance(raw_c, list):
                cookie_entries.extend(c for c in raw_c if isinstance(c, dict))
            elif isinstance(raw_c, dict):
                for k, v in raw_c.items():
                    if k and v is not None:
                        flat_map[str(k)] = str(v)
        elif isinstance(parsed.get("cookies"), list):
            cookie_entries.extend(c for c in parsed["cookies"] if isinstance(c, dict))
        elif isinstance(parsed.get("cookies"), dict):
            for k, v in parsed["cookies"].items():
                if k and v is not None:
                    flat_map[str(k)] = str(v)

        for key in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5"):
            if key not in flat_map and parsed.get(key):
                flat_map[key] = str(parsed[key])
    elif isinstance(parsed, list):
        cookie_entries.extend(c for c in parsed if isinstance(c, dict))

    auth_expiries: list[int] = []
    all_expiries: list[int] = []
    has_sessdata = bool(flat_map.get("SESSDATA"))
    dede_uid = flat_map.get("DedeUserID", "")
    for item in cookie_entries:
        name = str(item.get("name") or "").strip()
        val = str(item.get("value") or "").strip()
        if name == "SESSDATA" and val:
            has_sessdata = True
        if name == "DedeUserID" and val and not dede_uid:
            dede_uid = val
        exp_ts = _safe_int(item.get("expires"), 0)
        if exp_ts > 0:
            all_expiries.append(exp_ts)
            if name in {"SESSDATA", "bili_jct", "DedeUserID"}:
                auth_expiries.append(exp_ts)

    mid = _safe_int(token_info.get("mid"), 0)
    if mid <= 0 and dede_uid:
        mid = _safe_int(dede_uid, 0)
    result["mid"] = max(0, mid)

    now_ts = time.time()
    chosen = auth_expiries or all_expiries
    if not chosen and token_info:
        expires_in = _safe_int(token_info.get("expires_in"), 0)
        if expires_in > 0:
            try:
                est_exp = int(path.stat().st_mtime) + expires_in
                chosen = [est_exp]
            except OSError:
                pass

    if chosen:
        earliest = min(chosen)
        result["expires_at"] = datetime.fromtimestamp(earliest, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        if earliest <= now_ts:
            result["expired"] = True
            result["warning"] = "B 站登录凭据（SESSDATA）已过期，请前往「B 站投稿」重新扫码登录"
        elif earliest - now_ts <= 7 * 86400:
            result["expiring_soon"] = True
            days_left = max(1, int((earliest - now_ts) // 86400))
            result["warning"] = f"B 站登录凭据将在约 {days_left} 天内过期，建议提前重新扫码刷新"
    elif count > 0 and not has_sessdata and not token_info:
        result["warning"] = "B 站 cookies.json 缺少 SESSDATA 或 token_info，可能无法正常投稿或读取合集"

    return result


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
        payload = _parse_json_dict(resp, "申请 B 站登录二维码")

    if _safe_int(payload.get("code"), -1) != 0:
        raise RuntimeError(f"申请 B 站登录二维码失败：{payload.get('message') or payload}")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("B 站接口未返回有效的二维码数据")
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
        payload = _parse_json_dict(resp, "轮询 B 站扫码登录")

    code = _safe_int(payload.get("code"), -1)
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

    data = payload.get("data")
    if not isinstance(data, dict):
        return {
            "status": "error",
            "code": code,
            "mid": 0,
            "message": "登录响应数据结构异常，请重试",
        }
    cookie_info = data.get("cookie_info")
    token_info = data.get("token_info")
    if not isinstance(cookie_info, dict) or not isinstance(token_info, dict):
        return {
            "status": "error",
            "code": code,
            "mid": 0,
            "message": "登录响应缺少 cookie_info 或 token_info，请重试",
        }

    raw_cookies = cookie_info.get("cookies")
    has_sessdata = False
    has_bili_jct = False
    dede_uid = ""
    if isinstance(raw_cookies, list):
        for item in raw_cookies:
            if not isinstance(item, dict):
                continue
            cname = str(item.get("name") or "").strip()
            cval = str(item.get("value") or "").strip()
            if cname == "SESSDATA" and cval:
                has_sessdata = True
            elif cname == "bili_jct" and cval:
                has_bili_jct = True
            elif cname == "DedeUserID" and cval:
                dede_uid = cval
    elif isinstance(raw_cookies, dict):
        has_sessdata = bool(str(raw_cookies.get("SESSDATA") or "").strip())
        has_bili_jct = bool(str(raw_cookies.get("bili_jct") or "").strip())
        dede_uid = str(raw_cookies.get("DedeUserID") or "").strip()

    if not has_sessdata:
        return {
            "status": "error",
            "code": code,
            "mid": 0,
            "message": "登录响应缺少关键 Cookie（SESSDATA），未覆盖本地凭据，请重试",
        }

    mid = _safe_int(token_info.get("mid"), 0)
    if mid <= 0 and dede_uid:
        mid = _safe_int(dede_uid, 0)
    if mid <= 0:
        return {
            "status": "error",
            "code": code,
            "mid": 0,
            "message": "登录响应未返回有效 UID（mid），未覆盖本地凭据，请重试",
        }

    login_info = {
        "cookie_info": cookie_info,
        "sso": data.get("sso") or [],
        "token_info": token_info,
        "platform": "BiliTV",
    }
    _atomic_write_secret_json(cookies_dest, login_info)

    return {
        "status": "confirmed",
        "code": 0,
        "mid": mid,
        "message": f"B 站扫码登录成功{f'（UID: {mid}）' if mid else ''}，凭据已保存！",
    }
