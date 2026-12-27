"""仅用于独立测试 Vault 的离线联调。Codex 可从任意工作目录启动：

    uv run --directory "<仓库根目录>" --no-sync python -m tests.support.xhs_fake_mcp

将 <仓库根目录> 替换为绝对路径，环境变量 XHS_FAKE_SCENARIO_FILE 也用绝对路径。
按正常 MCP 配置 DOUYIN_WIKI_CONFIG、DOUYIN_SEDIMENT_STATE、
DOUYIN_SEDIMENT_PROTECTED_VAULTS 和独立的 DOUYIN_SEDIMENT_XHS_PROFILE。
场景文件示例 {"scenario":"verification"}。每次调用重新读取，暂停后可换成
{"scenario":"complete"} 再明确要求继续。首次调用前可加 "checked": 2，
仅在测试 Vault 小红书清单不存在时预置勾选行。切换独立用例请用新的测试状态目录。
处理场景示例 {"scenario":"complete","notes":["video","images","verification"]}，
也支持 expired_link 和 unavailable。
"""

import json
import os
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from douyin_wiki import sediment_mcp, xhs_mcp, xhs_profile, xhs_refresh
from douyin_wiki.adapters import xiaohongshu_browser
from douyin_wiki.adapters.xiaohongshu_browser import NotePage
from douyin_wiki.errors import ExternalToolError
from douyin_wiki.sediment_platforms import XIAOHONGSHU
from tests.test_xhs_refresh import HOST, OTHER, USER, Browser, http, page, snapshot


def scenario():
    return json.loads(Path(os.environ["XHS_FAKE_SCENARIO_FILE"]).read_text())


def notes():
    value = scenario().get("notes", [])
    return [value] if isinstance(value, str) else value


def mode(i):
    values = notes()
    return values[i] if i < len(values) else "images"


def key(i):
    return format(i, "x") * 24


def collection(i, more=True):
    event = page(i, more)
    item = event.body["data"]["notes"][0]
    item.update(note_id=key(i - 1), display_title="清点标题", user={"nickname": "清点作者"})
    if mode(i - 1) == "no_token":
        item.pop("xsec_token")
    if mode(i - 1) == "missing":
        item["note_id"] = "f" * 24
    return event


