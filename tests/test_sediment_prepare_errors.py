"""Login expiry, unavailable works, captcha/rate limits and pacing on the path Codex actually calls: ``get_import_context``."""

import asyncio
import fcntl
import time

import pytest

from douyin_wiki import sediment_mcp
from douyin_wiki.errors import (
    BrowserAuthRequiredError,
    CollectionPausedError,
    CookieRequiredError,
    ExternalToolError,
    VideoUnavailableError,
)
from douyin_wiki.favorites_models import FavoriteInventory, FavoriteWork
from douyin_wiki.media_stage import PreparedVideo
from douyin_wiki.models import TranscriptSegment

IDS = ["7000000000000000001", "7000000000000000002"]


def _prepared(work_id):
    return PreparedVideo(
        "示例",
        "作者",
        2,
        (TranscriptSegment(id=0, start_ms=0, end_ms=1000, text=f"自制测试 {work_id}"),),
        None,
    )


@pytest.fixture
def started(tmp_path, monkeypatch):
    """A batch with two checked works whose preparation the test controls."""
    vault = tmp_path / "test-vault"
    vault.mkdir()
    runtime = sediment_mcp.Runtime(vault, tmp_path / "state")
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: runtime)

    async def inventory():
        return FavoriteInventory(
            account_id="fake",
            complete=True,
            works=[
                FavoriteWork(work_id=i, canonical_url=f"https://www.douyin.com/video/{i}")
                for i in IDS
            ],
        )

    monkeypatch.setattr(runtime, "inventory", inventory)
    asyncio.run(sediment_mcp.refresh_favorites())
    checklist = runtime.batches.checklist
    checklist.write_text(checklist.read_text().replace("- [ ]", "- [x]"))
    batch = sediment_mcp.start_selected_batch()["id"]

    calls = []
    failures = {}

    async def prepare(url, work_id, *, batch_id):
        calls.append(work_id)
        if work_id in failures:
            raise failures.pop(work_id)
        return _prepared(work_id)

    monkeypatch.setattr(runtime, "prepare", prepare)
    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(sediment_mcp.asyncio, "sleep", no_sleep)
    return runtime, batch, calls, failures, sleeps


PAUSES = [
    (CollectionPausedError("login"), "login"),
    (CollectionPausedError("captcha"), "captcha"),
    (CollectionPausedError("rate_limit"), "rate_limit"),
    (BrowserAuthRequiredError("页面要求登录或验证"), "login"),
    (CookieRequiredError("专用浏览器需要重新登录"), "login"),
]


@pytest.mark.parametrize(("error", "reason"), PAUSES)
def test_login_captcha_and_rate_limit_pause_the_whole_batch(started, monkeypatch, error, reason):
    runtime, batch, calls, failures, _ = started
    failures[IDS[0]] = error

    result = asyncio.run(sediment_mcp.get_import_context(batch))
    assert result["pause_reason"] == reason
    assert result["pending"] == IDS
    # Codex must be told what to do next (D3): check the phone first, never retry on its own.
    # A captcha page also arrives as "login", so the text must not claim the login expired.
    message = result["pause_message"]
    assert "手机" in message and "不要" in message and "重试" in message
    assert "已过期" not in message
    # A pause is not an ordinary failure: the row keeps its tick and gets no failure count.
    text = runtime.batches.checklist.read_text()
    assert "失败" not in text and text.count("- [x]") == 2

    # The pause survives a restart and nothing is fetched until the user resumes (D3).
    restarted = sediment_mcp.Runtime(runtime.batches.vault, runtime.root)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: restarted)
    monkeypatch.setattr(restarted, "prepare", runtime.prepare)
    assert asyncio.run(sediment_mcp.get_import_context(batch))["pause_reason"] == reason
    assert calls == [IDS[0]]

    asyncio.run(sediment_mcp.resume_import_batch(batch))
    context = asyncio.run(sediment_mcp.get_import_context(batch))
    assert context["work_id"] == IDS[0]
    assert calls == [IDS[0], IDS[0]]


def test_unavailable_work_is_marked_and_the_batch_moves_on(started):
    runtime, batch, calls, failures, _ = started
    failures[IDS[0]] = VideoUnavailableError("作品已移除")

    result = asyncio.run(sediment_mcp.get_import_context(batch))
    assert result["pause_reason"] is None
    assert result["pending"] == [IDS[1]]
    assert "⚠️ 不可用" in runtime.batches.checklist.read_text()

    context = asyncio.run(sediment_mcp.get_import_context(batch))
    assert context["work_id"] == IDS[1]


