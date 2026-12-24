from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from ..config import MediaSettings
from ..errors import (
    CollectionPausedError,
    CookieRequiredError,
    ExternalToolError,
    ImportPreparationStopped,
    RegionRestrictedError,
    VideoUnavailableError,
)
from ..models import AuthCheckResult, OCRObservation, VideoMetadata
from .egress import DOUYIN_EGRESS, install_browser_guard, media_response, permitted_url
from .egress_proxy import browser_network, proxy_options
from .image_download import ImageDownloadRejected, download_image_httpx
from .image_note import _acquire_file_lock, _release_file_lock, secure_profile_files
from .share import extract_creator_sec_uid

logger = logging.getLogger(__name__)

DOUYIN_AUTH_COOKIE_NAMES = {"sessionid", "sessionid_ss", "sid_guard"}
AUTH_FAILURE_TERMS = (
    "fresh cookies",
    "cookies are needed",
    "cookies have expired",
    "cookie has expired",
    "login required",
    "not logged in",
    "please log in",
    "sign in",
    "authentication required",
)
MEDIA_ID_QUERY_KEYS = {"video_id", "vid", "media_id", "item_id", "aweme_id"}



@dataclass
class CapturedCdnMedia:
    """CDN media URLs plus optional page metadata for VideoMetadata."""

    video_url: str
    audio_url: str | None = None
    unbound_audio_seen: bool = False
    page_title: str | None = None
    info: dict[str, Any] = field(default_factory=dict)


@dataclass
class CdnCaptureOutcome:
    """Primary-path capture used by download and by the auth probe.

    ``login_required`` is set only when the work page itself shows a login or
    verify wall. A missing media URL or a network error is not a login failure.
    """

    media: CapturedCdnMedia | None = None
    login_required: bool = False
    error: str | None = None


def _cdn_media_ids(url: str) -> tuple[str, ...]:
    query = parse_qs(urlsplit(url).query)
    return tuple(
        sorted(
            f"{key}={value}"
            for key, values in query.items()
            if key in MEDIA_ID_QUERY_KEYS
            for value in values
            if value
        )
    )


def _cdn_url_identity(url: str) -> str:
    parsed = urlsplit(url)
    base = f"{(parsed.hostname or '').lower()}{parsed.path}"
    media_ids = _cdn_media_ids(url)
    return f"{base}?{'&'.join(media_ids)}" if media_ids else base


def _dedupe_cdn_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        identity = _cdn_url_identity(url)
        if not identity or identity in seen:
            continue
        seen.add(identity)
        result.append(url)
    return result


def _unique_candidate_rows(
    candidates: list[tuple[str, str, int]],
) -> list[tuple[str, str, int]]:
    """Dedupe CDN candidates by host+path, preferring 200+MIME over 206 empty MIME."""
    best: dict[str, tuple[str, str, int]] = {}
    for url, content_type, status in candidates:
        identity = _cdn_url_identity(url)
        if not identity:
            continue
        current = best.get(identity)
        if current is None:
            best[identity] = (url, content_type, status)
            continue
        _, cur_type, cur_status = current
        # Complete responses beat partial ones; at equal status prefer richer MIME.
        if (status == 200 and cur_status != 200) or (
            status == cur_status and len(content_type) > len(cur_type)
        ):
            best[identity] = (url, content_type, status)
    return list(best.values())


def _score_cdn_video_url(url: str, content_type: str = "", status: int = 200) -> tuple[int, int]:
    lowered = url.lower()
    mime = content_type.partition(";")[0].strip().lower()
    score = 0
    if mime.startswith("video/"):
        score += 50
    if "media-video" in lowered:
        score += 40
    elif "video" in lowered:
        score += 10
    if ".mp4" in lowered or "mime_type=video_mp4" in lowered:
        score += 20
    if "media-audio" in lowered or "audiomp4" in lowered:
        score -= 100
    if status == 200:
        score += 5
    elif status == 206:
        score += 1
    return score, len(url)


def _score_cdn_audio_url(url: str, content_type: str = "", status: int = 200) -> tuple[int, int]:
    lowered = url.lower()
    mime = content_type.partition(";")[0].strip().lower()
    score = 0
    if mime.startswith("audio/"):
        score += 50
    if "media-audio" in lowered:
        score += 40
    elif "audiomp4" in lowered:
        score += 30
    elif "audio" in lowered:
        score += 10
    if ".mp4" in lowered or "mp4" in lowered:
        score += 10
    if "media-video" in lowered:
        score -= 100
    if status == 200:
        score += 5
    elif status == 206:
        score += 1
    return score, len(url)


def _significant_cdn_markers(url: str) -> set[str]:
    """Extract stable path/query markers that can bind a CDN URL to an aweme."""
    markers: set[str] = set()
    identity = _cdn_url_identity(url)
    if identity:
        markers.add(identity)
    parsed = urlsplit(url)
    for segment in parsed.path.split("/"):
        if len(segment) < 12:
            continue
        # Prefer opaque asset tokens (mixed alnum / tos paths), skip pure words.
        if any(ch.isdigit() for ch in segment) and any(ch.isalpha() for ch in segment):
            markers.add(segment)
    query = parse_qs(parsed.query)
    for key in ("video_id", "vid", "media_id", "item_id", "aweme_id"):
        for value in query.get(key) or []:
            value = str(value).strip()
            if value:
                markers.add(value)
    return markers


