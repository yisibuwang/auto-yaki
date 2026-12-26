"""Bilibili Creator Center collection (合集 / Season) API helpers using biliup_cookies.json."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from ..system.proxy import apply_httpx_proxy_kwargs

_SEASONS_LIST_URL = "https://member.bilibili.com/x2/creative/web/seasons"
_SEASON_DETAIL_URL = "https://member.bilibili.com/x2/creative/web/season"
_SEASON_EPISODES_ADD_URL = "https://member.bilibili.com/x2/creative/web/season/section/episodes/add"
_ARCHIVE_VIEW_URL = "https://member.bilibili.com/x/web/archive/view"

_CREATOR_HEADERS = {
    "Referer": "https://member.bilibili.com/platform/upload-manager/ep",
    "Origin": "https://member.bilibili.com",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}


class BilibiliSeasonSection(BaseModel):
    id: int
    title: str
    ep_count: int = 0


class BilibiliSeasonInfo(BaseModel):
    id: int
    title: str
    desc: str = ""
    cover: str = ""
    ep_count: int = 0
    sections: list[BilibiliSeasonSection] = Field(default_factory=list)
    default_section_id: int | None = None


class BiliWebCredentials(BaseModel):
    cookie_header: str
    csrf: str = ""
    mid: int = 0


class _BiliApiError(RuntimeError):
    """Structured Bilibili Creator API error carrying numeric `code`."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _clean_cookie_token(value: Any) -> str:
    return str(value).replace("\r", "").replace("\n", "").strip()