def test_ordinary_failure_is_counted_and_the_batch_moves_on(started):
    runtime, batch, calls, failures, _ = started
    failures[IDS[0]] = ExternalToolError("转写失败")

    result = asyncio.run(sediment_mcp.get_import_context(batch))
    assert result["pause_reason"] is None
    assert result["pending"] == [IDS[1]]
    text = runtime.batches.checklist.read_text()
    # First ordinary failure keeps the tick so the work is retried in a later batch.
    assert "❌ 失败 1 次" in text and text.count("- [x]") == 2

    context = asyncio.run(sediment_mcp.get_import_context(batch))
    assert context["work_id"] == IDS[1]


def test_unexpected_errors_are_not_swallowed(started):
    runtime, batch, calls, failures, _ = started
    failures[IDS[0]] = RuntimeError("程序缺陷")

    with pytest.raises(RuntimeError):
        asyncio.run(sediment_mcp.get_import_context(batch))
    batch_state = runtime.batches.get_import_batch(batch)
    assert batch_state.pending == IDS and batch_state.pause_reason is None
    assert "失败" not in runtime.batches.checklist.read_text()


def test_consecutive_downloads_wait_a_random_two_to_five_seconds(started, monkeypatch):
    runtime, batch, calls, failures, sleeps = started
    monkeypatch.setattr(sediment_mcp.random, "uniform", lambda low, high: (low, high) and 4.0)
    failures[IDS[0]] = VideoUnavailableError("作品已移除")

    asyncio.run(sediment_mcp.get_import_context(batch))
    assert sleeps == []
    asyncio.run(sediment_mcp.get_import_context(batch))
    assert calls == IDS
    assert len(sleeps) == 1 and 3.0 < sleeps[0] <= 4.0


@pytest.mark.parametrize("change", ["pause", "advance"])
def test_import_rechecks_shared_batch_after_waiting_to_fetch(started, monkeypatch, change):
    runtime, batch, calls, *_ = started
    other = sediment_mcp.Runtime(runtime.batches.vault, runtime.root)
    runtime._next_fetch = time.monotonic() + 60
    waits = []

    async def change_batch_during_wait(seconds):
        waits.append(seconds)
        error = (
            CollectionPausedError("rate_limit")
            if change == "pause"
            else VideoUnavailableError("作品已移除")
        )
        other.batches.record_prepare_error(batch, IDS[0], error)

    monkeypatch.setattr(sediment_mcp.asyncio, "sleep", change_batch_during_wait)
    result = asyncio.run(sediment_mcp.get_import_context(batch))

    assert len(waits) == 1 and waits[0] > 0
    assert not runtime.evidence_path(batch, IDS[0]).exists()
    if change == "pause":
        assert result["pause_reason"] == "rate_limit"
        assert result["pending"] == IDS
        assert calls == []
    else:
        assert result["work_id"] == IDS[1]
        assert calls == IDS[1:]


def test_running_batch_has_no_pause_message(started):
    runtime, batch, *_ = started
    state = sediment_mcp.get_import_batch(batch)
    assert state["pause_reason"] is None and state["pause_message"] is None


@pytest.mark.parametrize("reason", ["login", "captcha", "rate_limit"])
def test_inventory_pause_text_sends_the_user_to_the_phone_first(reason):
    text = str(CollectionPausedError(reason))
    assert "手机" in text and "已过期" not in text


class _FakeResponse:
    def __init__(self, url, status=200, payload=None, content_type="application/json"):
        self.url = url
        self.status = status
        self.headers = {"content-type": content_type}
        self._payload = payload or {}

    async def json(self):
        return self._payload


class _FakeBody:
    def __init__(self, page=None):
        self.page = page

    async def inner_text(self, timeout=0):
        if self.page is not None:
            await self.page.deliver_late("inner_text")
        return "作品正文" * 200