def _iter_media_addr_nodes(container: dict[str, Any]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for key, value in container.items():
        lowered = str(key).lower()
        if isinstance(value, dict) and (
            "play_addr" in lowered
            or lowered in {"download_addr", "play_url", "play_addr"}
        ):
            nodes.append(value)
        if lowered == "bit_rate" and isinstance(value, list):
            for item in value:
                if not isinstance(item, dict):
                    continue
                addr = item.get("play_addr")
                if isinstance(addr, dict):
                    nodes.append(addr)
    return nodes


def _collect_aweme_media_anchors(
    detail: dict[str, Any], *, audio: bool = False
) -> tuple[list[str], set[str]]:
    """Collect play_addr CDN URLs and URI markers for the target aweme."""
    container = detail.get("video")
    if not isinstance(container, dict):
        container = {}
    urls: list[str] = []
    markers: set[str] = set()

    def add_node(node: dict[str, Any]) -> None:
        uri = str(node.get("uri") or node.get("audio_id") or "").strip()
        if uri:
            markers.add(uri)
        url_list = node.get("url_list") or []
        if isinstance(url_list, dict):
            candidates = url_list.values()
        elif isinstance(url_list, (list, tuple)):
            candidates = url_list
        else:
            candidates = []
        for item in candidates:
            if isinstance(item, str) and item.startswith("http"):
                urls.append(item)
                markers.update(_significant_cdn_markers(item))

    if audio:
        # The video object's bitrate audio is the playback stream. The separate
        # music.play_url describes attached music and must not replace narration.
        bit_rate_audio = container.get("bit_rate_audio")
        rows = bit_rate_audio if isinstance(bit_rate_audio, list) else [bit_rate_audio]
        for row in rows:
            if not isinstance(row, dict):
                continue
            node = row.get("audio_meta")
            if isinstance(node, dict):
                add_node(node)
        video_audio = container.get("audio")
        if isinstance(video_audio, dict):
            add_node(video_audio)
            for node in _iter_media_addr_nodes(video_audio):
                add_node(node)
        return _dedupe_cdn_urls(urls), markers

    for node in _iter_media_addr_nodes(container):
        add_node(node)
    # Top-level download_addr occasionally appears beside video/music.
    if not audio:
        nested = detail.get("download_addr")
        if isinstance(nested, dict):
            for node in _iter_media_addr_nodes({"download_addr": nested}):
                add_node(node)
    return _dedupe_cdn_urls(urls), markers


def _cdn_binding_bonus(
    url: str,
    *,
    expected_work_id: str | None = None,
    markers: set[str] | None = None,
    anchor_urls: list[str] | None = None,
    require_match: bool = False,
) -> tuple[int, bool]:
    """Return (score_delta, matched) for work-bound CDN selection."""
    markers = markers or set()
    lowered = url.lower()
    identity = _cdn_url_identity(url).lower()
    bonus = 0
    matched = False
    conflicting_base = False
    for anchor in anchor_urls or []:
        candidate_base = urlsplit(url)
        anchor_base = urlsplit(anchor)
        if (
            candidate_base.hostname != anchor_base.hostname
            or candidate_base.path != anchor_base.path
        ):
            continue
        candidate_ids = set(_cdn_media_ids(url))
        anchor_ids = set(_cdn_media_ids(anchor))
        if (candidate_ids or anchor_ids) and (
            not candidate_ids or not anchor_ids or candidate_ids.isdisjoint(anchor_ids)
        ):
            # Another bitrate URL at this endpoint may still match.
            conflicting_base = True
            continue
        bonus += 1000
        matched = True
        break
    if conflicting_base and not matched:
        # Same endpoint can serve different media via its query string.
        return -1000, False
    for marker in markers:
        token = marker.strip()
        if not token:
            continue
        token_l = token.lower()
        if identity and identity == token_l:
            bonus += 1000
            matched = True
            continue
        if token_l in lowered or (identity and token_l in identity):
            bonus += 200
            matched = True
    if expected_work_id and expected_work_id in lowered:
        # Score only: work_id substring must not satisfy require_match by itself.
        bonus += 100
    if require_match and markers and not matched:
        bonus -= 1000
    return bonus, matched


def _pick_best_cdn_url(
    candidates: list[tuple[str, str, int]],
    *,
    audio: bool = False,
    expected_work_id: str | None = None,
    anchor_urls: list[str] | None = None,
    uri_markers: set[str] | None = None,
) -> str | None:
    if not candidates:
        return None
    markers: set[str] = set(uri_markers or set())
    for url in anchor_urls or []:
        markers.update(_significant_cdn_markers(url))
    # Binding is required only when aweme play_addr (or equivalent) markers exist.
    require_match = bool(markers)
    scorer = _score_cdn_audio_url if audio else _score_cdn_video_url

    def key(item: tuple[str, str, int]) -> tuple[int, int]:
        base, length = scorer(item[0], item[1], item[2])
        bonus, _ = _cdn_binding_bonus(
            item[0],
            expected_work_id=expected_work_id,
            markers=markers,
            anchor_urls=anchor_urls,
            require_match=require_match,
        )
        return base + bonus, length

    best = max(candidates, key=key)
    base_score = scorer(best[0], best[1], best[2])[0]
    bonus, matched = _cdn_binding_bonus(
        best[0],
        expected_work_id=expected_work_id,
        markers=markers,
        anchor_urls=anchor_urls,
        require_match=require_match,
    )
    if base_score + bonus < 0:
        return None
    # When the target work's play_addr is known, refuse an unbound CDN winner.
    if require_match and not matched:
        return None
    return best[0]


def _find_video_aweme_detail(
    value: Any, *, expected_work_id: str | None = None
) -> dict[str, Any] | None:
    """Find a video aweme detail object in Douyin API envelopes."""

    def matches(candidate: dict[str, Any]) -> bool:
        candidate_id = str(candidate.get("aweme_id") or candidate.get("item_id") or "")
        if not candidate_id:
            return False
        if expected_work_id is not None and candidate_id != expected_work_id:
            return False
        return bool(candidate.get("video") or candidate.get("author") or candidate.get("desc"))

    if isinstance(value, dict):
        for key in ("aweme_detail", "aweme", "item", "aweme_info"):
            candidate = value.get(key)
            if isinstance(candidate, dict) and matches(candidate):
                return candidate
        if matches(value):
            return value
        for child in value.values():
            found = _find_video_aweme_detail(child, expected_work_id=expected_work_id)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_video_aweme_detail(child, expected_work_id=expected_work_id)
            if found:
                return found
    return None


def _cover_urls_from_aweme(
    detail: dict[str, Any], *, kind: str | None = None
) -> list[str]:
    video = detail.get("video") if isinstance(detail.get("video"), dict) else {}
    urls: list[str] = []
    for key in (kind,) if kind else ("cover", "origin_cover", "dynamic_cover"):
        node = video.get(key) if video else None
        if isinstance(node, dict):
            for item in node.get("url_list") or []:
                if isinstance(item, str) and item.startswith("http"):
                    urls.append(item)
    return _dedupe_cdn_urls(urls)


def _info_from_aweme_detail(detail: dict[str, Any]) -> dict[str, Any]:
    author = detail.get("author") if isinstance(detail.get("author"), dict) else {}
    video = detail.get("video") if isinstance(detail.get("video"), dict) else {}
    sec_uid = str(author.get("sec_uid") or "") or None
    description = str(detail.get("desc") or detail.get("description") or "").strip()
    duration_ms = video.get("duration")
    duration = None
    if duration_ms is not None:
        try:
            # Douyin aweme `video.duration` is milliseconds. Do not use a
            # `> 1000` seconds/ms guess — a 40-minute video reported in seconds
            # would be wrongly divided into ~2.4s.
            duration = float(duration_ms) / 1000.0
        except (TypeError, ValueError):
            duration = None
    thumbnails = [
        {"id": kind, "url": url}
        for kind in ("cover", "origin_cover", "dynamic_cover")
        for url in _cover_urls_from_aweme(detail, kind=kind)
    ]
    return {
        "id": str(detail.get("aweme_id") or "") or None,
        "title": (description.splitlines()[0][:120] if description else None),
        "description": description or None,
        "channel": author.get("nickname") or author.get("unique_id"),
        "uploader": author.get("unique_id") or author.get("uid"),
        "uploader_id": author.get("uid"),
        "channel_url": f"https://www.douyin.com/user/{sec_uid}" if sec_uid else None,
        "uploader_url": f"https://www.douyin.com/user/{sec_uid}" if sec_uid else None,
        "timestamp": detail.get("create_time"),
        "duration": duration,
        "thumbnails": thumbnails,
        "creator_sec_uid": sec_uid,
    }


def _info_from_dom_meta(
    *,
    page_title: str | None,
    description: str,
    author: str | None,
    author_href: str | None,
) -> dict[str, Any]:
    info: dict[str, Any] = {}
    if page_title:
        info["title"] = page_title
    if description:
        info["description"] = description
        info.setdefault("title", description.splitlines()[0][:120])
    if author:
        info["channel"] = author
    if author_href:
        sec_uid = extract_creator_sec_uid(author_href)
        if sec_uid:
            info["channel_url"] = f"https://www.douyin.com/user/{sec_uid}"
            info["uploader_url"] = info["channel_url"]
            info["creator_sec_uid"] = sec_uid
    return info


def _merge_info(*parts: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            if value in (None, "", [], {}):
                continue
            if key == "thumbnails" and merged.get("thumbnails"):
                continue
            merged.setdefault(key, value)
    return merged


def _run(command: list[str], *, timeout: float = 3600) -> subprocess.CompletedProcess[str]:
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise ExternalToolError(f"缺少外部工具：{command[0]}") from exc
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise ExternalToolError(f"外部工具超时：{command[0]}") from exc
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _require_success(result: subprocess.CompletedProcess[str], tool: str) -> None:
    if result.returncode == 0:
        return
    message = (result.stderr or result.stdout or "unknown error").strip()
    lowered = message.lower()
    if _looks_like_auth_failure(lowered):
        raise CookieRequiredError("抖音下载需要更新的浏览器 cookie", details={"stderr": message})
    if "region" in lowered and ("restrict" in lowered or "available" in lowered):
        raise RegionRestrictedError("该视频存在地区限制", details={"stderr": message})
    if any(term in lowered for term in ("not available", "deleted", "private video", "404")):
        raise VideoUnavailableError("视频已删除、私密或不可访问", details={"stderr": message})
    raise ExternalToolError(f"{tool} 执行失败", details={"stderr": message})


def _looks_like_auth_failure(message: str) -> bool:
    lowered = message.lower()
    return any(token in lowered for token in AUTH_FAILURE_TERMS)


def _short_probe_error(exc: BaseException) -> str:
    name = type(exc).__name__
    text = " ".join(str(exc).split())
    if text and text != name:
        return f"{name}：{text[:180]}"
    return name


def _playwright_profile_cookie_databases(profile_dir: Path) -> list[Path]:
    """Locate Cookie DBs under the dedicated Playwright user-data-dir."""
    candidates: list[Path] = []
    for relative in (
        Path("Default/Network/Cookies"),
        Path("Default/Cookies"),
        Path("Network/Cookies"),
        Path("Cookies"),
    ):
        path = profile_dir / relative
        if (
            path.resolve().is_relative_to(profile_dir.resolve())
            and path.is_file() and path not in candidates
        ):
            candidates.append(path)
    return candidates


def _inspect_chromium_auth_cookies(databases: list[Path]) -> tuple[str, int, Path | None]:
    """Return local cookie state while never decrypting or returning cookie values."""
    if not databases:
        return "missing", 0, None
    chrome_epoch = datetime(1601, 1, 1, tzinfo=UTC)
    now_chrome_us = int((datetime.now(UTC) - chrome_epoch).total_seconds() * 1_000_000)
    found = 0
    expired = 0
    readable: Path | None = None
    for database in databases:
        try:
            uri = f"file:{quote(str(database))}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection:
                rows = connection.execute(
                    """SELECT name, expires_utc FROM cookies
                       WHERE host_key LIKE '%douyin.com'
                         AND name IN (?, ?, ?)""",
                    tuple(sorted(DOUYIN_AUTH_COOKIE_NAMES)),
                ).fetchall()
            readable = database
        except sqlite3.Error:
            continue
        for _, expires_utc in rows:
            found += 1
            expiry = int(expires_utc or 0)
            if expiry and expiry <= now_chrome_us:
                expired += 1
    if found and expired < found:
        return "available", found - expired, readable
    if found:
        return "expired", found, readable
    if readable is not None:
        return "missing", 0, readable
    return "error", 0, databases[0]


def _validate_douyin_probe_url(url: str) -> str:
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not (
        hostname == "douyin.com"
        or hostname.endswith(".douyin.com")
        or hostname == "iesdouyin.com"
        or hostname.endswith(".iesdouyin.com")
    ):
        raise ValueError("video_url 必须是抖音 URL")
    return url


def _preferred_cover_urls(info: dict[str, Any]) -> list[str]:
    thumbnails = info.get("thumbnails", [])
    return [
        item["url"]
        for item in thumbnails
        if isinstance(item, dict) and item.get("id") == "cover" and item.get("url")
    ]


def download_preferred_cover(info: dict[str, Any], target_dir: Path) -> Path | None:
    """Download Douyin's separately configured static cover when available."""
    downloaded = _download_cover_candidates(info, target_dir, kinds=("cover",))
    return downloaded[0] if downloaded else None


def _cached_cover(target_dir: Path, kind: str) -> tuple[Path, str] | None:
    prefixes = ("origin_cover", "original") if kind == "origin_cover" else (kind,)
    for prefix in prefixes:
        paths = [
            path for path in target_dir.glob(f"{prefix}.*")
            if path.is_file()
            and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
            and path.stat().st_size > 0
        ]
        if paths:
            return max(paths, key=lambda path: path.stat().st_size), (
                "douyin_cover" if kind == "cover" else kind
            )
    return None


def _download_cover_candidates(
    info: dict[str, Any],
    target_dir: Path,
    *,
    kinds: tuple[str, ...] = ("cover", "origin_cover", "dynamic_cover"),
    reuse_cache: bool = False,
) -> tuple[Path, str] | None:
    """Try each cover type in priority order and retain its actual provenance."""
    candidates = [
        (kind, item["url"])
        for kind in kinds
        for item in info.get("thumbnails", [])
        if isinstance(item, dict) and item.get("id") == kind and item.get("url")
    ]
    if not candidates:
        return None
    headers = {
        "Referer": "https://www.douyin.com/",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 Chrome/140.0 Safari/537.36"
        ),
    }
    for kind in kinds:
        for candidate_kind, url in candidates:
            if candidate_kind != kind:
                continue
            try:
                content, _content_type = download_image_httpx(url, timeout=60, headers=headers)
            except ImageDownloadRejected:
                continue
            if content.startswith(b"\x89PNG"):
                suffix = ".png"
            elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
                suffix = ".webp"
            else:
                suffix = ".jpg"
            target = target_dir / f"{kind}{suffix}"
            temporary = target.with_suffix(target.suffix + ".part")
            temporary.write_bytes(content)
            temporary.replace(target)
            return target, "douyin_cover" if kind == "cover" else kind
        if reuse_cache and (cached := _cached_cover(target_dir, kind)):
            return cached
    return None


def preferred_yt_dlp_cookie_spec(
    profile_dir: Path, settings: MediaSettings
) -> tuple[str, str, str]:
    """Return an explicit dedicated profile or require a new login."""
    state, _, _ = _inspect_chromium_auth_cookies(
        _playwright_profile_cookie_databases(profile_dir)
    )
    if state != "available":
        raise CookieRequiredError("专用浏览器登录不可用，请重新扫码")
    default = profile_dir / "Default"
    spec = f"chromium:{default if default.is_dir() else profile_dir}"
    return spec, str(profile_dir), "playwright_profile"


class YtDlpDownloader:
    def __init__(
        self,
        settings: MediaSettings,
        profile_dir: Path,
        *,
        before_navigation: Callable[[], None] | None = None,
    ) -> None:
        self.settings = settings
        self.profile_dir = profile_dir
        self._before_navigation = before_navigation
        # Chromium permits only one persistent context per profile directory.
        self._profile_lock = asyncio.Lock()

    @asynccontextmanager
    async def _locked_profile(self):
        """Serialize persistent Chromium access across threads and processes."""
        async with self._profile_lock:
            lock_path = self.profile_dir.parent / f"{self.profile_dir.name}.lock"
            lock_file = await asyncio.to_thread(_acquire_file_lock, lock_path)
            try:
                yield
            finally:
                try:
                    await asyncio.to_thread(secure_profile_files, self.profile_dir)
                finally:
                    await asyncio.to_thread(_release_file_lock, lock_file)

    def _preferred_yt_dlp_cookie_spec(self) -> tuple[str, str, str]:
        return preferred_yt_dlp_cookie_spec(self.profile_dir, self.settings)

    async def check_auth(self, *, video_url: str | None = None) -> AuthCheckResult:
        """Probe the Playwright CDN path.

        Without a work URL this only reads the local cookie database for CLI.
        A URL means the same primary download path: a media address or the first
        few KB counts as ready. ``needs_login`` requires the page itself to
        demand login. Anything else is an inconclusive probe.
        """
        if not video_url:
            return await asyncio.to_thread(self._check_auth_sync)
        probe_url = _validate_douyin_probe_url(video_url)
        outcome = await self._capture_cdn_outcome(probe_url)
        supplement = "下载器补充探测已关闭，未作为判定依据。"
        source = str(self.profile_dir)
        media_url = outcome.media.video_url if outcome.media else ""
        if media_url:
            try:
                range_note = await self._range_probe_note(media_url)
            except Exception as exc:
                range_note = (
                    f"开头一段未能下载（{type(exc).__name__}）。"
                    "结论仍按已拿到的媒体地址。"
                )
            detail = " ".join(
                part
                for part in (
                    "主路径：专用浏览器已解析到可下载媒体地址。",
                    range_note,
                    supplement,
                )
                if part
            )
            return AuthCheckResult(
                scope="video",
                state="ready",
                ok=True,
                server_verified=True,
                cookie_source=source,
                message="专用浏览器已解析到可下载媒体地址。",
                detail=detail,
            )
        if outcome.login_required:
            return AuthCheckResult(
                scope="video",
                state="needs_login",
                ok=False,
                server_verified=True,
                cookie_source=source,
                message="打开作品时确认需要登录。",
                detail=" ".join(
                    part
                    for part in (
                        "主路径确认是登录问题。",
                        outcome.error or "",
                        supplement,
                    )
                    if part
                ),
                action="douyin-wiki auth douyin",
            )
        reason = (
            outcome.error or "专用浏览器没有拿到可下载地址，也不能确认是登录失效"
        ).rstrip("。")
        return AuthCheckResult(
            scope="video",
            state="unavailable",
            ok=False,
            server_verified=False,
            cookie_source=source,
            message=(
                f"暂时无法确认。原因：{reason}。"
                "下一步：检查网络后稍后重试；若页面要求登录，再重新授权。"
            ),
            detail=supplement,
        )

    async def _range_probe_note(self, media_url: str) -> str:
        """Download the first few KB. Failure does not cancel a captured URL."""
        headers = {
            "Range": "bytes=0-4095",
            "Referer": "https://www.douyin.com/",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 Chrome/140.0 Safari/537.36"
            ),
        }
        try:
            async with media_response(media_url, DOUYIN_EGRESS, headers=headers) as response:
                if response.status_code in {200, 206}:
                    chunk = await anext(response.aiter_bytes(chunk_size=4096), b"")
                    return f"已下载开头 {len(chunk)} 字节。"
                return f"开头一段返回 HTTP {response.status_code}。"
        except (httpx.HTTPError, ExternalToolError) as exc:
            return f"开头一段未能下载（{type(exc).__name__}）。"

    async def _page_confirms_login(self, page: Any) -> bool:
        """True only when this work page is a login or verification wall."""
        from .image_note import _page_auth_blocked

        url = ""
        body = ""
        try:
            url = str(page.url or "")
        except Exception:
            url = ""
        try:
            body = (await page.locator("body").inner_text(timeout=8_000))[:20_000]
        except Exception:
            body = ""
        return _page_auth_blocked(body, None, url)

    def _check_auth_sync(self) -> AuthCheckResult:
        state, cookie_count, _ = _inspect_chromium_auth_cookies(
            _playwright_profile_cookie_databases(self.profile_dir)
        )
        messages = {
            "available": f"专用浏览器有 {cookie_count} 个未过期的登录 Cookie，尚未联网验证",
            "expired": "专用浏览器登录已过期",
            "missing": "专用浏览器尚未登录",
            "error": "专用浏览器登录状态无法读取",
        }
        return AuthCheckResult(
            scope="video",
            state=state,
            ok=state == "available",
            server_verified=False,
            cookie_source=str(self.profile_dir),
            message=messages[state],
            action=None if state == "available" else "douyin-wiki auth douyin",
        )

    async def authenticate(self) -> AuthCheckResult:
        """Keep the legacy video login command on the dedicated profile."""
        from .image_note import PlaywrightImageNoteDownloader

        await PlaywrightImageNoteDownloader(self.settings, self.profile_dir).authenticate()
        return await self.check_auth()

    async def _capture_cdn_url(self, url: str) -> CapturedCdnMedia | None:
        """Capture CDN media for download. Auth uses :meth:`_capture_cdn_outcome`."""
        outcome = await self._capture_cdn_outcome(url)
        return outcome.media

    async def _capture_cdn_outcome(self, url: str) -> CdnCaptureOutcome:
        """Capture CDN media and separate login walls from probe failures."""
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.warning("Playwright 未安装，跳过 CDN 拦截下载")
            return CdnCaptureOutcome(error="未安装 Playwright，无法用专用浏览器探测下载")

        profile_dir = self.profile_dir
        expected_work_id = None
        for part in urlsplit(url).path.strip("/").split("/"):
            if part.isdigit() and len(part) >= 10:
                expected_work_id = part
                break

        video_candidates: list[tuple[str, str, int]] = []
        audio_candidates: list[tuple[str, str, int]] = []
        payloads: list[Any] = []
        payload_tasks: list[asyncio.Task[Any]] = []
        media_hosts: Counter[str] = Counter()
        # Any HTTP 429 seen by the page pauses the batch before media is fetched.
        rate_limited: list[str] = []

        try:
            async with (
                self._locked_profile(),
                async_playwright() as playwright,
                browser_network(DOUYIN_EGRESS) as endpoint,
            ):
                from .image_note import PlaywrightImageNoteDownloader

                if self._before_navigation is not None:
                    self._before_navigation()
                PlaywrightImageNoteDownloader(self.settings, profile_dir)._prepare_profile()
                context = await playwright.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=True,
                    service_workers="block",
                    **proxy_options(endpoint),
                )
                await install_browser_guard(context, DOUYIN_EGRESS)
                try:
                    page = (
                        context.pages[0] if context.pages else await context.new_page()
                    )

                    def on_response(response: Any) -> None:
                        resp_url = response.url
                        host = (urlsplit(resp_url).hostname or "").lower()
                        content_type = response.headers.get("content-type", "")
                        status = int(response.status or 0)
                        if status == 429:
                            rate_limited.append(resp_url)
                            return
                        lowered_type = content_type.lower()
                        binary = lowered_type.startswith("application/octet-stream")
                        media_type = lowered_type.startswith(("video/", "audio/"))
                        legacy_host = host == "douyinvod.com" or host.endswith(".douyinvod.com")
                        media_hint = "json" not in lowered_type and any(
                            hint in urlsplit(resp_url).path.lower()
                            for hint in ("media-video", "media-audio", "audiomp4")
                        )
                        if media_type or binary or legacy_host or media_hint:
                            if status not in {200, 206}:
                                return
                            lowered = resp_url.lower()
                            media_hosts[host] += 1
                            is_audio = lowered_type.startswith("audio/") or any(
                                tag in lowered
                                for tag in ("media-audio", "audiomp4", "/audio")
                            )
                            is_video = (
                                lowered_type.startswith("video/")
                                or "media-video" in lowered
                                or ("video" in lowered and not is_audio)
                            )
                            if is_audio:
                                audio_candidates.append((resp_url, content_type, status))
                            elif is_video:
                                video_candidates.append((resp_url, content_type, status))
                            elif binary:
                                # The target play_addr anchors resolve ambiguous binary streams.
                                video_candidates.append((resp_url, content_type, status))
                                audio_candidates.append((resp_url, content_type, status))
                            return
                        if status != 200 or "json" not in lowered_type:
                            return
                        if not any(
                            token in resp_url.lower()
                            for token in ("aweme", "detail", "video", "item")
                        ):
                            return

                        async def _store() -> None:
                            try:
                                payloads.append(
                                    await asyncio.wait_for(response.json(), timeout=5.0)
                                )
                            except Exception as exc:
                                logger.debug(
                                    "忽略无法解析的作品接口响应：%s",
                                    type(exc).__name__,
                                )

                        try:
                            payload_tasks.append(
                                asyncio.get_running_loop().create_task(_store())
                            )
                        except RuntimeError:
                            return

                    page.on("response", on_response)
                    if self._before_navigation is not None:
                        self._before_navigation()
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    if getattr(response, "status", None) == 429 or rate_limited:
                        raise CollectionPausedError("rate_limit")
                    if getattr(response, "status", None) in {404, 410}:
                        raise VideoUnavailableError("作品已移除")

                    deadline = asyncio.get_running_loop().time() + 15.0
                    video_url: str | None = None
                    audio_url: str | None = None
                    # MIME-only video+audio must not end observation before aweme
                    # anchors exist; keep collecting so a late target douyinvod can
                    # still enter candidates. Exit early only on a bound match, or
                    # after a short settle / near deadline when anchors are absent.
                    mime_pair_since: float | None = None
                    bound_video_since: float | None = None
                    loop_video_anchors: list[str] = []
                    loop_video_markers: set[str] = set()
                    loop_audio_anchors: list[str] = []
                    loop_audio_markers: set[str] = set()
                    while asyncio.get_running_loop().time() < deadline:
                        if rate_limited:
                            raise CollectionPausedError("rate_limit")
                        now = asyncio.get_running_loop().time()
                        if payloads:
                            # A later detail can add anchors missing from an
                            # earlier, partial envelope.
                            for payload in payloads:
                                detail = _find_video_aweme_detail(
                                    payload, expected_work_id=expected_work_id
                                )
                                if not detail:
                                    continue
                                candidate_video, candidate_video_markers = (
                                    _collect_aweme_media_anchors(detail, audio=False)
                                )
                                candidate_audio, candidate_audio_markers = (
                                    _collect_aweme_media_anchors(detail, audio=True)
                                )
                                if candidate_video_markers and (
                                    not loop_video_markers
                                    or (candidate_audio_markers and not loop_audio_markers)
                                ):
                                    loop_video_anchors = candidate_video
                                    loop_video_markers = candidate_video_markers
                                    loop_audio_anchors = candidate_audio
                                    loop_audio_markers = candidate_audio_markers
                                if loop_video_markers and loop_audio_markers:
                                    break

                        near_deadline = now + 3.0 >= deadline
                        if loop_video_markers:
                            video_url = _pick_best_cdn_url(
                                _unique_candidate_rows(video_candidates),
                                expected_work_id=expected_work_id,
                                anchor_urls=loop_video_anchors,
                                uri_markers=loop_video_markers,
                            )
                            audio_url = (
                                _pick_best_cdn_url(
                                    _unique_candidate_rows(audio_candidates),
                                    audio=True,
                                    expected_work_id=expected_work_id,
                                    anchor_urls=loop_audio_anchors,
                                    uri_markers=loop_audio_markers,
                                )
                                if loop_audio_markers
                                else None
                            )
                            # Bound pick available: stop once video is matched
                            # (audio may still be catching up near deadline).
                            if video_url:
                                if bound_video_since is None:
                                    bound_video_since = now
                                if (
                                    audio_url
                                    or near_deadline
                                    or (
                                        not loop_audio_markers
                                        and now - bound_video_since >= 1.5
                                    )
                                ):
                                    break
                        else:
                            video_url = _pick_best_cdn_url(
                                _unique_candidate_rows(video_candidates)
                            )
                            # An unbound audio stream may belong to an ad or a
                            # recommended work; keep observing but never merge it.
                            audio_url = None
                            if video_url and audio_candidates:
                                if mime_pair_since is None:
                                    mime_pair_since = now
                                pending_json = any(
                                    not task.done() for task in payload_tasks
                                )
                                # Keep collecting after MIME pair so late target
                                # CDN can arrive; stretch settle while aweme JSON
                                # is still in flight (capped), else 1.5s is enough.
                                settle = 4.0 if pending_json else 1.5
                                if near_deadline or (now - mime_pair_since >= settle):
                                    break
                            elif video_url and near_deadline:
                                break
                        try:
                            await page.wait_for_event("response", timeout=500)
                        except Exception as exc:
                            # Timeouts are expected while polling CDN; do not treat
                            # bare Playwright Error as silent noise.
                            if type(exc).__name__ != "TimeoutError":
                                logger.debug(
                                    "等待 CDN 响应时出现异常：%s",
                                    type(exc).__name__,
                                )
                            await page.wait_for_timeout(250)

                    # Short grace so late aweme JSON after CDN ready can still enqueue.
                    if payload_tasks or video_url:
                        try:
                            await page.wait_for_timeout(400)
                        except Exception:
                            await asyncio.sleep(0.4)

                    if payload_tasks:
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*payload_tasks, return_exceptions=True),
                                timeout=5.0,
                            )
                        except TimeoutError:
                            for task in payload_tasks:
                                if not task.done():
                                    task.cancel()
                            logger.debug(
                                "作品接口 JSON 解析超时，继续使用已捕获的元数据"
                            )

                    if rate_limited:
                        raise CollectionPausedError("rate_limit")
                    page_title = (
                        (await page.title()).strip().removesuffix(" - 抖音").strip()
                    )
                    if rate_limited:
                        raise CollectionPausedError("rate_limit")
                    dom_meta = await page.evaluate(
                        """
                            () => {
                              const description =
                                document.querySelector('meta[name="description"]')
                                  ?.content || '';
                              const authorLink =
                                document.querySelector('a[href*="/user/"]');
                              return {
                                description,
                                author: authorLink?.innerText?.trim() || '',
                                authorHref: authorLink?.href || ''
                              };
                            }
                            """
                    )
                    # A 429 may arrive while the title and DOM are read; never hand the
                    # media to the download step after that.
                    if rate_limited:
                        raise CollectionPausedError("rate_limit")

                    info_parts: list[dict[str, Any]] = []
                    aweme_detail: dict[str, Any] | None = None
                    best_detail_score = (-1, -1)
                    for payload in payloads:
                        detail = _find_video_aweme_detail(
                            payload, expected_work_id=expected_work_id
                        )
                        if not detail:
                            continue
                        _, detail_video_markers = _collect_aweme_media_anchors(detail)
                        _, detail_audio_markers = _collect_aweme_media_anchors(
                            detail, audio=True
                        )
                        score = (int(bool(detail_video_markers)), int(bool(detail_audio_markers)))
                        if score > best_detail_score:
                            aweme_detail = detail
                            best_detail_score = score
                        if score == (1, 1):
                            break
                    if aweme_detail is not None:
                        info_parts.append(_info_from_aweme_detail(aweme_detail))
                    info_parts.append(
                        _info_from_dom_meta(
                            page_title=page_title or None,
                            description=str((dom_meta or {}).get("description") or ""),
                            author=str((dom_meta or {}).get("author") or "") or None,
                            author_href=str((dom_meta or {}).get("authorHref") or "")
                            or None,
                        )
                    )
                    info = _merge_info(*info_parts)

                    video_anchors: list[str] = []
                    video_markers: set[str] = set()
                    audio_anchors: list[str] = []
                    audio_markers: set[str] = set()
                    if aweme_detail is not None:
                        video_anchors, video_markers = _collect_aweme_media_anchors(
                            aweme_detail, audio=False
                        )
                        audio_anchors, audio_markers = _collect_aweme_media_anchors(
                            aweme_detail, audio=True
                        )

                    # Always re-select after aweme binding is known so an early
                    # MIME-only winner (ad/recommend CDN) cannot stick.
                    video_url = _pick_best_cdn_url(
                        _unique_candidate_rows(video_candidates),
                        expected_work_id=expected_work_id,
                        anchor_urls=video_anchors,
                        uri_markers=video_markers,
                    )
                    audio_url = (
                        _pick_best_cdn_url(
                            _unique_candidate_rows(audio_candidates),
                            audio=True,
                            expected_work_id=expected_work_id,
                            anchor_urls=audio_anchors,
                            uri_markers=audio_markers,
                        )
                        if audio_markers
                        else None
                    )
                    # Without both a target work ID and its media anchors, a
                    # page CDN response may belong to an ad or recommendation.
                    if not expected_work_id or not video_markers or not video_url:
                        login_required = await self._page_confirms_login(page)
                        if rate_limited:
                            raise CollectionPausedError("rate_limit")
                        outcome = CdnCaptureOutcome(
                            login_required=login_required,
                            error=(
                                f"媒体响应 {sum(media_hosts.values())} 个，视频候选 "
                                f"{len(video_candidates)} 个，音频候选 {len(audio_candidates)} 个；"
                                f"域名统计 {dict(media_hosts.most_common(10))}；"
                                f"作品媒体关联{'存在但没有匹配' if video_markers else '缺失'}"
                            ),
                        )
                    else:
                        outcome = CdnCaptureOutcome(
                            media=CapturedCdnMedia(
                                video_url=video_url,
                                audio_url=audio_url,
                                unbound_audio_seen=bool(audio_candidates and not audio_url),
                                page_title=page_title or info.get("title"),
                                info=info,
                            )
                        )
                finally:
                    await context.close()
            if rate_limited:
                raise CollectionPausedError("rate_limit")
            return outcome
        except (CollectionPausedError, ImportPreparationStopped):
            raise
        except Exception as exc:
            if rate_limited:
                raise CollectionPausedError("rate_limit") from exc
            if isinstance(exc, VideoUnavailableError):
                raise
            logger.warning("Playwright CDN 拦截失败（%s）", type(exc).__name__)
            text = f"{type(exc).__name__}: {exc}"
            if _looks_like_auth_failure(text):
                return CdnCaptureOutcome(
                    login_required=True, error=_short_probe_error(exc)
                )
            return CdnCaptureOutcome(error=_short_probe_error(exc))

    async def _download_direct(self, url: str, target: Path, media_type: str) -> None:
        staged = target.with_suffix(".part")
        try:
            async with media_response(
                url, DOUYIN_EGRESS, headers={"Referer": "https://www.douyin.com/"}
            ) as response:
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if response.status_code != 200 or not (
                    content_type.startswith(media_type + "/")
                    or content_type == "application/octet-stream"
                ):
                    raise ExternalToolError("媒体服务器未返回预期的音视频内容")
                with staged.open("wb") as output:
                    async for chunk in response.aiter_bytes():
                        output.write(chunk)
                if not staged.stat().st_size:
                    raise ExternalToolError("媒体服务器返回空文件")
                staged.replace(target)
        except httpx.HTTPError:
            raise ExternalToolError("媒体下载网络请求失败") from None
        finally:
            staged.unlink(missing_ok=True)

    async def download(self, url: str, video_id: str, target_dir: Path) -> VideoMetadata:
        target_dir.mkdir(parents=True, exist_ok=True)

        if not permitted_url(url, DOUYIN_EGRESS):
            raise ExternalToolError("拒绝访问未审核的作品地址")
        outcome = await self._capture_cdn_outcome(url)
        cdn_result = outcome.media
        if cdn_result is None:
            if outcome.login_required:
                raise CookieRequiredError("专用浏览器需要重新登录或完成验证")
            raise ExternalToolError("专用浏览器未取得可用的媒体地址")
        audio_url = cdn_result.audio_url
        page_title = cdn_result.page_title
        info = dict(cdn_result.info)
        video_path = target_dir / "original.mp4"
        await self._download_direct(cdn_result.video_url, video_path, "video")
        if audio_url or cdn_result.unbound_audio_seen:
            probe = await asyncio.to_thread(
                _run,
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "a",
                    "-show_entries",
                    "stream=index",
                    "-of",
                    "csv=p=0",
                    str(video_path),
                ],
                timeout=60,
            )
            _require_success(probe, "ffprobe 音轨检查")
            if probe.stdout.strip():
                # The video already carries its original audio. Never replace it
                # with a separate music/CDN response from the page.
                audio_url = None
            elif not audio_url and cdn_result.unbound_audio_seen:
                raise ExternalToolError("未取得可确认属于该作品的音轨")
        if audio_url:
            audio_path = target_dir / "audio.mp4"
            await self._download_direct(audio_url, audio_path, "audio")
            merged = target_dir / "merged.mp4"
            merge_result = await asyncio.to_thread(
                _run,
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(video_path),
                    "-i",
                    str(audio_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c",
                    "copy",
                    "-shortest",
                    str(merged),
                ],
                timeout=600,
            )
            _require_success(merge_result, "ffmpeg 合并音视频")
            if not merged.is_file() or merged.stat().st_size == 0:
                raise ExternalToolError("ffmpeg 未生成合并后的视频")
            merged.replace(video_path)

        downloaded_cover = await asyncio.to_thread(
            _download_cover_candidates, info, target_dir, reuse_cache=True
        )
        media_path = video_path
        if downloaded_cover is None:
            for kind in ("cover", "origin_cover", "dynamic_cover"):
                if downloaded_cover := _cached_cover(target_dir, kind):
                    break
        thumbnail_path = downloaded_cover[0] if downloaded_cover else None
        timestamp = info.get("timestamp") or info.get("release_timestamp")
        published_at = datetime.fromtimestamp(timestamp, UTC) if timestamp else None
        duration = info.get("duration")
        thumbnail_kind = downloaded_cover[1] if downloaded_cover else None
        channel_url = str(info.get("channel_url") or info.get("uploader_url") or "")
        creator_sec_uid = info.get("creator_sec_uid") or extract_creator_sec_uid(channel_url)
        return VideoMetadata(
            video_id=video_id,
            original_url=url,
            canonical_url=f"https://www.douyin.com/video/{video_id}",
            title=page_title or info.get("title") or info.get("description") or "抖音视频",
            # Douyin exposes the human-readable display name as ``channel`` while
            # ``uploader`` can be the numeric account id.
            author=info.get("channel") or info.get("uploader"),
            published_at=published_at,
            duration_seconds=float(duration) if duration is not None else None,
            description=info.get("description"),
            media_path=str(media_path),
            thumbnail_path=str(thumbnail_path) if thumbnail_path else None,
            thumbnail_kind=thumbnail_kind,
            creator_sec_uid=str(creator_sec_uid) if creator_sec_uid else None,
            creator_uid=str(info.get("uploader_id") or "") or None,
            creator_unique_id=(
                str(info.get("uploader") or "")
                if str(info.get("uploader") or "").isdigit()
                else None
            ),
            creator_url=info.get("channel_url") or info.get("uploader_url"),
        )