def _safe_int(value: Any, default: int = -1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _collect_cookies_into(raw_cookies: Any, target: dict[str, str]) -> None:
    if isinstance(raw_cookies, list):
        for item in raw_cookies:
            if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                k = _clean_cookie_token(item["name"])
                v = _clean_cookie_token(item["value"])
                if k:
                    target[k] = v
    elif isinstance(raw_cookies, dict):
        for k, v in raw_cookies.items():
            if k and v is not None:
                ck = _clean_cookie_token(k)
                cv = _clean_cookie_token(v)
                if ck:
                    target[ck] = cv


def load_biliup_web_credentials(cookies_path: Path) -> BiliWebCredentials:
    """Extract Web Cookie header, `bili_jct` (CSRF), and `mid` from `biliup_cookies.json`."""
    if not cookies_path.is_file():
        raise FileNotFoundError("尚未登录 B 站账号（缺少 biliup_cookies.json）")
    try:
        raw = json.loads(cookies_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法解析 B 站登录凭据：{exc}") from exc

    cookie_pairs: dict[str, str] = {}
    token_info: dict[str, Any] = {}
    if isinstance(raw, list):
        _collect_cookies_into(raw, cookie_pairs)
    elif isinstance(raw, dict):
        if isinstance(raw.get("token_info"), dict):
            token_info = raw["token_info"]
        elif isinstance(raw.get("data"), dict) and isinstance(raw["data"].get("token_info"), dict):
            token_info = raw["data"]["token_info"]

        cookie_info = raw.get("cookie_info")
        if not isinstance(cookie_info, dict) and isinstance(raw.get("data"), dict):
            cookie_info = raw["data"].get("cookie_info")
        if isinstance(cookie_info, dict):
            _collect_cookies_into(cookie_info.get("cookies"), cookie_pairs)
        if "cookies" in raw:
            _collect_cookies_into(raw.get("cookies"), cookie_pairs)
        # Also tolerate flat cookie dicts (e.g. {"SESSDATA": "...", "bili_jct": "..."})
        for fallback_key in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5"):
            if not cookie_pairs.get(fallback_key) and raw.get(fallback_key):
                cookie_pairs[fallback_key] = _clean_cookie_token(raw[fallback_key])

    if not cookie_pairs.get("SESSDATA"):
        raise ValueError("B 站登录凭据缺少 SESSDATA，请前往「B 站投稿」重新扫码登录")

    mid = _safe_int(token_info.get("mid"), 0) if token_info else 0
    if mid <= 0 and cookie_pairs.get("DedeUserID"):
        mid = _safe_int(cookie_pairs["DedeUserID"], 0)

    header = "; ".join(f"{k}={v}" for k, v in cookie_pairs.items() if k)
    return BiliWebCredentials(
        cookie_header=header,
        csrf=cookie_pairs.get("bili_jct", ""),
        mid=max(0, mid),
    )


def _build_creator_client(creds: BiliWebCredentials, *, proxy: str = "", timeout: float = 15.0) -> httpx.Client:
    headers = dict(_CREATOR_HEADERS)
    headers["Cookie"] = creds.cookie_header
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": headers,
    }
    apply_httpx_proxy_kwargs(kwargs, proxy)
    return httpx.Client(**kwargs)


def _parse_sections(raw_sections: Any) -> list[BilibiliSeasonSection]:
    """Defensively parse `sections` from either list or `{sections: [...]}` responses."""
    items: list[Any] = []
    if isinstance(raw_sections, list):
        items = raw_sections
    elif isinstance(raw_sections, dict):
        nested = raw_sections.get("sections")
        if isinstance(nested, list):
            items = nested
    parsed: list[BilibiliSeasonSection] = []
    seen_ids: set[int] = set()
    for sec in items:
        if not isinstance(sec, dict):
            continue
        sec_id_raw = sec.get("id")
        if sec_id_raw is None:
            continue
        try:
            sec_id = int(sec_id_raw)
        except (TypeError, ValueError):
            continue
        if sec_id <= 0 or sec_id in seen_ids:
            continue
        seen_ids.add(sec_id)
        ep_count = 0
        if sec.get("epCount") is not None:
            try:
                ep_count = int(sec["epCount"])
            except (TypeError, ValueError):
                ep_count = 0
        elif isinstance(sec.get("episodes"), list):
            ep_count = len(sec["episodes"])
        parsed.append(
            BilibiliSeasonSection(
                id=sec_id,
                title=str(sec.get("title") or "正片").strip() or "正片",
                ep_count=ep_count,
            )
        )
    return parsed


def _fetch_season_sections_with_client(client: httpx.Client, season_id: int) -> list[BilibiliSeasonSection]:
    resp = client.get(_SEASON_DETAIL_URL, params={"id": int(season_id)})
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        return []
    code = _safe_int(payload.get("code"), -1)
    if code == -101:
        raise _BiliApiError(-101, "B 站登录状态已过期，请前往「B 站投稿」重新扫码登录")
    if code in (-412, -799):
        raise _BiliApiError(code, f"B 站接口触发频控/风控（{code}），请稍后重试")
    if code != 0:
        return []
    data = payload.get("data") or {}
    return _parse_sections(data.get("sections"))


def list_bilibili_seasons(
    cookies_path: Path,
    *,
    proxy: str = "",
    timeout: float = 15.0,
    max_pages: int = 5,
    fetch_missing_sections: bool = True,
) -> list[BilibiliSeasonInfo]:
    """Fetch the logged-in creator's Bilibili collections (合集) and their sections."""
    creds = load_biliup_web_credentials(cookies_path)
    results: list[BilibiliSeasonInfo] = []
    seen_ids: set[int] = set()
    detail_lookups_blocked = False
    detail_lookup_count = 0

    with _build_creator_client(creds, proxy=proxy, timeout=timeout) as client:
        for pn in range(1, max(1, max_pages) + 1):
            resp = client.get(
                _SEASONS_LIST_URL,
                params={"pn": pn, "ps": 30, "order": "mtime", "sort": "desc"},
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise RuntimeError("获取 B 站合集列表失败：响应格式异常")
            code = _safe_int(payload.get("code"), -1)
            if code == -101:
                raise RuntimeError("B 站登录状态已过期，请前往「B 站投稿」重新扫码登录")
            if code in (-412, -799):
                raise RuntimeError(f"获取 B 站合集列表触发频控/风控（{code}），请稍后重试")
            if code != 0:
                raise RuntimeError(f"获取 B 站合集列表失败（{code}）：{payload.get('message') or '请稍后重试'}")

            data = payload.get("data") or {}
            seasons_raw = data.get("seasons") or []
            if not isinstance(seasons_raw, list) or not seasons_raw:
                break

            for entry in seasons_raw:
                if not isinstance(entry, dict):
                    continue
                season_obj = entry.get("season") if isinstance(entry.get("season"), dict) else entry
                sid_raw = season_obj.get("id")
                if sid_raw is None:
                    continue
                try:
                    sid = int(sid_raw)
                except (TypeError, ValueError):
                    continue
                if sid <= 0 or sid in seen_ids:
                    continue
                seen_ids.add(sid)

                sections = _parse_sections(entry.get("sections"))
                if not sections and fetch_missing_sections and not detail_lookups_blocked:
                    if detail_lookup_count > 0:
                        time.sleep(0.06)
                    detail_lookup_count += 1
                    try:
                        sections = _fetch_season_sections_with_client(client, sid)
                    except _BiliApiError as api_exc:
                        if api_exc.code == -101:
                            raise RuntimeError(str(api_exc)) from api_exc
                        detail_lookups_blocked = True
                        sections = []
                    except Exception:  # noqa: BLE001 - section detail lookup is best-effort
                        sections = []

                ep_count = 0
                if entry.get("epCount") is not None:
                    try:
                        ep_count = int(entry["epCount"])
                    except (TypeError, ValueError):
                        ep_count = 0
                elif season_obj.get("epCount") is not None:
                    try:
                        ep_count = int(season_obj["epCount"])
                    except (TypeError, ValueError):
                        ep_count = 0
                elif sections:
                    ep_count = sum(s.ep_count for s in sections)
                elif isinstance(entry.get("part_episodes"), list):
                    ep_count = len(entry["part_episodes"])

                results.append(
                    BilibiliSeasonInfo(
                        id=sid,
                        title=str(season_obj.get("title") or f"合集 #{sid}").strip(),
                        desc=str(season_obj.get("desc") or "").strip(),
                        cover=str(season_obj.get("cover") or "").strip(),
                        ep_count=ep_count,
                        sections=sections,
                        default_section_id=sections[0].id if sections else None,
                    )
                )

            total = _safe_int(data.get("total"), 0)
            if (total > 0 and len(results) >= total) or len(seasons_raw) < 30:
                break

    return results


def _fetch_archive_view_with_client(
    client: httpx.Client,
    clean_bvid: str,
    *,
    retries: int = 5,
    retry_delay_sec: float = 1.5,
) -> dict[str, Any]:
    last_err = ""
    total_attempts = max(1, int(retries))
    for attempt in range(total_attempts):
        try:
            resp = client.get(_ARCHIVE_VIEW_URL, params={"bvid": clean_bvid})
            status_code = getattr(resp, "status_code", 200)
            if status_code in (429, 500, 502, 503, 504):
                last_err = f"查询稿件详情遇到临时状态码 HTTP {status_code}"
            else:
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict):
                    last_err = "查询稿件详情返回非 JSON 对象"
                else:
                    code = _safe_int(payload.get("code"), -1)
                    if code == 0 and isinstance(payload.get("data"), dict):
                        data = payload["data"]
                        archive = data.get("archive") if isinstance(data.get("archive"), dict) else data
                        videos = data.get("videos") if isinstance(data.get("videos"), list) else []
                        aid = _safe_int(archive.get("aid") or data.get("aid"), 0)
                        cid = 0
                        if videos and isinstance(videos[0], dict):
                            cid = _safe_int(videos[0].get("cid"), 0)
                        if not cid:
                            cid = _safe_int(archive.get("cid") or data.get("cid"), 0)
                        existing_season_id = _safe_int(archive.get("season_id") or data.get("season_id"), 0)
                        title = str(archive.get("title") or data.get("title") or "").strip()
                        if aid > 0 and cid > 0:
                            return {
                                "aid": aid,
                                "cid": cid,
                                "bvid": clean_bvid,
                                "title": title,
                                "season_id": existing_season_id,
                            }
                        last_err = "稿件响应暂未返回有效的 aid/cid"
                    elif code == -101:
                        raise RuntimeError("B 站登录状态已过期，请重新扫码登录")
                    elif code == -412:
                        raise RuntimeError("查询稿件详情触发 B 站风控（-412），请稍后在审片台手动补加合集")
                    else:
                        last_err = f"查询稿件详情失败（{code}）：{payload.get('message') or '未知错误'}"
        except RuntimeError:
            raise
        except (httpx.HTTPError, ValueError, OSError) as exc:
            last_err = f"查询稿件详情网络异常：{exc}"

        if attempt + 1 < total_attempts and retry_delay_sec > 0:
            backoff = min(6.0, retry_delay_sec * (1.6**attempt))
            time.sleep(backoff)

    raise RuntimeError(last_err or f"未能获取稿件 {clean_bvid} 的 aid/cid")


def fetch_archive_view(
    bvid: str,
    cookies_path: Path,
    *,
    proxy: str = "",
    timeout: float = 15.0,
    retries: int = 5,
    retry_delay_sec: float = 1.5,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch creator-center archive view (`aid`, `cid`, `title`, `season_id`) for a BVID."""
    clean_bvid = (bvid or "").strip()
    if not clean_bvid:
        raise ValueError("缺少 BVID，无法查询稿件信息")
    if client is not None:
        return _fetch_archive_view_with_client(
            client,
            clean_bvid,
            retries=retries,
            retry_delay_sec=retry_delay_sec,
        )
    creds = load_biliup_web_credentials(cookies_path)
    with _build_creator_client(creds, proxy=proxy, timeout=timeout) as owned_client:
        return _fetch_archive_view_with_client(
            owned_client,
            clean_bvid,
            retries=retries,
            retry_delay_sec=retry_delay_sec,
        )


def add_video_to_bilibili_season(
    *,
    bvid: str,
    season_id: int,
    cookies_path: Path,
    section_id: int | None = None,
    title: str = "",
    proxy: str = "",
    timeout: float = 15.0,
    retries: int = 5,
    retry_delay_sec: float = 1.5,
) -> dict[str, Any]:
    """Attach an uploaded Bilibili video (`bvid`) to a collection/section via Creator Center API."""
    target_season_id = int(season_id or 0)
    if target_season_id <= 0:
        raise ValueError("无效的 B 站合集 ID")

    creds = load_biliup_web_credentials(cookies_path)
    if not creds.csrf:
        raise RuntimeError("B 站登录凭据缺少 bili_jct（CSRF），请前往「B 站投稿」重新扫码登录")

    with _build_creator_client(creds, proxy=proxy, timeout=timeout) as client:
        view = fetch_archive_view(
            bvid,
            cookies_path,
            proxy=proxy,
            timeout=timeout,
            retries=retries,
            retry_delay_sec=retry_delay_sec,
            client=client,
        )
        existing_season_id = int(view.get("season_id") or 0)
        explicit_section_id = int(section_id) if section_id and int(section_id) > 0 else 0

        # If the submit API already placed this archive into the target season and no specific section override was chosen
        if existing_season_id == target_season_id and explicit_section_id == 0:
            return {
                "ok": True,
                "already_bound": True,
                "season_id": target_season_id,
                "section_id": None,
                "aid": view["aid"],
                "cid": view["cid"],
                "message": f"稿件已自动归入合集（ID: {target_season_id}）",
            }

        resolved_section_id = explicit_section_id
        if resolved_section_id <= 0:
            sections = _fetch_season_sections_with_client(client, target_season_id)
            if not sections:
                raise RuntimeError(f"未能获取合集 #{target_season_id} 的小节列表，请确认合集存在且属于当前账号")
            resolved_section_id = sections[0].id

        ep_title = (title or view.get("title") or bvid).strip()[:80]
        body = {
            "sectionId": resolved_section_id,
            "episodes": [
                {
                    "title": ep_title,
                    "aid": int(view["aid"]),
                    "cid": int(view["cid"]),
                    "charging_pay": 0,
                }
            ],
        }
        post_attempts = max(1, min(3, int(retries)))
        last_post_err = ""
        for attempt in range(post_attempts):
            try:
                resp = client.post(
                    _SEASON_EPISODES_ADD_URL,
                    params={"csrf": creds.csrf},
                    json=body,
                )
                status_code = getattr(resp, "status_code", 200)
                if status_code in (429, 500, 502, 503, 504):
                    last_post_err = f"加入合集遇到临时状态码 HTTP {status_code}"
                else:
                    resp.raise_for_status()
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        last_post_err = "加入合集返回非 JSON 对象"
                    else:
                        code = _safe_int(payload.get("code"), -1)
                        msg = str(payload.get("message") or "").strip()
                        if code == 0:
                            return {
                                "ok": True,
                                "already_bound": False,
                                "season_id": target_season_id,
                                "section_id": resolved_section_id,
                                "aid": view["aid"],
                                "cid": view["cid"],
                                "message": f"已将稿件加入合集（ID: {target_season_id}）",
                            }
                        # Treat idempotent duplicate-add responses as success
                        if any(k in msg for k in ("已存在", "已在合集", "已加入合集", "重复")):
                            return {
                                "ok": True,
                                "already_bound": True,
                                "season_id": target_season_id,
                                "section_id": resolved_section_id,
                                "aid": view["aid"],
                                "cid": view["cid"],
                                "message": f"稿件已在目标合集（ID: {target_season_id}）中",
                            }
                        if code == -101:
                            raise RuntimeError("B 站登录状态已过期（-101），请前往「B 站投稿」重新扫码登录")
                        if code == -111:
                            raise RuntimeError("B 站 CSRF 校验失败（-111），请前往「B 站投稿」重新扫码刷新凭据")
                        if code == -799:
                            last_post_err = f"加入合集触发频控（-799）：{msg or '请求过于频繁'}"
                        else:
                            raise RuntimeError(f"加入合集失败（{code}）：{msg or 'B 站接口拒绝了本次请求'}")
            except RuntimeError:
                raise
            except (httpx.HTTPError, ValueError, OSError) as exc:
                last_post_err = f"加入合集网络异常：{exc}"

            if attempt + 1 < post_attempts and retry_delay_sec > 0:
                time.sleep(min(4.0, retry_delay_sec * (1.5**attempt)))

        raise RuntimeError(last_post_err or "加入合集失败：B 站接口未响应")