class _FakePage:
    """Replays the given responses to the page's response listener during ``goto``.

    ``late`` maps a page step (``inner_text``, ``title``, ``evaluate``) to responses
    that only arrive while that step runs, i.e. after the page has loaded.
    """

    def __init__(self, page_status, responses, late=None):
        self.page_status = page_status
        self.responses = responses
        self.late = dict(late or {})
        self.handler = None
        self.url = ""

    def on(self, event, handler):
        self.handler = handler

    async def deliver(self, responses):
        for response in responses:
            outcome = self.handler(response)
            if asyncio.iscoroutine(outcome):
                await outcome

    async def deliver_late(self, step):
        await self.deliver(self.late.pop(step, []))

    async def goto(self, url, **options):
        self.url = url
        await self.deliver(self.responses)
        return _FakeResponse(url, self.page_status, content_type="text/html")

    async def wait_for_timeout(self, ms):
        pass

    async def wait_for_event(self, event, timeout=0):
        raise TimeoutError("timeout")

    def locator(self, selector):
        return _FakeBody(self)

    async def title(self):
        await self.deliver_late("title")
        return "示例 - 抖音"

    async def evaluate(self, script):
        await self.deliver_late("evaluate")
        return {"description": "", "author": "", "authorHref": ""}


def _fake_browser(monkeypatch, page, request=None):
    from contextlib import asynccontextmanager

    import playwright.async_api as playwright_api

    from douyin_wiki.adapters import image_note, media

    class FakeContext:
        pages = [page]

        async def route_web_socket(self, *args):
            pass

        async def close(self):
            await page.deliver_late("close")

    class FakeChromium:
        async def launch_persistent_context(self, **options):
            context = FakeContext()
            context.request = request if request is not None else object()
            return context

    @asynccontextmanager
    async def fake_playwright():
        yield type("FakePlaywright", (), {"chromium": FakeChromium()})()

    @asynccontextmanager
    async def fake_network(policy):
        yield "http://127.0.0.1:9"

    monkeypatch.setattr(playwright_api, "async_playwright", fake_playwright)
    for module in (image_note, media):
        monkeypatch.setattr(module, "browser_network", fake_network)


@pytest.mark.parametrize("kind", ["video", "image_note"])
@pytest.mark.parametrize("pause_at", ["profile_lock", "browser_setup", None])
def test_import_rechecks_shared_batch_before_opening_the_work_page(
    started, monkeypatch, tmp_path, kind, pause_at
):
    from douyin_wiki.adapters import image_note, media
    from douyin_wiki.config import AppConfig

    runtime, batch, *_ = started
    other = sediment_mcp.Runtime(runtime.batches.vault, runtime.root)
    config = AppConfig(vault_path=runtime.batches.vault)
    profile = tmp_path / "profile"
    monkeypatch.setenv("DOUYIN_WIKI_BROWSER_PROFILE", str(profile))
    monkeypatch.setattr(sediment_mcp, "load_config", lambda: config)
    monkeypatch.setattr(runtime, "prepare", sediment_mcp.Runtime.prepare.__get__(runtime))
    kind_path = "note" if kind == "image_note" else "video"
    inventory = FavoriteInventory(
        account_id="fake",
        complete=True,
        works=[
            FavoriteWork(
                work_id=work_id,
                source_kind=kind,
                canonical_url=f"https://www.douyin.com/{kind_path}/{work_id}",
            )
            for work_id in IDS
        ],
    )
    runtime.write_json(runtime.root / "inventory.json", inventory.model_dump(mode="json"))

    def pause():
        other.batches.record_prepare_error(batch, IDS[0], CollectionPausedError("rate_limit"))

    opened = []

    class Page(_FakePage):
        def on(self, event, handler):
            super().on(event, handler)
            if pause_at == "browser_setup":
                pause()

        async def goto(self, url, **options):
            opened.append(url)
            return await super().goto(url, **options)

    _fake_browser(monkeypatch, Page(404, []))
    adapter = image_note if kind == "image_note" else media
    acquire = adapter._acquire_file_lock
    lock_path = tmp_path / "profile.lock"

    async def get_context_while_lock_is_held():
        loop = asyncio.get_running_loop()
        waiting = asyncio.Event()

        def acquire_after_wait(path):
            assert path == lock_path
            loop.call_soon_threadsafe(waiting.set)
            return acquire(path)

        monkeypatch.setattr(adapter, "_acquire_file_lock", acquire_after_wait)
        with lock_path.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            pending = asyncio.create_task(sediment_mcp.get_import_context(batch))
            try:
                await asyncio.wait_for(waiting.wait(), timeout=5)
                assert not pending.done()
                if pause_at == "profile_lock":
                    pause()
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)
        return await asyncio.wait_for(pending, timeout=5)

    result = asyncio.run(get_context_while_lock_is_held())

    if pause_at is None:
        assert opened == [inventory.works[0].canonical_url]
        assert result["pause_reason"] is None
        assert result["pending"] == IDS[1:]
    else:
        assert opened == []
        assert result["pause_reason"] == "rate_limit"
        assert result["pending"] == IDS
    assert "失败" not in runtime.batches.checklist.read_text()
    assert not runtime.evidence_path(batch, IDS[0]).exists()