class FFmpegMediaProcessor:
    async def probe_duration(self, video_path: Path) -> float:
        result = await asyncio.to_thread(
            _run,
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
        )
        _require_success(result, "ffprobe")
        try:
            return float(result.stdout.strip())
        except ValueError as exc:
            raise ExternalToolError("ffprobe 无法读取视频时长") from exc

    async def extract_audio(self, video_path: Path, audio_path: Path) -> Path:
        result = await asyncio.to_thread(
            _run,
            [
                "ffmpeg",
                "-y",
                "-i",
                str(video_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(audio_path),
            ],
        )
        _require_success(result, "ffmpeg")
        return audio_path

    async def extract_frames(
        self,
        video_path: Path,
        frames_dir: Path,
        *,
        duration_seconds: float,
        interval_seconds: int,
        scene_threshold: float,
        max_frames: int,
    ) -> list[tuple[int, Path]]:
        return await asyncio.to_thread(
            self._extract_frames_sync,
            video_path,
            frames_dir,
            duration_seconds,
            interval_seconds,
            scene_threshold,
            max_frames,
        )

    def _extract_frames_sync(
        self,
        video_path: Path,
        frames_dir: Path,
        duration_seconds: float,
        interval_seconds: int,
        scene_threshold: float,
        max_frames: int,
    ) -> list[tuple[int, Path]]:
        frames_dir.mkdir(parents=True, exist_ok=True)
        scene_result = _run(
            [
                "ffmpeg",
                "-hide_banner",
                "-i",
                str(video_path),
                "-vf",
                f"select='gt(scene,{scene_threshold})',showinfo",
                "-f",
                "null",
                "-",
            ],
            timeout=7200,
        )
        scene_times = [
            float(value) for value in re.findall(r"pts_time:([0-9.]+)", scene_result.stderr)
        ]
        periodic = [
            float(value) for value in range(0, max(1, int(duration_seconds) + 1), interval_seconds)
        ]
        times = sorted(
            {round(value, 2) for value in [*periodic, *scene_times] if value <= duration_seconds}
        )
        if len(times) > max_frames:
            step = len(times) / max_frames
            times = [times[int(index * step)] for index in range(max_frames)]

        frames: list[tuple[int, Path]] = []
        for timestamp in times:
            timestamp_ms = int(timestamp * 1000)
            output = frames_dir / f"frame-{timestamp_ms:010d}.jpg"
            result = _run(
                [
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    f"{timestamp:.3f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(1280,iw)':-2",
                    "-q:v",
                    "3",
                    str(output),
                ]
            )
            if result.returncode == 0 and output.exists():
                frames.append((timestamp_ms, output))
        return frames


class VisionOCR:
    def __init__(self, script_path: Path) -> None:
        self.script_path = script_path

    async def recognize(self, frames: list[tuple[int, Path]]) -> list[OCRObservation]:
        """frames[*][0] is timestamp_ms for video frames (same contract as RapidOCR)."""
        if not frames:
            return []
        if not shutil.which("swift"):
            raise ExternalToolError("未找到 Swift，无法运行 macOS Vision OCR")
        if not self.script_path.exists():
            raise ExternalToolError(
                "Vision OCR 脚本不存在", details={"path": str(self.script_path)}
            )
        return await asyncio.to_thread(self._recognize_sync, frames)

    def _recognize_sync(self, frames: list[tuple[int, Path]]) -> list[OCRObservation]:
        arguments = [
            value
            for source_index, path in frames
            for value in (str(source_index), str(path))
        ]
        result = _run(["swift", str(self.script_path), *arguments], timeout=3600)
        if result.returncode != 0:
            raise ExternalToolError(
                "macOS Vision OCR 执行失败",
                details={"stderr": result.stderr[-2000:]},
            )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ExternalToolError(
                "macOS Vision OCR 返回了无效 JSON",
                details={"cause": str(exc)},
            ) from exc
        if not isinstance(payload, list):
            raise ExternalToolError("macOS Vision OCR 返回格式错误")
        failures = [item for item in payload if item.get("error")]
        if failures:
            raise ExternalToolError(
                "macOS Vision OCR 无法解码部分图片",
                details={"failures": failures[:20]},
            )
        observations: list[OCRObservation] = []
        for item in payload:
            text = str(item.get("text", "")).strip()
            path = str(item.get("path", ""))
            source_index = int(item.get("sourceIndex", 0))
            if text:
                observations.append(
                    OCRObservation(
                        timestamp_ms=source_index,
                        source_index=source_index,
                        text=text,
                        confidence=item.get("confidence"),
                        image_path=path,
                    )
                )
        return observations
