"""仅用于独立测试 Vault 的离线联调。Codex 可从任意工作目录启动：

    uv run --directory "<仓库根目录>" --no-sync python -m tests.support.xhs_fake_mcp

将 <仓库根目录> 替换为绝对路径，环境变量 XHS_FAKE_SCENARIO_FILE 也用绝对路径。
按正常 MCP 配置 DOUYIN_WIKI_CONFIG、DOUYIN_SEDIMENT_STATE、
DOUYIN_SEDIMENT_PROTECTED_VAULTS 和独立的 DOUYIN_SEDIMENT_XHS_PROFILE。
场景文件示例 {"scenario":"verification"}。每次调用重新读取，暂停后可换成
{"scenario":"complete"} 再明确要求继续。首次调用前可加 "checked": 2，
仅在测试 Vault 小红书清单不存在时预置勾选行。切换独立用例请用新的测试状态目录。
"""

import json
import os
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from douyin_wiki import sediment_mcp, xhs_mcp, xhs_profile, xhs_refresh
from douyin_wiki.adapters import xiaohongshu_browser
from douyin_wiki.sediment_platforms import XIAOHONGSHU
from tests.test_xhs_refresh import HOST, OTHER, Browser, http, page, snapshot


def scenario():
    return json.loads(Path(os.environ["XHS_FAKE_SCENARIO_FILE"]).read_text())


def open_browser(config, state, *, headless):
    name = scenario()["scenario"]
    if name == "start_failed":
        raise OSError("SYNTHETIC_COOKIE")
    browser = Browser(state)
    browser.events["first"] = [page(), page(2)]
    browser.events["scroll"] = []
    if name in ("complete", "write_failed"):
        browser.events["first"].append(page(3, False))
    elif name == "verification":
        browser.events["scroll"] = [http(461)]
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
    now = 0.0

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
    rows = "".join(f"- [x] 示例 ^xhs{i:024x}\n" for i in range(checked))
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
    xiaohongshu_browser.open_browser = open_browser
    xhs_mcp.refresh_xhs = fake_refresh
    sediment_mcp.mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