NOTE_URL = f"https://www.douyin.com/note/{IDS[0]}"
DETAIL_URL = f"https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={IDS[0]}"


def _image_downloader(monkeypatch, tmp_path, page, downloaded):
    from douyin_wiki.adapters import image_note
    from douyin_wiki.config import MediaSettings
    from douyin_wiki.models import SourceKind, VideoMetadata

    _fake_browser(monkeypatch, page)
    downloader = image_note.PlaywrightImageNoteDownloader(MediaSettings(), tmp_path / "profile")

    async def images_on_page(page, *, url, work_id):
        metadata = VideoMetadata(
            video_id=work_id,
            original_url=url,
            canonical_url=url,
            title="示例",
            source_kind=SourceKind.IMAGE_NOTE,
        )
        return metadata, ["https://p3-pc-sign.douyinpic.com/a.jpg"]

    async def download_images(context, urls, target_dir, **options):
        downloaded.extend(urls)
        return []

    monkeypatch.setattr(downloader, "_from_dom", images_on_page)
    monkeypatch.setattr(downloader, "_download_images", download_images)
    return downloader


async def test_image_note_page_429_pauses_instead_of_asking_for_login(tmp_path, monkeypatch):
    downloaded = []
    downloader = _image_downloader(monkeypatch, tmp_path, _FakePage(429, []), downloaded)
    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(NOTE_URL, IDS[0], tmp_path / "work")
    assert caught.value.reason == "rate_limit" and downloaded == []


async def test_image_note_detail_429_stops_before_any_image_is_fetched(tmp_path, monkeypatch):
    downloaded = []
    page = _FakePage(200, [_FakeResponse(DETAIL_URL, 429)])
    downloader = _image_downloader(monkeypatch, tmp_path, page, downloaded)
    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(NOTE_URL, IDS[0], tmp_path / "work")
    assert caught.value.reason == "rate_limit" and downloaded == []


async def test_image_429_pauses_instead_of_failing(tmp_path, monkeypatch):
    from douyin_wiki.adapters import image_note
    from douyin_wiki.config import MediaSettings

    _fake_browser(monkeypatch, _FakePage(200, []))
    downloader = image_note.PlaywrightImageNoteDownloader(MediaSettings(), tmp_path / "profile")

    async def images_on_page(page, *, url, work_id):
        return None, ["https://p3-pc-sign.douyinpic.com/a.jpg"]

    async def rate_limited(*args, **kwargs):
        raise CollectionPausedError("rate_limit")  # what image_download does on HTTP 429

    monkeypatch.setattr(downloader, "_from_dom", images_on_page)
    monkeypatch.setattr(image_note, "download_image_playwright", rate_limited)
    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(NOTE_URL, IDS[0], tmp_path / "work")
    assert caught.value.reason == "rate_limit"


async def test_video_detail_429_stops_before_the_video_is_downloaded(tmp_path, monkeypatch):
    from douyin_wiki.adapters import media
    from douyin_wiki.config import MediaSettings

    page = _FakePage(
        200,
        [
            _FakeResponse("https://v3.douyinvod.com/x/media-video/seg", content_type="video/mp4"),
            _FakeResponse("https://v3.douyinvod.com/x/media-audio/a", content_type="audio/mp4"),
            _FakeResponse(DETAIL_URL, 429),
        ],
    )
    _fake_browser(monkeypatch, page)
    downloader = media.YtDlpDownloader(MediaSettings(), tmp_path / "profile")
    downloaded = []

    async def download_direct(url, target, media_type):
        downloaded.append(url)

    monkeypatch.setattr(downloader, "_download_direct", download_direct)
    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(
            f"https://www.douyin.com/video/{IDS[0]}", IDS[0], tmp_path / "work"
        )
    assert caught.value.reason == "rate_limit" and downloaded == []