def detail(browser, url):
    XIAOHONGSHU.egress.ledger.record(url, True)
    note_id = urlsplit(url).path.split("/")[-1]
    name = mode(int(note_id[0], 16))
    if name == "browser":
        raise OSError("SYNTHETIC_COOKIE")
    if name in ("verification", "rate_limit", "permission"):
        browser.queue.append(
            http({"verification": 461, "rate_limit": 429, "permission": 403}[name])
        )
    if name == "account":
        browser.queue.extend([snapshot(), snapshot(OTHER)])
    if name == "page_changed":
        return NotePage(200, url, "")
    media = "https://example.invalid/file?sig=SYNTHETIC_SIG"
    card = dict(
        noteId=note_id,
        type="normal",
        desc=scenario().get("body", "作者正文"),
        imageList=[{"urlDefault": media}] * (3 if name == "images" else 1),
    )
    if name in ("video", "silent", "cover_failed"):
        stream = {"masterUrl": media, "duration": 3500}
        card.update(type="video", video={"media": {"stream": {"main": [stream]}}})
    if name in ("expired_link", "unavailable"):
        card = None
    state = {
        "user": {"userInfo": {"userId": USER, "guest": name == "login"}},
        "note": {"noteDetailMap": {note_id: {"note": card}}},
    }
    return NotePage(200, url, f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>")


async def video(urls, directory):
    path = directory / "video.mp4"
    path.write_bytes(b"video")
    return path


async def images(urls, directory):
    if scenario().get("fail_images"):
        raise ExternalToolError("SYNTHETIC_SIG")
    files = []
    for i in range(len(urls)):
        path = directory / f"{i}.webp"
        path.write_bytes(b"image")
        files.append(path)
    return files


class Service:
    def __init__(self, config):
        self.media = self.ocr = self.transcriber = self

    async def extract_audio(self, path, output):
        if mode(0) == "silent":
            raise ExternalToolError("ffmpeg", details={"stderr": "does not contain any stream"})
        output.write_bytes(b"audio")

    async def transcribe(self, audio, output):
        assert not (audio.parent / "video.mp4").exists()
        return [SimpleNamespace(text="视频原话", start_ms=1000, end_ms=3000)]

    async def recognize(self, frames):
        return [
            SimpleNamespace(
                source_index=i,
                text="图片文字" if i == 1 else "水印",
                confidence=0.4 if i == 1 else 0.5,
            )
            for i, path in reversed(frames)
            if i != 2
        ]


def offline():
    from douyin_wiki import xhs_prepare
    from douyin_wiki.adapters import xiaohongshu_media

    stack = ExitStack()
    for module, name, value in (
        (xiaohongshu_browser, "open_browser", open_browser),
        (xhs_mcp, "refresh_xhs", fake_refresh),
        (xiaohongshu_media, "download_images", images),
        (xiaohongshu_media, "download_video", video),
        (xhs_prepare, "DouyinWikiService", Service),
        (xhs_prepare, "sleep", lambda seconds: None),
    ):
        stack.enter_context(patch.object(module, name, value))
    return stack


def open_browser(config, state, *, headless):
    name = scenario()["scenario"]
    if name == "start_failed":
        raise OSError("SYNTHETIC_COOKIE")
    browser = Browser(state)
    browser.open_note = lambda url: detail(browser, url)
    browser.events["first"] = [collection(1), collection(2)]
    browser.events["scroll"] = []
    if name in ("complete", "write_failed"):
        browser.events["first"].append(collection(3, False))
    elif name == "verification":
        browser.events["scroll"] = [http(461)]
    elif name == "early_verification":
        browser.events["explore"].append(http(461))
    elif name == "expired":
        browser.events["scroll"] = [snapshot(url="https://example.invalid/website-login/")]
    elif name == "account_changed":
        browser.events["scroll"] = [snapshot(OTHER)]
    elif name == "page_unconfirmed":
        browser.events["first"] = []
    elif name == "browser_error":
        browser.scroll = Mock(side_effect=OSError("SYNTHETIC_TOKEN"))
    elif name == "timeout":
        browser.scroll = lambda: browser.sleep(1801)
    elif name not in ("stalled", "limit", "account_mismatch"):
        raise ValueError("未知场景")
    return browser


def fake_refresh(root, *args, **kwargs):
    name = scenario()["scenario"]
    now = time.time() - (172800 if "expired_link" in notes() else 0)

    def sleep(seconds):
        nonlocal now
        now += seconds

    factory = kwargs["browser_factory"]

    def create():
        browser = factory()
        browser.sleep = sleep
        return browser

    kwargs.update(
        browser_factory=create,
        api_hosts=frozenset({HOST}),
        sleep=sleep,
        clock=lambda: now,
        limit=2 if name == "limit" else 100,
    )
    with ExitStack() as stack:
        if name == "busy":
            stack.enter_context(xhs_refresh.operation_lock(root))
        elif name == "account_mismatch":
            stack.enter_context(patch.object(xhs_refresh, "binding_matches", return_value=False))
        elif name == "write_failed":
            stack.enter_context(
                patch.object(xhs_refresh, "write_xhs_checklist", side_effect=OSError)
            )
        return xhs_refresh.refresh_xhs(root, *args, **kwargs)


def seed_checked(app, checked):
    """预置已勾选行；任务行必须放在清点分组下，否则清单合并会拒绝改写。"""
    path = app.batches.vault / XIAOHONGSHU.checklist
    app.batches.verify_path(path)
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(
        f"- [x] 示例 [▶](<https://example.invalid/{key(i)}>) ^xhs{key(i)}\n" for i in range(checked)
    )
    with path.open("x", encoding="utf-8") as handle:
        handle.write(f"# {XIAOHONGSHU.title}\n\n## 2000-01-01 清点（{checked} 条）\n{rows}")


def main():
    if os.environ.get("DOUYIN_SEDIMENT_ALLOWED_TARGET"):
        raise ValueError("请使用独立的测试 Vault")
    get_runtime = sediment_mcp._runtime

    def runtime():
        app = get_runtime()
        checked = scenario().get("checked", 0)
        if checked and not app.upgrade_error:
            seed_checked(app, checked)
        return app

    sediment_mcp._runtime = runtime
    xhs_profile.profile_ready = lambda path: scenario()["scenario"] != "not_logged_in"
    with offline():
        sediment_mcp.mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
