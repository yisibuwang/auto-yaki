"""Bilibili post-publish timeline dispatcher: pinned jump-comment & experimental progress-bar chapters.

Follows Auto-Yaki's strict isolation guarantees:
- Reuses existing `biliup_cookies.json` (`SESSDATA` + `bili_jct`) via `bilibili_season.load_biliup_web_credentials`.
- Never blocks or rolls back an already-succeeded Bilibili upload (`UPLOADED + bvid`).
- Gracefully waits when an archive is `private`, `scheduled`, or still under review (`not_ready`).
- Idempotent via persisted `rpid` / `reply_rpid`: a retry after partial pin failure never posts a duplicate comment.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import httpx

from ..db.models import VideoRecord
from ..db.repository import Repository
from ..system.diagnostics import redact_text
from ..system.proxy import apply_httpx_proxy_kwargs
from .bilibili_season import BiliWebCredentials, load_biliup_web_credentials
from .chapters import (
    TimelineChapter,
    TimelineConfig,
    load_timeline_summary,
    normalize_chapters,
    render_comment_parts,
    resolve_effective_timeline_config,
)

_PUBLIC_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
_REPLY_ADD_URL = "https://api.bilibili.com/x/v2/reply/add"
_REPLY_TOP_URL = "https://api.bilibili.com/x/v2/reply/top"
_REPLY_MAIN_URL = "https://api.bilibili.com/x/v2/reply/main"
_CARD_SUBMIT_URL = "https://member.bilibili.com/x/web/card/submit"

_NOT_PUBLIC_VIEW_CODES = {-404, 62002, 62004, 62012}
_COMMENT_NOT_READY_CODES = {12002, 12009, 12052}
_PIN_RETRYABLE_CODES = {-404, 12006, -509, -799}
_PIN_RETRY_DELAYS_SEC = (2.5, 3.5, 5.0)
_VISIBILITY_CHECK_DELAYS_SEC = (1.5, 2.5)
_REPLY_LIST_DATA_KEYS = {"cursor", "replies", "top", "top_replies", "upper", "page"}

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _safe_int(val: Any, default: int = -1) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_iso_utc(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _build_bili_client(
    creds: BiliWebCredentials,
    *,
    referer: str,
    origin: str = "https://www.bilibili.com",
    proxy: str = "",
    timeout: float = 15.0,
) -> httpx.Client:
    headers = {
        "Cookie": creds.cookie_header,
        "Referer": referer,
        "Origin": origin,
        "User-Agent": _DEFAULT_UA,
    }
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": headers,
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)
    return httpx.Client(**kwargs)


def _build_public_bili_client(
    *,
    referer: str,
    proxy: str = "",
    timeout: float = 12.0,
) -> httpx.Client:
    """Build an unauthenticated Bilibili client so shadow-hidden/audited comments cannot masquerade as public."""
    headers = {
        "Referer": referer,
        "Origin": "https://www.bilibili.com",
        "User-Agent": _DEFAULT_UA,
    }
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": headers,
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)
    return httpx.Client(**kwargs)


def _extract_rpid(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    val = obj.get("rpid_str") or obj.get("rpid") or ""
    return str(val).strip()


def _scan_reply_list_for_rpid(data: dict[str, Any], target_rpid: str) -> tuple[bool, bool]:
    """Inspect a `/x/v2/reply/main` `data` object and return `(visible, pinned)` for `target_rpid`."""
    pinned = False
    visible = False

    top_obj = data.get("top")
    if isinstance(top_obj, dict):
        for key in ("upper", "admin"):
            if _extract_rpid(top_obj.get(key)) == target_rpid:
                pinned = True
                visible = True

    upper_obj = data.get("upper")
    if isinstance(upper_obj, dict) and _extract_rpid(upper_obj.get("top")) == target_rpid:
        pinned = True
        visible = True

    top_replies = data.get("top_replies")
    if isinstance(top_replies, list):
        for item in top_replies:
            if _extract_rpid(item) == target_rpid:
                pinned = True
                visible = True
                break

    if not visible:
        for list_key in ("replies", "hots"):
            items = data.get(list_key)
            if isinstance(items, list):
                for item in items:
                    if _extract_rpid(item) == target_rpid:
                        visible = True
                        break
            if visible:
                break

    return visible, pinned


def verify_timeline_comment_visibility(
    *,
    aid: int,
    rpid: str,
    bvid: str = "",
    proxy: str = "",
    timeout: float = 12.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Check from a cookie-free public perspective whether `rpid` is genuinely visible and pinned on Bilibili."""
    target_rpid = str(rpid or "").strip()
    if aid <= 0 or not target_rpid:
        return {"checked": False, "visible": False, "pinned": False, "code": -1, "message": "缺少稿件 aid 或评论 rpid"}

    def _query_mode(c: httpx.Client, mode: str) -> tuple[bool, bool, bool, int]:
        resp = c.get(
            _REPLY_MAIN_URL,
            params={"type": "1", "oid": str(aid), "mode": mode, "next": "0"},
        )
        if resp.status_code >= 400:
            return False, False, False, resp.status_code
        payload = resp.json()
        if not isinstance(payload, dict):
            return False, False, False, -1
        code = _safe_int(payload.get("code"), -1)
        data = payload.get("data")
        if code != 0 or not isinstance(data, dict):
            return False, False, False, code
        if not (_REPLY_LIST_DATA_KEYS & set(data.keys())):
            return False, False, False, -1
        vis, pin = _scan_reply_list_for_rpid(data, target_rpid)
        return True, vis, pin, 0

    def _run(c: httpx.Client) -> dict[str, Any]:
        checked_any = False
        visible = False
        pinned = False
        last_code = -1
        # Check newest-first (`mode=2`) first so freshly posted unpinned comments appear immediately;
        # then check hot/default (`mode=3`) if not yet seen as pinned.
        for mode in ("2", "3"):
            try:
                ok_chk, vis, pin, code = _query_mode(c, mode)
            except Exception:  # noqa: BLE001
                ok_chk, vis, pin, code = False, False, False, -1
            if ok_chk:
                checked_any = True
                visible = visible or vis
                pinned = pinned or pin
                last_code = 0
                if pinned:
                    break
            elif last_code != 0:
                last_code = code
        return {
            "checked": checked_any,
            "visible": visible,
            "pinned": pinned,
            "code": last_code,
            "message": "" if checked_any else f"公开评论区核验暂不可用（{last_code}）",
        }

    referer = f"https://www.bilibili.com/video/{bvid}" if bvid else "https://www.bilibili.com"
    try:
        if client is not None:
            return _run(client)
        with _build_public_bili_client(referer=referer, proxy=proxy, timeout=timeout) as owned:
            return _run(owned)
    except Exception as exc:  # noqa: BLE001
        return {
            "checked": False,
            "visible": False,
            "pinned": False,
            "code": -1,
            "message": f"公开评论区核验网络异常：{redact_text(str(exc))}",
        }


