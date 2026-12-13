from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from douyin_wiki.config import AppConfig
from douyin_wiki.models import AuthCheckResult, EntryRecord, RetentionPolicy
from douyin_wiki.service import DouyinWikiService


class OfflineBrowserAdapter:
    """Stands in for a Douyin browser adapter; reports a session that was never set up.

    The real adapters open www.douyin.com in a persistent Chromium, so web tests must
    not get them by default. Anything beyond ``check_auth`` fails loudly.
    """

    def __init__(self, scope: str) -> None:
        self.scope = scope
        self.check_calls: list[dict] = []

    async def check_auth(self, **kwargs) -> AuthCheckResult:
        self.check_calls.append(kwargs)
        return AuthCheckResult(
            scope=self.scope,
            state="missing",
            ok=False,
            cookie_source="offline-test-profile",
            message="专用浏览器会话尚未初始化（测试替身）",
            action="douyin-wiki auth douyin",
        )


def offline_browser_adapters() -> dict[str, OfflineBrowserAdapter]:
    return {
        "downloader": OfflineBrowserAdapter("video"),
        "image_note_downloader": OfflineBrowserAdapter("image_note"),
        "creator_adapter": OfflineBrowserAdapter("creator"),
        "favorites_adapter": OfflineBrowserAdapter("favorites"),
        "collection_adapter": OfflineBrowserAdapter("collection"),
    }


def local_client(app, **kwargs):
    """TestClient with Origin so mutating requests pass the local CSRF gate."""
    headers = {"Origin": "http://testserver", **(kwargs.pop("headers", {}) or {})}
    return TestClient(app, headers=headers, **kwargs)


def _web_fixture(tmp_path: Path) -> tuple[AppConfig, DouyinWikiService]:
    vault = tmp_path / "vault"
    source_dir = vault / "wiki" / "sources"
    raw_dir = vault / "raw" / "assets" / "123"
    data_dir = vault / "wiki" / ".data" / "sources"
    source_dir.mkdir(parents=True)
    raw_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    (raw_dir / "cover.webp").write_bytes(b"RIFFfakeWEBP")
    (vault / "raw" / "测试记录.md").write_text("原始记录", encoding="utf-8")
    image_dir = vault / "raw" / "images" / "123"
    image_dir.mkdir(parents=True)
    (image_dir / "001.webp").write_bytes(b"RIFFfakeIMAGE")
    cover_dir = vault / "raw" / "covers"
    cover_dir.mkdir(parents=True)
    (cover_dir / "123.jpg").write_bytes(b"fakeJPEG")
    source = source_dir / "测试文章_123.md"
    source.write_text(
        """---
type: source
video_id: '123'
author: 测试博主
published: '2026-08-23T08:00:00+08:00'
captured: '2026-08-23T09:00:00+08:00'
status: 正常
source_kind: video
cover_image: raw/assets/123/cover.webp
content_type: tutorial
tags:
  - 咖啡
inspirations:
  - text: 保留这段方法
---
# 测试文章

![封面](../../raw/assets/123/cover.webp)

## 灵感

- 保留这段方法

## 一句话

这是一条本地资料。

## 核心收获

- 关键结论

<script>alert('x')</script>

## 来源

- [原始采集记录](../../raw/测试记录.md)
- [打开原作品](https://www.douyin.com/video/123)
""",
        encoding="utf-8",
    )
    (data_dir / "123.md").write_text("机器数据，不应展示", encoding="utf-8")
    config = AppConfig(
        vault_path=vault,
        embeddings={"provider": "offline", "fallback_dimensions": 32},
    )
    service = DouyinWikiService(config, **offline_browser_adapters())
    service.database.initialize()
    now = datetime.now(UTC)
    entry = EntryRecord(
        id="dy-123",
        video_id="123",
        title="测试文章",
        original_url="https://www.douyin.com/video/123",
        canonical_url="https://www.douyin.com/video/123",
        raw_path="raw/测试记录.md",
        source_path="wiki/sources/测试文章_123.md",
        status="active",
        media_status="present",
        retention=RetentionPolicy.KEEP,
        summary="这是一条本地资料。",
        inspirations=[{"text": "保留这段方法"}],
        tags=["咖啡"],
        created_at=now,
        updated_at=now,
    )
    service.database.upsert_entry(
        entry,
        {
            "metadata": {
                "video_id": "123",
                "original_url": "https://www.douyin.com/video/123",
                "canonical_url": "https://www.douyin.com/video/123",
                "title": "测试文章",
                "author": "测试博主",
                "source_kind": "video",
            },
            "analysis": {
                "analysis_version": 2,
                "title": "测试文章",
                "one_liner": "这是一条本地资料。",
                "takeaways": ["关键结论"],
                "chapters": [],
                "knowledge_atoms": [],
            },
        },
    )
    return config, service