def test_a_paused_batch_never_writes_its_report_until_resumed(started):
    runtime, batch, *_ = started
    batches = runtime.batches
    batches.record_prepare_error(batch, IDS[0], CollectionPausedError("captcha"))
    # Another session finishes every work while this batch is paused.
    batches.record_prepare_error(batch, IDS[0], VideoUnavailableError("作品已移除"))
    batches.record_prepare_error(batch, IDS[1], VideoUnavailableError("作品已移除"))
    assert batches.get_import_batch(batch).pending == []

    result = asyncio.run(sediment_mcp.get_import_context(batch))
    assert result["pause_reason"] == "captcha" and "report" not in result
    assert not list((batches.vault / "00 收件箱").glob("*报告*"))

    asyncio.run(sediment_mcp.resume_import_batch(batch))
    finished = asyncio.run(sediment_mcp.get_import_context(batch))
    assert finished["pause_reason"] is None and "report" in finished


def test_unavailable_work_is_listed_in_the_batch_report(started):
    runtime, batch, calls, failures, _ = started
    failures[IDS[0]] = VideoUnavailableError("作品已移除")
    asyncio.run(sediment_mcp.get_import_context(batch))
    asyncio.run(sediment_mcp.get_import_context(batch))
    saved = sediment_mcp.submit_import_source(
        batch,
        IDS[1],
        "摘要",
        takeaways=["要点"],
        excerpts=[[0, f"自制测试 {IDS[1]}"]],
    )
    report = (runtime.batches.vault / saved["report"]).read_text()
    assert "不可用" in report and "作品已删除、设为私密或不可访问" in report


def test_login_pause_only_asks_for_a_new_scan_when_login_really_expired():
    text = CollectionPausedError.messages["login"]
    assert "确认登录已失效" in text and "完成验证" in text
    for message in CollectionPausedError.messages.values():
        assert "等用户说「继续」" in message


def test_a_pause_from_another_session_wins_over_writing_the_report(started, monkeypatch):
    runtime, batch, *_ = started
    batches = runtime.batches
    for work_id in IDS:
        batches.record_prepare_error(batch, work_id, VideoUnavailableError("作品已移除"))
    real_write = sediment_mcp.write_batch_report

    def paused_just_before_writing(*args, **kwargs):
        # Another session pauses the batch after this one checked, before it writes.
        batches.record_prepare_error(batch, IDS[0], CollectionPausedError("captcha"))
        return real_write(*args, **kwargs)

    monkeypatch.setattr(sediment_mcp, "write_batch_report", paused_just_before_writing)
    result = sediment_mcp._finish_status(runtime, batch)
    assert result["pause_reason"] == "captcha" and "report" not in result
    assert not list((batches.vault / "00 收件箱").glob("*报告*"))


def test_resuming_a_batch_with_nothing_left_writes_its_report(started):
    runtime, batch, *_ = started
    batches = runtime.batches
    batches.record_prepare_error(batch, IDS[0], CollectionPausedError("captcha"))
    for work_id in IDS:
        batches.record_prepare_error(batch, work_id, VideoUnavailableError("作品已移除"))

    resumed = asyncio.run(sediment_mcp.resume_import_batch(batch))
    assert resumed["pause_reason"] is None and "report" in resumed


@pytest.mark.parametrize(
    "action", [sediment_mcp.resume_import_batch, sediment_mcp.get_import_context]
)
def test_finished_batch_keeps_an_existing_empty_report(started, action):
    runtime, batch, *_ = started
    for work_id in IDS:
        runtime.batches.record_prepare_error(batch, work_id, VideoUnavailableError("作品已移除"))
    report = runtime.batches.checklist.parent / f"抖音批次报告 {batch}.md"
    report.write_bytes(b"")

    result = asyncio.run(action(batch))

    assert result["report"] == str(report)
    assert report.read_bytes() == b""


# --- A 429 that arrives after the page has loaded (Codex review, round 3) ---

IMAGE_URLS = [
    "https://p3-pc-sign.douyinpic.com/a.jpg",
    "https://p3-pc-sign.douyinpic.com/b.jpg",
]


