from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from douyin_wiki.adapters.embeddings import EmbeddingService
from douyin_wiki.adapters.share import ResolvedShare
from douyin_wiki.config import AppConfig, EmbeddingSettings, MediaSettings
from douyin_wiki.models import (
    AnalysisMode,
    OCRObservation,
    ReminderCandidate,
    TranscriptSegment,
    VideoMetadata,
)
from douyin_wiki.service import DouyinWikiService


@pytest.fixture(autouse=True)
def _isolate_douyin_browser(request, tmp_path_factory, monkeypatch):
    """Keep every test away from the real dedicated browser profile and from douyin.com.

    The default profile lives in the user's home directory and may hold a logged-in
    account; a real adapter that finds it opens www.douyin.com. Each test therefore gets
    an empty profile path of its own, and launching a persistent Chromium context is
    refused unless the test is marked ``local_browser_profile`` (temporary profile and
    only the local egress proxy). Real httpx requests to non-loopback hosts are refused
    too. Live tests run untouched when explicitly enabled. Subprocesses (for example
    yt-dlp) are outside these patches and must be replaced with fakes in tests.
    """
    if request.node.get_closest_marker("live") and os.environ.get("DOUYIN_WIKI_RUN_LIVE") == "1":
        yield
        return
    profile = tmp_path_factory.mktemp("browser-profile") / "profile"
    monkeypatch.setenv("DOUYIN_WIKI_BROWSER_PROFILE", str(profile))
    monkeypatch.setenv("DOUYIN_SEDIMENT_XHS_PROFILE", str(profile.parent / "xhs"))
    if request.node.get_closest_marker("local_browser_profile"):
        yield
        return

    from playwright.async_api import BrowserType as AsyncBrowserType
    from playwright.sync_api import BrowserType as SyncBrowserType

    attempts: list[str] = []
    message = (
        "测试默认不允许启动持久化浏览器（会打开真实抖音）。请注入假的适配器；"
        "确实只连本地代理的测试才加 @pytest.mark.local_browser_profile。"
    )

    async def refuse_async(self, user_data_dir, *args, **kwargs):
        attempts.append(str(user_data_dir))
        raise RuntimeError(message)

    def refuse_sync(self, user_data_dir, *args, **kwargs):
        attempts.append(str(user_data_dir))
        raise RuntimeError(message)

    monkeypatch.setattr(AsyncBrowserType, "launch_persistent_context", refuse_async)
    monkeypatch.setattr(SyncBrowserType, "launch_persistent_context", refuse_sync)

    # Real httpx transports may only reach loopback; tests use httpx.MockTransport instead.
    import httpx

    requests: list[str] = []
    http_message = "测试默认不允许发出真实 HTTP 请求。请用 httpx.MockTransport 或注入假的解析器。"
    real_async = httpx.AsyncHTTPTransport.handle_async_request
    real_sync = httpx.HTTPTransport.handle_request

    def refuse_remote(request) -> None:
        if request.url.host not in {"127.0.0.1", "::1", "localhost"}:
            requests.append(str(request.url))
            raise httpx.ConnectError(http_message, request=request)

    async def guarded_async(self, request):
        refuse_remote(request)
        return await real_async(self, request)

    def guarded_sync(self, request):
        refuse_remote(request)
        return real_sync(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded_sync)
    yield
    # Callers often swallow these errors, so a refused attempt must still fail the test.
    assert not attempts, f"{message} 被拦下的启动：{attempts}"
    assert not requests, f"{http_message} 被拦下的请求：{requests}"


class FakeResolver:
    async def resolve(self, share_text: str) -> ResolvedShare:
        video_id = "7672717300746907078"
        return ResolvedShare(
            original_url="https://v.douyin.com/uvHsRpXIn8s/",
            canonical_url=f"https://www.douyin.com/video/{video_id}",
            video_id=video_id,
            redirect_chain=(
                "https://v.douyin.com/uvHsRpXIn8s/",
                f"https://www.douyin.com/video/{video_id}",
            ),
        )


class FakeDownloader:
    def __init__(self, duration: float = 90) -> None:
        self.duration = duration
        self.calls = 0

    async def download(self, url: str, video_id: str, target_dir: Path) -> VideoMetadata:
        self.calls += 1
        target_dir.mkdir(parents=True, exist_ok=True)
        video = target_dir / "original.mp4"
        video.write_bytes(b"fake video")
        thumbnail = target_dir / "original.jpeg"
        thumbnail.write_bytes(b"fake thumbnail")
        return VideoMetadata(
            video_id=video_id,
            original_url=url,
            canonical_url=url,
            title="离职后如何筛选财经媒体",
            author="Nee霓公子",
            published_at=datetime(2026, 8, 18, tzinfo=UTC),
            duration_seconds=self.duration,
            description="财经媒体筛选方法",
            media_path=str(video),
            thumbnail_path=str(thumbnail),
        )


class FakeMediaProcessor:
    async def probe_duration(self, video_path: Path) -> float:
        return 90

    async def extract_audio(self, video_path: Path, audio_path: Path) -> Path:
        audio_path.write_bytes(b"fake audio")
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
        frames_dir.mkdir(parents=True, exist_ok=True)
        frame = frames_dir / "frame-0000000000.jpg"
        frame.write_bytes(b"fake frame")
        return [(0, frame)]


class FakeTranscriber:
    def __init__(self, *, low_confidence: bool = False) -> None:
        self.low_confidence = low_confidence

    async def transcribe(self, audio_path: Path, output_dir: Path) -> list[TranscriptSegment]:
        return [
            TranscriptSegment(
                id=0,
                start_ms=0,
                end_ms=5000,
                text="离职以后我取关了很多财经媒体。",
                confidence=0.95,
                avg_logprob=-0.1,
            ),
            TranscriptSegment(
                id=1,
                start_ms=5000,
                end_ms=9000,
                text=(
                    "10号会打5折。" if self.low_confidence else "筛选信息源要看它能否提供一手证据。"
                ),
                confidence=0.2 if self.low_confidence else 0.94,
                avg_logprob=-1.5 if self.low_confidence else -0.2,
            ),
        ]


class FakeOCR:
    async def recognize(self, frames: list[tuple[int, Path]]) -> list[OCRObservation]:
        return [OCRObservation(timestamp_ms=0, text="财经媒体筛选", confidence=0.99)]




class FakeReminderAdapter:
    def __init__(self) -> None:
        self.created = []

    def create(
        self, candidate: ReminderCandidate, *, source_url: str, idempotency_key: str | None = None
    ) -> str:
        self.created.append((candidate, source_url, idempotency_key))
        return "system-reminder-1"


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        vault_path=tmp_path / "vault",
        analysis_mode=AnalysisMode.GATEWAY,
        embeddings=EmbeddingSettings(provider="hash", fallback_dimensions=128),
        media=MediaSettings(
            retention_days=30,
            cloud_confirmation_minutes=30,
            max_duration_minutes=120,
            frame_interval_seconds=10,
            max_frames=5,
        ),
    )


@pytest.fixture
def fake_reminders() -> FakeReminderAdapter:
    return FakeReminderAdapter()


@pytest.fixture
def service(config: AppConfig, fake_reminders: FakeReminderAdapter) -> DouyinWikiService:
    instance = DouyinWikiService(
        config,
        resolver=FakeResolver(),
        downloader=FakeDownloader(),
        media=FakeMediaProcessor(),
        transcriber=FakeTranscriber(),
        ocr=FakeOCR(),
        embeddings=EmbeddingService(config.embeddings),
        reminders=fake_reminders,
    )
    instance.initialize(initialize_git=False)
    return instance