def check_video_public_ready(
    bvid: str,
    *,
    creds: BiliWebCredentials,
    proxy: str = "",
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Check whether `bvid` is publicly visible and transcoded so comments / chapters can be attached."""
    clean_bvid = (bvid or "").strip()
    if not clean_bvid:
        return {"ready": False, "fatal": True, "message": "缺少 BVID"}

    def _run(c: httpx.Client) -> dict[str, Any]:
        resp = c.get(_PUBLIC_VIEW_URL, params={"bvid": clean_bvid})
        if resp.status_code in (429, 500, 502, 503, 504):
            return {"ready": False, "fatal": False, "message": f"B 站接口临时繁忙（HTTP {resp.status_code}）"}
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            return {"ready": False, "fatal": False, "message": "B 站稿件查询返回格式异常"}
        code = _safe_int(payload.get("code"), -1)
        msg = str(payload.get("message") or "").strip()
        if code == 0 and isinstance(payload.get("data"), dict):
            data = payload["data"]
            aid = _safe_int(data.get("aid"), 0)
            cid = _safe_int(data.get("cid"), 0)
            if cid <= 0 and isinstance(data.get("pages"), list) and data["pages"]:
                cid = _safe_int(data["pages"][0].get("cid"), 0)
            duration = _safe_int(data.get("duration"), 0)
            state = _safe_int(data.get("state"), 0)
            if aid <= 0:
                return {"ready": False, "fatal": False, "message": "稿件尚在转码初始化中（暂未分配 aid）"}
            return {
                "ready": True,
                "aid": aid,
                "cid": cid,
                "duration": duration,
                "state": state,
                "message": "稿件已公开就绪",
            }
        if code in _NOT_PUBLIC_VIEW_CODES:
            return {
                "ready": False,
                "fatal": False,
                "code": code,
                "message": "稿件当前处于审核中、仅自己可见或定时待发布状态，暂未公开",
            }
        if code == -101:
            return {"ready": False, "fatal": True, "code": code, "message": "B 站登录状态已过期，请前往「B 站投稿」重新扫码登录"}
        if code in (-412, -799):
            return {"ready": False, "fatal": False, "code": code, "message": f"触发 B 站频控/风控（{code}），稍后重试"}
        return {"ready": False, "fatal": False, "code": code, "message": f"查询稿件状态失败（{code}）：{msg or '未知状态'}"}

    try:
        if client is not None:
            return _run(client)
        with _build_bili_client(
            creds,
            referer=f"https://www.bilibili.com/video/{clean_bvid}",
            proxy=proxy,
            timeout=timeout,
        ) as owned:
            return _run(owned)
    except Exception as exc:  # noqa: BLE001
        return {"ready": False, "fatal": False, "message": f"查询稿件公开状态网络异常：{redact_text(str(exc))}"}


def _reply_error_message(code: int, raw_msg: str) -> tuple[str, bool]:
    """Return `(friendly_message, is_not_ready)` for a Bilibili `/x/v2/reply/*` error code."""
    if code in _COMMENT_NOT_READY_CODES:
        return "稿件评论区尚未开放（可能仍在审核、仅自己可见或已关闭评论）", True
    if code == -101:
        return "B 站登录状态已过期（-101），请前往「B 站投稿」重新扫码登录", False
    if code == -111:
        return "B 站 CSRF 校验失败（-111），请前往「B 站投稿」重新扫码刷新凭据", False
    if code == 12016:
        return f"评论内容疑似触发 B 站敏感词拦截（12016）：{raw_msg or '请微调文案后重试'}", False
    if code == 12025:
        return "单条评论字数超过 B 站 1000 字上限，请切换为「拆分楼中楼」或精简条目后重试", False
    if code == 12051:
        return "B 站提示重复评论（12051），请检查评论区是否已有相同内容", False
    if code in (-412, -799, 12023):
        return f"触发 B 站评论频控/风控（{code}），请稍后再试或使用一键复制手动发布", False
    return f"B 站评论接口返回异常（{code}）：{raw_msg or '未知错误'}", False


def post_and_pin_timeline_comment(
    *,
    bvid: str,
    comment_parts: Sequence[str],
    cookies_path: Path,
    auto_pin: bool = True,
    existing_rpid: str = "",
    existing_reply_rpid: str = "",
    allow_repost_if_missing: bool = False,
    verify_visibility: bool = True,
    proxy: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Publish jump-comment parts to `bvid`, optionally pin the root comment, and verify public visibility.

    Returns a structured dict:
    `{ok, not_ready, status, rpid, reply_rpid, clear_rpid, verified, message}` where `status` is one of
    `"pinned" | "posted" | "pending" | "hidden" | "failed"`.
    """
    clean_parts = [str(p or "").strip() for p in comment_parts if str(p or "").strip()]
    if not clean_parts:
        return {
            "ok": False,
            "not_ready": False,
            "status": "failed",
            "rpid": existing_rpid,
            "reply_rpid": existing_reply_rpid,
            "clear_rpid": False,
            "verified": False,
            "message": "没有可发布的空降目录内容（请至少勾选 1 条时间点）",
        }

    creds = load_biliup_web_credentials(cookies_path)
    if not creds.csrf:
        return {
            "ok": False,
            "not_ready": False,
            "status": "failed",
            "rpid": existing_rpid,
            "reply_rpid": existing_reply_rpid,
            "clear_rpid": False,
            "verified": False,
            "message": "B 站登录凭据缺少 bili_jct（CSRF），请前往「B 站投稿」重新扫码登录",
        }

    clean_bvid = (bvid or "").strip()
    referer = f"https://www.bilibili.com/video/{clean_bvid}"

    with _build_bili_client(creds, referer=referer, proxy=proxy, timeout=timeout) as client:
        ready_info = check_video_public_ready(clean_bvid, creds=creds, client=client)
        if not ready_info.get("ready"):
            return {
                "ok": False,
                "not_ready": not bool(ready_info.get("fatal")),
                "status": "failed" if ready_info.get("fatal") else "pending",
                "rpid": existing_rpid,
                "reply_rpid": existing_reply_rpid,
                "clear_rpid": False,
                "verified": False,
                "message": str(ready_info.get("message") or "稿件尚未公开"),
            }

        aid = int(ready_info["aid"])
        root_rpid = str(existing_rpid or "").strip()
        reply_rpid = str(existing_reply_rpid or "").strip()
        reposted_after_missing = False

        # 0) On manual re-check / retry with an existing rpid, verify whether that comment is truly
        #    alive in Bilibili's public comment section. If it was swallowed or deleted, clear the
        #    stale rpid and post fresh with the current (possibly edited) comment text.
        if root_rpid and allow_repost_if_missing and verify_visibility:
            pre_vis = verify_timeline_comment_visibility(
                aid=aid,
                rpid=root_rpid,
                bvid=clean_bvid,
                proxy=proxy,
                timeout=min(12.0, timeout),
            )
            if pre_vis.get("checked"):
                if auto_pin and pre_vis.get("pinned"):
                    return {
                        "ok": True,
                        "not_ready": False,
                        "status": "pinned",
                        "rpid": root_rpid,
                        "reply_rpid": reply_rpid,
                        "clear_rpid": False,
                        "verified": True,
                        "message": "核验通过：空降目录评论已在 B 站公开展示并置顶",
                    }
                if not auto_pin and pre_vis.get("visible"):
                    return {
                        "ok": True,
                        "not_ready": False,
                        "status": "posted",
                        "rpid": root_rpid,
                        "reply_rpid": reply_rpid,
                        "clear_rpid": False,
                        "verified": True,
                        "message": "核验通过：空降目录评论已在 B 站公开展示",
                    }
                if not pre_vis.get("visible"):
                    root_rpid = ""
                    reply_rpid = ""
                    reposted_after_missing = True

        posted_fresh = not bool(root_rpid)
        audit_suspect = False

        # 1) Post root comment if not yet posted
        if not root_rpid:
            resp = client.post(
                _REPLY_ADD_URL,
                data={
                    "type": "1",
                    "oid": str(aid),
                    "message": clean_parts[0][:1000],
                    "plat": "1",
                    "csrf": creds.csrf,
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                return {
                    "ok": False,
                    "not_ready": False,
                    "status": "failed",
                    "rpid": "",
                    "reply_rpid": "",
                    "clear_rpid": reposted_after_missing,
                    "verified": False,
                    "message": "B 站发评接口返回非 JSON 响应",
                }
            code = _safe_int(payload.get("code"), -1)
            if code != 0:
                friendly, is_nr = _reply_error_message(code, str(payload.get("message") or ""))
                return {
                    "ok": False,
                    "not_ready": is_nr,
                    "status": "pending" if is_nr else "failed",
                    "rpid": "",
                    "reply_rpid": "",
                    "clear_rpid": reposted_after_missing,
                    "verified": False,
                    "message": friendly,
                }
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if data.get("need_captcha"):
                return {
                    "ok": False,
                    "not_ready": False,
                    "status": "failed",
                    "rpid": "",
                    "reply_rpid": "",
                    "clear_rpid": True,
                    "verified": False,
                    "message": "B 站发评触发人机验证码风控，请稍后重试或使用「一键复制评论」手动发送",
                }
            if "reply" in data and data.get("reply") is None:
                audit_suspect = True
            raw_rpid = data.get("rpid_str") or data.get("rpid") or ""
            root_rpid = str(raw_rpid).strip()
            if not root_rpid:
                return {
                    "ok": False,
                    "not_ready": False,
                    "status": "failed",
                    "rpid": "",
                    "reply_rpid": "",
                    "clear_rpid": True,
                    "verified": False,
                    "message": "评论请求已提交但未返回评论编号，可能被 B 站拦截，请到 B 站评论区确认",
                }

        # 2) Post continuation replies under root comment when split across >1000 chars
        extra_note = ""
        if len(clean_parts) > 1 and not reply_rpid:
            last_cont_rpid = ""
            for idx, cont_msg in enumerate(clean_parts[1:], start=1):
                if idx == 1:
                    time.sleep(1.2)
                else:
                    time.sleep(1.5)
                try:
                    c_resp = client.post(
                        _REPLY_ADD_URL,
                        data={
                            "type": "1",
                            "oid": str(aid),
                            "root": root_rpid,
                            "parent": root_rpid,
                            "message": cont_msg[:1000],
                            "plat": "1",
                            "csrf": creds.csrf,
                        },
                    )
                    c_resp.raise_for_status()
                    c_payload = c_resp.json()
                    if isinstance(c_payload, dict) and _safe_int(c_payload.get("code"), -1) == 0:
                        c_data = c_payload.get("data") if isinstance(c_payload.get("data"), dict) else {}
                        last_cont_rpid = str(c_data.get("rpid_str") or c_data.get("rpid") or last_cont_rpid).strip()
                    else:
                        c_code = _safe_int(c_payload.get("code"), -1) if isinstance(c_payload, dict) else -1
                        extra_note = f"（主评已发，第 {idx} 条楼中楼续评失败：{c_code}）"
                        break
                except Exception as c_exc:  # noqa: BLE001
                    extra_note = f"（主评已发，楼中楼续评异常：{redact_text(str(c_exc))}）"
                    break
            reply_rpid = last_cont_rpid

        def _verify_after_action(*, expect_pinned: bool) -> dict[str, Any]:
            if not verify_visibility:
                return {"checked": False, "visible": False, "pinned": False}
            vis_res: dict[str, Any] = {"checked": False, "visible": False, "pinned": False}
            for delay_sec in _VISIBILITY_CHECK_DELAYS_SEC:
                time.sleep(delay_sec)
                vis_res = verify_timeline_comment_visibility(
                    aid=aid,
                    rpid=root_rpid,
                    bvid=clean_bvid,
                    proxy=proxy,
                    timeout=min(12.0, timeout),
                )
                if not vis_res.get("checked"):
                    break
                if expect_pinned and vis_res.get("pinned"):
                    break
                if not expect_pinned and vis_res.get("visible"):
                    break
            return vis_res

        if not auto_pin:
            vis = _verify_after_action(expect_pinned=False)
            if vis.get("checked") and not vis.get("visible"):
                return {
                    "ok": False,
                    "not_ready": False,
                    "status": "hidden",
                    "rpid": "",
                    "reply_rpid": "",
                    "clear_rpid": True,
                    "verified": True,
                    "message": (
                        "B 站接口虽返回成功，但在公开评论区未检测到该评论（疑似触发审核或被吞评）。"
                        "建议微调文案中易触发审核的字眼后重新发布，或点击「一键复制评论」手动粘贴。"
                    ),
                }
            if audit_suspect and not vis.get("checked"):
                return {
                    "ok": False,
                    "not_ready": False,
                    "status": "hidden",
                    "rpid": "",
                    "reply_rpid": "",
                    "clear_rpid": True,
                    "verified": False,
                    "message": "B 站返回该评论可能已进入审核或被隐藏，建议前往评论区确认或微调文案后重发",
                }
            prefix = "原评论在 B 站已不可见，已重新发布空降目录评论" if reposted_after_missing else "空降目录评论已发布"
            return {
                "ok": True,
                "not_ready": False,
                "status": "posted",
                "rpid": root_rpid,
                "reply_rpid": reply_rpid,
                "clear_rpid": False,
                "verified": bool(vis.get("checked") and vis.get("visible")),
                "message": f"{prefix}{extra_note}",
            }

        # 3) Pin root comment (wait for Bilibili async comment sync & retry on -404 / 12006 / rate limits)
        try:
            if posted_fresh:
                time.sleep(_PIN_RETRY_DELAYS_SEC[0])
            max_attempts = 1 + len(_PIN_RETRY_DELAYS_SEC)
            last_pin_code = -1
            last_pin_msg = ""
            for attempt in range(max_attempts):
                if attempt > 0:
                    delay_idx = min(attempt - 1, len(_PIN_RETRY_DELAYS_SEC) - 1)
                    time.sleep(_PIN_RETRY_DELAYS_SEC[delay_idx])
                pin_resp = client.post(
                    _REPLY_TOP_URL,
                    data={
                        "type": "1",
                        "oid": str(aid),
                        "rpid": root_rpid,
                        "action": "1",
                        "csrf": creds.csrf,
                    },
                )
                pin_resp.raise_for_status()
                pin_payload = pin_resp.json()
                last_pin_code = _safe_int(pin_payload.get("code"), -1) if isinstance(pin_payload, dict) else -1
                last_pin_msg = str(pin_payload.get("message") or "").strip() if isinstance(pin_payload, dict) else ""
                if last_pin_code == 0:
                    # 4) Verify from a cookie-free public perspective that the comment is genuinely visible & pinned
                    vis = _verify_after_action(expect_pinned=True)
                    if vis.get("checked"):
                        if vis.get("pinned"):
                            prefix = (
                                "检测到原评论在 B 站不可见，已重新发布空降目录评论并置顶"
                                if reposted_after_missing
                                else "空降目录评论已发布并置顶"
                            )
                            return {
                                "ok": True,
                                "not_ready": False,
                                "status": "pinned",
                                "rpid": root_rpid,
                                "reply_rpid": reply_rpid,
                                "clear_rpid": False,
                                "verified": True,
                                "message": f"{prefix}{extra_note}",
                            }
                        if vis.get("visible"):
                            return {
                                "ok": False,
                                "not_ready": False,
                                "status": "posted",
                                "rpid": root_rpid,
                                "reply_rpid": reply_rpid,
                                "clear_rpid": False,
                                "verified": True,
                                "message": f"评论已在 B 站公开显示，但置顶暂未生效，可稍后点击「补置顶评论」或手动置顶{extra_note}",
                            }
                        return {
                            "ok": False,
                            "not_ready": False,
                            "status": "hidden",
                            "rpid": "",
                            "reply_rpid": "",
                            "clear_rpid": True,
                            "verified": True,
                            "message": (
                                "B 站发评与置顶接口虽返回成功，但在公开评论区未检测到该评论（疑似触发审核或被吞评）。"
                                "建议微调文案中易触发审核的字眼后点击「重新发评并置顶」，或一键复制手动发送。"
                            ),
                        }
                    if audit_suspect:
                        return {
                            "ok": False,
                            "not_ready": False,
                            "status": "hidden",
                            "rpid": "",
                            "reply_rpid": "",
                            "clear_rpid": True,
                            "verified": False,
                            "message": "B 站返回该评论可能已进入审核或被隐藏，建议前往评论区确认或微调文案后重发",
                        }
                    prefix = (
                        "检测到原评论不可见，已重新发布空降目录评论并置顶"
                        if reposted_after_missing
                        else "空降目录评论已发布并置顶"
                    )
                    return {
                        "ok": True,
                        "not_ready": False,
                        "status": "pinned",
                        "rpid": root_rpid,
                        "reply_rpid": reply_rpid,
                        "clear_rpid": False,
                        "verified": False,
                        "message": f"{prefix}{extra_note}",
                    }
                if last_pin_code not in _PIN_RETRYABLE_CODES:
                    break

            if last_pin_code == 12029:
                detail = "该视频已有其他置顶评论，请先取消原置顶后再点击「补置顶评论」"
            elif last_pin_code in (-404, 12006):
                detail = "B 站评论仍在同步或审核中，暂未完成置顶；后台会自动重试，也可稍后点击「补置顶评论」"
            elif last_pin_code == -403:
                detail = "当前登录的 B 站账号无该稿件评论区管理权限，请确认账号为稿件作者"
            elif last_pin_code in (-101, -111):
                detail = f"B 站登录状态已失效（{last_pin_code}），请重新扫码后再点击「补置顶评论」"
            else:
                detail = f"自动置顶失败（{last_pin_code}：{last_pin_msg or '未知原因'}），可稍后点击「补置顶评论」或手动置顶"
            return {
                "ok": False,
                "not_ready": False,
                "status": "posted",
                "rpid": root_rpid,
                "reply_rpid": reply_rpid,
                "clear_rpid": False,
                "verified": False,
                "message": f"评论已发出，{detail}{extra_note}",
            }
        except Exception as pin_exc:  # noqa: BLE001
            return {
                "ok": False,
                "not_ready": False,
                "status": "posted",
                "rpid": root_rpid,
                "reply_rpid": reply_rpid,
                "clear_rpid": False,
                "verified": False,
                "message": f"评论已发出，但自动置顶网络异常（可点击「补置顶评论」重试）：{redact_text(str(pin_exc))}",
            }


def submit_video_chapters(
    *,
    bvid: str,
    chapters: Sequence[TimelineChapter],
    cookies_path: Path,
    proxy: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Experimental submission of progress-bar chapters (分段看点) via Creator Center Web API.

    Fails softly with clear guidance to use one-click copy if Bilibili's private endpoint rejects or changes.
    """
    selected = [ch for ch in chapters if ch.selected]
    if len(selected) < 2:
        return {
            "ok": False,
            "not_ready": False,
            "status": "skipped",
            "message": "有效分段看点不足 2 段，已跳过提交",
        }

    creds = load_biliup_web_credentials(cookies_path)
    if not creds.csrf:
        return {
            "ok": False,
            "not_ready": False,
            "status": "failed",
            "message": "B 站登录凭据缺少 bili_jct（CSRF），请前往「B 站投稿」重新扫码登录",
        }

    clean_bvid = (bvid or "").strip()
    with _build_bili_client(
        creds,
        referer="https://member.bilibili.com/platform/upload-manager/article",
        origin="https://member.bilibili.com",
        proxy=proxy,
        timeout=timeout,
    ) as client:
        ready_info = check_video_public_ready(clean_bvid, creds=creds, client=client)
        if not ready_info.get("ready"):
            return {
                "ok": False,
                "not_ready": not bool(ready_info.get("fatal")),
                "status": "failed" if ready_info.get("fatal") else "pending",
                "message": str(ready_info.get("message") or "稿件尚未过审公开"),
            }

        aid = int(ready_info["aid"])
        cid = int(ready_info.get("cid") or 0)
        duration = int(ready_info.get("duration") or 0)
        if cid <= 0 or duration <= 0:
            return {
                "ok": False,
                "not_ready": True,
                "status": "pending",
                "message": "稿件视频流暂未转码出完整时长（cid/duration 未就绪），稍后重试",
            }

        normalized = normalize_chapters(
            selected,
            duration_sec=float(duration),
            max_count=12,
            min_gap_sec=5,
            max_title_len=20,
        )
        if len(normalized) < 2:
            return {
                "ok": False,
                "not_ready": False,
                "status": "skipped",
                "message": "按实际视频时长规整后分段看点不足 2 段，已跳过提交",
            }

        cards_payload = [
            {
                "from": int(ch.from_sec),
                "to": int(min(duration, max(ch.from_sec + 5, ch.to_sec))),
                "content": ch.title,
            }
            for ch in normalized
        ]
        try:
            resp = client.post(
                _CARD_SUBMIT_URL,
                data={
                    "aid": str(aid),
                    "cid": str(cid),
                    "type": "2",
                    "permanent": "true",
                    "cards": json.dumps(cards_payload, ensure_ascii=False, separators=(",", ":")),
                    "csrf": creds.csrf,
                },
            )
            if resp.status_code == 404:
                return {
                    "ok": False,
                    "not_ready": False,
                    "status": "failed",
                    "message": "B 站分段看点接口已变更（HTTP 404），请点击「复制创作中心格式」前往稿件管理 → 个性化配置手动粘贴。",
                }
            resp.raise_for_status()
            payload = resp.json()
            code = _safe_int(payload.get("code"), -1) if isinstance(payload, dict) else -1
            if code == 0:
                return {
                    "ok": True,
                    "not_ready": False,
                    "status": "submitted",
                    "message": f"已提交 {len(cards_payload)} 个进度条分段看点（通常数分钟内在前台生效）",
                }
            msg = str(payload.get("message") or "") if isinstance(payload, dict) else ""
            if code == -101:
                return {
                    "ok": False,
                    "not_ready": False,
                    "status": "failed",
                    "message": "B 站登录状态已过期（-101），请重新扫码登录",
                }
            return {
                "ok": False,
                "not_ready": False,
                "status": "failed",
                "message": f"B 站分段看点接口拒绝（{code}：{msg or '接口参数或权限不匹配'}），可使用「一键复制」在创作中心手动粘贴。",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "not_ready": False,
                "status": "failed",
                "message": f"提交分段看点失败（已降级，不影响稿件与置顶评论）：{redact_text(str(exc))}",
            }


def dispatch_pending_timeline_for_video(
    *,
    repo: Repository,
    video: VideoRecord,
    work_dir: Path,
    cookies_path: Path,
    proxy: str = "",
    events: Any = None,
    force_comment: bool = False,
    force_chapters: bool = False,
) -> dict[str, Any]:
    """Process pending/manual timeline comment and/or chapter publishing for one uploaded video."""
    summary_doc = load_timeline_summary(work_dir)
    if summary_doc is None:
        patch: dict[str, Any] = {}
        if video.timeline_comment_status in {"pending", "posted"}:
            patch["timeline_comment_status"] = "skipped"
            patch["timeline_comment_error"] = "本地时间轴文件不存在，已停止自动发评"
        if video.timeline_chapters_status == "pending":
            patch["timeline_chapters_status"] = "skipped"
            patch["timeline_chapters_error"] = "本地时间轴文件不存在，已停止自动提交分段看点"
        if patch:
            repo.update_video(video.id, **patch)
        return {"ok": False, "message": "本地尚未生成时间轴文件"}

    vtuber = repo.get_vtuber(video.vtuber_id) if video.vtuber_id else None
    tpl = (
        (repo.get_publish_template(video.publish_template_id) if video.publish_template_id else None)
        or (repo.get_publish_template(vtuber.publish_template_id) if vtuber and vtuber.publish_template_id else None)
        or repo.get_default_publish_template()
    )
    cfg: TimelineConfig = resolve_effective_timeline_config(
        repo.get_setting("timeline", {}),
        tpl.timeline_override if tpl else None,
    )

    queued_dt = _parse_iso_utc(video.timeline_queued_at)
    timed_out = bool(
        not force_comment
        and not force_chapters
        and queued_dt is not None
        and (datetime.now(timezone.utc) - queued_dt) > timedelta(hours=cfg.comment_max_wait_hours)
    )

    result: dict[str, Any] = {"video_id": video.id, "bvid": video.bvid, "comment": None, "chapters": None}
    patch_fields: dict[str, Any] = {}

    want_comment = force_comment or video.timeline_comment_status in {"pending", "posted"}
    if want_comment:
        if timed_out and video.timeline_comment_status in {"pending", "posted"}:
            next_st = "skipped" if video.timeline_comment_status == "pending" else "failed"
            timeout_msg = (
                f"等待稿件公开已超过 {cfg.comment_max_wait_hours} 小时，已停止自动发评（可在审片台手动发布）"
                if next_st == "skipped"
                else f"评论已发出，但等待自动补置顶超过 {cfg.comment_max_wait_hours} 小时，已停止重试（可前往 B 站确认或手动置顶）"
            )
            patch_fields["timeline_comment_status"] = next_st
            patch_fields["timeline_comment_error"] = timeout_msg
            result["comment"] = {"ok": False, "status": next_st, "message": timeout_msg}
        else:
            parts = render_comment_parts(
                summary_doc.items,
                header=summary_doc.publish_options.comment_header,
                overflow_policy=summary_doc.publish_options.comment_overflow_policy,
            )
            c_res = post_and_pin_timeline_comment(
                bvid=video.bvid,
                comment_parts=parts,
                cookies_path=cookies_path,
                auto_pin=summary_doc.publish_options.auto_pin_comment,
                existing_rpid=video.timeline_comment_rpid,
                existing_reply_rpid=video.timeline_comment_reply_rpid,
                allow_repost_if_missing=force_comment,
                proxy=proxy,
            )
            result["comment"] = c_res
            patch_fields["timeline_comment_status"] = str(c_res.get("status") or "failed")
            if c_res.get("clear_rpid"):
                patch_fields["timeline_comment_rpid"] = ""
                patch_fields["timeline_comment_reply_rpid"] = ""
            else:
                if c_res.get("rpid"):
                    patch_fields["timeline_comment_rpid"] = str(c_res["rpid"])
                if c_res.get("reply_rpid"):
                    patch_fields["timeline_comment_reply_rpid"] = str(c_res["reply_rpid"])
                elif len(parts) <= 1 and c_res.get("rpid") and str(c_res.get("rpid")) != str(video.timeline_comment_rpid or ""):
                    patch_fields["timeline_comment_reply_rpid"] = ""
            patch_fields["timeline_comment_error"] = "" if c_res.get("ok") else str(c_res.get("message") or "")

    want_chapters = force_chapters or video.timeline_chapters_status == "pending"
    if want_chapters:
        if timed_out and video.timeline_chapters_status == "pending":
            patch_fields["timeline_chapters_status"] = "skipped"
            patch_fields["timeline_chapters_error"] = (
                f"等待稿件公开已超过 {cfg.comment_max_wait_hours} 小时，已停止自动提交分段看点"
            )
            result["chapters"] = {"ok": False, "status": "skipped", "message": patch_fields["timeline_chapters_error"]}
        else:
            ch_res = submit_video_chapters(
                bvid=video.bvid,
                chapters=summary_doc.chapters,
                cookies_path=cookies_path,
                proxy=proxy,
            )
            result["chapters"] = ch_res
            patch_fields["timeline_chapters_status"] = str(ch_res.get("status") or "failed")
            patch_fields["timeline_chapters_error"] = "" if ch_res.get("ok") else str(ch_res.get("message") or "")

    if patch_fields:
        repo.update_video(video.id, **patch_fields)
        if events is not None:
            events.publish(
                "timeline.publish_updated",
                {
                    "video_id": video.id,
                    "bvid": video.bvid,
                    "comment_status": patch_fields.get("timeline_comment_status", video.timeline_comment_status),
                    "chapters_status": patch_fields.get("timeline_chapters_status", video.timeline_chapters_status),
                },
            )
    return result