def _late_image_downloader(monkeypatch, tmp_path, page, image_urls, requested):
    """Real ``_download_images``; only the network call and the DOM read are faked."""
    from douyin_wiki.adapters import image_note
    from douyin_wiki.config import MediaSettings
    from douyin_wiki.models import SourceKind, VideoMetadata

    _fake_browser(monkeypatch, page)
    downloader = image_note.PlaywrightImageNoteDownloader(MediaSettings(), tmp_path / "profile")

    async def images_on_page(page, *, url, work_id):
        await page.deliver_late("from_dom")
        metadata = VideoMetadata(
            video_id=work_id,
            original_url=url,
            canonical_url=url,
            title="示例",
            source_kind=SourceKind.IMAGE_NOTE,
        )
        return metadata, list(image_urls)

    async def fetch_image(request, url, **options):
        requested.append(url)
        await page.deliver_late("image")
        return b"\xff\xd8\xff" + url.encode(), "image/jpeg"

    monkeypatch.setattr(downloader, "_from_dom", images_on_page)
    monkeypatch.setattr(image_note, "download_image_playwright", fetch_image)
    return downloader


async def test_detail_429_during_the_first_image_stops_the_second(tmp_path, monkeypatch):
    requested = []
    page = _FakePage(200, [], late={"image": [_FakeResponse(DETAIL_URL, 429)]})
    downloader = _late_image_downloader(monkeypatch, tmp_path, page, IMAGE_URLS, requested)
    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(NOTE_URL, IDS[0], tmp_path / "work")
    assert caught.value.reason == "rate_limit"
    assert requested == IMAGE_URLS[:1]
    assert not (tmp_path / "work").exists()


@pytest.mark.parametrize("with_existing_target", [False, True])
async def test_image_note_429_while_closing_browser_leaves_target_untouched(
    tmp_path, monkeypatch, with_existing_target
):
    requested = []
    target = tmp_path / "work"
    if with_existing_target:
        target.mkdir()
        (target / "001.jpg").write_bytes(b"existing image")
    page = _FakePage(200, [], late={"close": [_FakeResponse(DETAIL_URL, 429)]})
    downloader = _late_image_downloader(monkeypatch, tmp_path, page, IMAGE_URLS, requested)

    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(NOTE_URL, IDS[0], target)

    assert caught.value.reason == "rate_limit"
    assert requested == IMAGE_URLS
    assert not list(tmp_path.glob(".work.staging-*"))
    if with_existing_target:
        assert {file.name: file.read_bytes() for file in target.iterdir()} == {
            "001.jpg": b"existing image"
        }
    else:
        assert not target.exists()


async def test_image_note_429_stops_before_following_an_image_redirect(tmp_path, monkeypatch):
    from pyee.asyncio import AsyncIOEventEmitter

    from douyin_wiki.adapters import image_note
    from douyin_wiki.config import MediaSettings

    events = AsyncIOEventEmitter()
    page = _FakePage(200, [])
    monkeypatch.setattr(page, "on", events.on)
    requested = []

    class Request:
        async def get(self, url, **options):
            requested.append(url)
            if len(requested) == 1:
                # Playwright dispatches the event without awaiting async listeners.
                events.emit("response", _FakeResponse(DETAIL_URL, 429))
            response = _FakeResponse(url, status=302)
            response.headers["location"] = "https://p3-pc-sign.douyinpic.com/redirected.jpg"
            return response

    _fake_browser(monkeypatch, page, request=Request())
    downloader = image_note.PlaywrightImageNoteDownloader(MediaSettings(), tmp_path / "profile")

    async def images_on_page(page, *, url, work_id):
        return None, IMAGE_URLS

    monkeypatch.setattr(downloader, "_from_dom", images_on_page)
    try:
        with pytest.raises(CollectionPausedError) as caught:
            await downloader.download(NOTE_URL, IDS[0], tmp_path / "work")
    finally:
        await events.wait_for_complete()
        assert requested == IMAGE_URLS[:1]

    assert caught.value.reason == "rate_limit"
    assert not (tmp_path / "work").exists()
    assert not list(tmp_path.glob(".work.staging-*"))


@pytest.mark.parametrize("step", ["inner_text", "from_dom"])
async def test_429_while_reading_the_page_pauses_instead_of_asking_for_login(
    tmp_path, monkeypatch, step
):
    requested = []
    page = _FakePage(200, [], late={step: [_FakeResponse(DETAIL_URL, 429)]})
    downloader = _late_image_downloader(monkeypatch, tmp_path, page, [], requested)
    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(NOTE_URL, IDS[0], tmp_path / "work")
    assert caught.value.reason == "rate_limit" and requested == []


VIDEO_CDN = "https://v3.douyinvod.com/target/media-video/seg"


class _SlowPage(_FakePage):
    async def wait_for_timeout(self, ms):
        await asyncio.sleep(min(ms, 50) / 1000)


@pytest.mark.parametrize("step", ["title", "evaluate", "close"])
async def test_429_while_reading_video_details_stops_before_the_download(
    tmp_path, monkeypatch, step
):
    from douyin_wiki.adapters import media
    from douyin_wiki.config import MediaSettings

    detail = {
        "aweme_detail": {
            "aweme_id": IDS[0],
            "desc": "目标作品",
            "video": {
                "duration": 5000,
                "play_addr": {"uri": "v0200targeturi0001", "url_list": [VIDEO_CDN]},
            },
        }
    }
    page = _SlowPage(
        200,
        [
            _FakeResponse(VIDEO_CDN, content_type="video/mp4"),
            _FakeResponse(DETAIL_URL, payload=detail),
        ],
        late={step: [_FakeResponse(DETAIL_URL, 429)]},
    )
    _fake_browser(monkeypatch, page)
    downloader = media.YtDlpDownloader(MediaSettings(), tmp_path / "profile")
    downloaded = []
    evaluated = []
    evaluate_page = page.evaluate

    async def evaluate(script):
        evaluated.append(script)
        return await evaluate_page(script)

    async def download_direct(url, target, media_type):
        downloaded.append(url)

    monkeypatch.setattr(downloader, "_download_direct", download_direct)
    monkeypatch.setattr(page, "evaluate", evaluate)
    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(
            f"https://www.douyin.com/video/{IDS[0]}", IDS[0], tmp_path / "work"
        )
    assert caught.value.reason == "rate_limit" and downloaded == []
    assert not page.late
    assert len(evaluated) == (0 if step == "title" else 1)


async def test_video_429_while_closing_browser_takes_precedence_over_unavailable(
    tmp_path, monkeypatch
):
    from douyin_wiki.adapters import media
    from douyin_wiki.config import MediaSettings

    page = _FakePage(404, [], late={"close": [_FakeResponse(DETAIL_URL, 429)]})
    _fake_browser(monkeypatch, page)
    downloader = media.YtDlpDownloader(MediaSettings(), tmp_path / "profile")

    with pytest.raises(CollectionPausedError) as caught:
        await downloader.download(
            f"https://www.douyin.com/video/{IDS[0]}", IDS[0], tmp_path / "work"
        )

    assert caught.value.reason == "rate_limit"
    assert not page.late


async def test_video_details_without_a_late_429_still_reach_the_download(
    tmp_path, monkeypatch
):
    """Guards the test above: the same fake page does get as far as the download."""
    from douyin_wiki.adapters import media
    from douyin_wiki.config import MediaSettings

    detail = {
        "aweme_detail": {
            "aweme_id": IDS[0],
            "desc": "目标作品",
            "video": {
                "duration": 5000,
                "play_addr": {"uri": "v0200targeturi0001", "url_list": [VIDEO_CDN]},
            },
        }
    }
    page = _SlowPage(
        200,
        [
            _FakeResponse(VIDEO_CDN, content_type="video/mp4"),
            _FakeResponse(DETAIL_URL, payload=detail),
        ],
    )
    _fake_browser(monkeypatch, page)
    downloader = media.YtDlpDownloader(MediaSettings(), tmp_path / "profile")
    downloaded = []

    async def download_direct(url, target, media_type):
        downloaded.append(url)
        raise RuntimeError("stop after the download starts")

    monkeypatch.setattr(downloader, "_download_direct", download_direct)
    with pytest.raises(RuntimeError):
        await downloader.download(
            f"https://www.douyin.com/video/{IDS[0]}", IDS[0], tmp_path / "work"
        )
    assert downloaded == [VIDEO_CDN]
