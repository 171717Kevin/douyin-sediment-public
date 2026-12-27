import asyncio
import json
import os
import shlex
import shutil
import sys
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from douyin_wiki import sediment_mcp as mcp
from douyin_wiki import xhs_profile, xhs_refresh
from douyin_wiki.adapters import xiaohongshu_browser
from douyin_wiki.sediment_platforms import XIAOHONGSHU
from douyin_wiki.xhs_inventory import StopReason as R
from douyin_wiki.xhs_refresh import RefreshResult, Status
from tests.test_xhs_refresh import HOST, Browser, http, page

PROBES = ("SYNTHETIC_TOKEN", "sign=SYNTHETIC_SIG", "SYNTHETIC_COOKIE")
TOOLS = ["refresh_xiaohongshu_favorites", "continue_xiaohongshu_refresh"]
VERIFY = (
    "小红书要求验证，清点已暂停，已读到的 2 条已保存。"
    "请先在手机 App 里确认账号状态，过一段时间再说「继续刷新小红书清单」。"
    "我不会自己重试。"
)
INTERNAL = (
    "小红书清点这次没有完成：工具内部出错（例如清单文件写不进去）。"
    "我不会自己重试，请稍后再让我试一次；反复出现的话，"
    "把这句话发给负责开发的 AI 排查。"
)
LIMIT = "小红书清单已更新，读到 2 条后按上限停下，后面的还没读。想继续就说「继续刷新小红书清单」。"
STALLED = (
    "小红书清单已更新，读到 2 条后页面连续几次没有加载出新内容，先停下了，"
    "后面的还没读。想继续就说「继续刷新小红书清单」。"
)
FAILED = (
    "小红书专用浏览器没能正常运行，这次什么都没读到，清单没有改动。"
    "请过一会儿再说「刷新小红书收藏清单」。我不会自己重试。"
)
RETAINED = (
    "小红书专用浏览器没能正常运行，清单没有改动，暂停仍然保留。"
    "请过一会儿再说「继续刷新小红书清单」。我不会自己重试。"
)
LOGGED_OUT = "还没登录小红书。请在终端运行小红书登录命令，用小红书 App 扫码，然后再叫我。"
LOGIN_AGAIN = "小红书登录已失效，暂停仍然保留。请重新扫码登录，然后说「继续刷新小红书清单」。"
CASES = [
    ("updated", None, None, ("小红书清单已更新：共 1 条，新增 1 条。去 Obsidian 的收件箱勾选吧。")),
    ("partial", R.LIMIT, "读到上限", LIMIT),
    ("partial", R.PAGE_CAP, "读到上限", LIMIT),
    ("partial", R.STALLED, "页面没加载出新内容", STALLED),
    ("partial", R.GAP, "页面没加载出新内容", STALLED),
    ("partial", R.CURSOR_LOOP, "页面没加载出新内容", STALLED),
    (
        "partial",
        R.TIMEOUT,
        "清点超时",
        (
            "小红书清单已更新，读到 2 条后本次清点时间到了，先停下了，后面的还没读。"
            "想继续就说「继续刷新小红书清单」。"
        ),
    ),
    (
        "browser_failed",
        R.BROWSER_ERROR,
        "专用浏览器中途出错",
        (
            "小红书清单已更新，读到 2 条后专用浏览器出错，先停下了，后面的还没读。"
            "想继续就说「继续刷新小红书清单」。"
        ),
    ),
    ("start_failed", None, None, FAILED),
    ("browser_failed", None, None, FAILED),
    ("not_logged_in", None, None, LOGGED_OUT),
    (
        "paused",
        R.EXPIRED,
        "小红书登录已失效",
        (
            "小红书登录已失效，可能是同一账号在别的网页登录了。"
            "已读到的 2 条都已保存。请重新扫码登录，然后说「继续刷新小红书清单」。"
        ),
    ),
    ("paused", R.VERIFICATION, "小红书要求安全验证", VERIFY),
    ("paused", R.PERMISSION, "小红书要求安全验证", VERIFY),
    ("paused", R.RATE_LIMIT, "小红书限制了访问频率", VERIFY),
    (
        "paused",
        R.ACCOUNT_CHANGED,
        "清点中途换了小红书账号",
        (
            "清点中途换了小红书账号，已暂停。换号前读到的 2 条已保存，"
            "换号之后的内容没有写入。请换回原来的账号登录，"
            "然后说「继续刷新小红书清单」。目前不支持换绑。"
        ),
    ),
    (
        "account_mismatch",
        None,
        None,
        (
            "现在登录的小红书账号和之前绑定的不是同一个，我没有改动清单。"
            "请换回原账号登录；如果要换账号，"
            "需要先另外处理（目前不支持换绑）。"
        ),
    ),
    (
        "page_unconfirmed",
        None,
        None,
        ("没能确认打开的是你本人的收藏页，可能是小红书网页改版了。清单保持原样，没有改动。"),
    ),
    ("busy", None, None, "小红书清点正在进行，请等这次结束。"),
]


@pytest.fixture
def configured(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (tmp_path / "protected").mkdir()
    config = tmp_path / "config.toml"
    config.write_text(f"vault_path = {json.dumps(str(vault))}\n")
    monkeypatch.setenv("DOUYIN_WIKI_CONFIG", str(config))
    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", str(tmp_path / "protected"))
    monkeypatch.setenv("DOUYIN_SEDIMENT_STATE", str(tmp_path / "state"))
    monkeypatch.setenv(mcp.INVENTORY_LIMIT_ENV, "100")
    monkeypatch.setattr(xhs_profile, "profile_ready", lambda path: True)
    monkeypatch.delenv("DOUYIN_SEDIMENT_ALLOWED_TARGET", raising=False)
    mcp._runtime.cache_clear()
    yield
    mcp._runtime.cache_clear()


@pytest.fixture
def runtime(configured):
    return mcp._runtime()


def check(result, status, message, reason=None):
    types = dict(
        status=str,
        total=int,
        new=int,
        read=int,
        complete=bool,
        can_continue=bool,
        message=str,
        stop_reason=type(reason),
    )
    assert {k: type(v) for k, v in result.items()} == types
    assert (result["status"], result["stop_reason"], result["message"]) == (status, reason, message)


@pytest.mark.parametrize("status,stop,reason,message", CASES)
def test_messages(runtime, monkeypatch, status, stop, reason, message):
    from douyin_wiki import xhs_mcp

    path = runtime.batches.vault / XIAOHONGSHU.checklist
    path.parent.mkdir(parents=True)
    path.write_text("- [ ] 示例 ^xhs" + "a" * 24)
    paused = status == "paused"
    fake = RefreshResult(
        Status(status),
        2,
        1,
        status == "updated",
        stop if paused else None,
        bool(stop),
        stop=None if paused else stop,
    )
    monkeypatch.setattr(xhs_mcp, "refresh_xhs", lambda *a, **kw: fake)
    result = xhs_mcp.refresh(runtime, resume=False)
    expected = "partial" if stop == R.BROWSER_ERROR else status.replace("start_", "browser_")
    check(result, expected, message, reason)
    assert (result["total"], result["new"], result["read"]) == (1, 1, 2)
    assert result["complete"] == fake.complete and result["can_continue"] == fake.can_continue


@pytest.mark.parametrize("already", [False, True])
@pytest.mark.parametrize(
    "stop,reason,message",
    [
        (
            R.EXPIRED,
            "小红书登录已失效",
            (
                "小红书登录已失效，可能是同一账号在别的网页登录了。请重新扫码登录，"
                "然后说「继续刷新小红书清单」。"
            ),
        ),
        (
            R.VERIFICATION,
            "小红书要求安全验证",
            (
                "小红书要求验证，清点已暂停。请先在手机 App 里确认账号状态，"
                "过一段时间再说「继续刷新小红书清单」。我不会自己重试。"
            ),
        ),
        (
            R.ACCOUNT_CHANGED,
            "清点中途换了小红书账号",
            (
                "清点中途换了小红书账号，已暂停。请换回原来的账号登录，"
                "然后说「继续刷新小红书清单」。目前不支持换绑。"
            ),
        ),
    ],
)
def test_no_saved_clause(runtime, monkeypatch, already, stop, reason, message):
    from douyin_wiki import xhs_mcp

    fake = RefreshResult(
        Status.PAUSED, pause_reason=stop, can_continue=True, already_paused=already
    )
    monkeypatch.setattr(xhs_mcp, "refresh_xhs", lambda *a, **kw: fake)
    check(
        xhs_mcp.refresh(runtime, resume=False),
        "paused",
        ("小红书清点仍在暂停。" if already else "") + message,
        reason,
    )


@pytest.mark.parametrize(
    "status", [Status.START_FAILED, Status.BROWSER_FAILED, Status.NOT_LOGGED_IN]
)
def test_retained(runtime, monkeypatch, status):
    from douyin_wiki import xhs_mcp

    fake = RefreshResult(status, can_continue=True)
    monkeypatch.setattr(xhs_mcp, "refresh_xhs", lambda *a, **kw: fake)
    result = xhs_mcp.refresh(runtime, resume=True)
    if status == Status.NOT_LOGGED_IN:
        check(result, "not_logged_in", LOGIN_AGAIN)
    else:
        check(result, "browser_failed", RETAINED)
    assert result["can_continue"]


@pytest.mark.parametrize("invalid", [True, False])
def test_logout(runtime, monkeypatch, invalid):
    from douyin_wiki import xhs_mcp

    if invalid:
        monkeypatch.delenv(XIAOHONGSHU.profile_env)
    monkeypatch.setattr(xhs_profile, "profile_ready", lambda path: False)
    factory = Mock()
    check(
        xhs_mcp.refresh(runtime, resume=False, browser_factory=factory), "not_logged_in", LOGGED_OUT
    )
    factory.assert_not_called()


@pytest.mark.parametrize("tool", TOOLS)
async def test_thread_and_upgrade(runtime, monkeypatch, tool):
    calls = []

    def fail(*args, **kwargs):
        calls.append((threading.get_ident(), kwargs["headless"]))
        raise OSError(" ".join(PROBES))

    monkeypatch.setattr(xiaohongshu_browser, "open_browser", fail)
    runtime.upgrade_notice = "升级完成"
    invoke = getattr(mcp, tool)
    result = await invoke()
    assert result.pop("upgrade_notice") == "升级完成"
    assert result.pop("upgrade_next_step") == "先把 upgrade_notice 原样转告用户，再转告其他内容。"
    check(result, "browser_failed", FAILED)
    assert len(calls) == 1 and calls[0][0] != threading.get_ident() and calls[0][1] is True
    runtime.upgrade_error = "升级失败"
    assert await invoke() == {"status": "upgrade_failed", "message": "升级失败"}
    assert len(calls) == 1


@pytest.mark.parametrize("fault", ["write", "db", "limit", "pause"])
async def test_errors(runtime, monkeypatch, caplog, fault):
    from douyin_wiki import xhs_mcp

    browser = Browser(runtime.root)
    browser.profile = replace(
        browser.profile, final_url=browser.profile.final_url + "&xsec_token=" + PROBES[0]
    )
    browser.events["first"] = [page(), page(2)]
    browser.events["scroll"] = [http(461)]
    monkeypatch.setattr(xiaohongshu_browser, "open_browser", lambda *a, **kw: browser)

    def run(*args, **kwargs):
        kwargs.update(api_hosts=frozenset({HOST}), sleep=browser.sleep, clock=lambda: browser.now)
        return xhs_refresh.refresh_xhs(*args, **kwargs)

    monkeypatch.setattr(xhs_mcp, "refresh_xhs", run)
    if fault == "db":
        (runtime.root / "xiaohongshu" / "xhs-state.sqlite3").mkdir()
    elif fault == "limit":
        monkeypatch.setenv(mcp.INVENTORY_LIMIT_ENV, "2001")
    elif fault == "write":
        monkeypatch.setattr(
            xhs_refresh, "write_xhs_checklist", Mock(side_effect=OSError(" ".join(PROBES)))
        )
    result = await mcp.refresh_xiaohongshu_favorites()
    if fault == "pause":
        check(result, "paused", VERIFY, "小红书要求安全验证")
        assert result["read"] == result["total"] == result["new"] == 2
        monkeypatch.setattr(xhs_profile, "profile_ready", lambda path: False)
        again = await mcp.continue_xiaohongshu_refresh()
        check(again, "not_logged_in", LOGIN_AGAIN)
        assert again["can_continue"] and again["total"] == 2
        checklist = (runtime.batches.vault / XIAOHONGSHU.checklist).read_text()
        assert all(p not in checklist + str(again) for p in PROBES)
    else:
        check(result, "internal_error", INTERNAL)
        assert result["can_continue"] == (fault == "write")
        assert result["total"] == result["read"] == result["new"] == 0
    assert all(p not in str(result) + caplog.text for p in PROBES)


@pytest.mark.parametrize("outside", [False, True])
async def test_stdio(runtime, tmp_path, outside):
    scenario = tmp_path / "scenario.json"
    scenario.write_text('{"scenario":"verification"}')
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in {
            "DOUYIN_WIKI_CONFIG",
            "DOUYIN_WIKI_BROWSER_PROFILE",
            XIAOHONGSHU.profile_env,
            "DOUYIN_SEDIMENT_STATE",
            "DOUYIN_SEDIMENT_PROTECTED_VAULTS",
            mcp.INVENTORY_LIMIT_ENV,
        }
    }
    env["XHS_FAKE_SCENARIO_FILE"] = str(scenario)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "tests.support.xhs_fake_mcp"], env=env
    )
    if outside:
        from tests.support import xhs_fake_mcp

        root = Path(mcp.__file__).resolve().parents[2]
        assert not tmp_path.resolve().is_relative_to(root)
        command = xhs_fake_mcp.__doc__.split("uv run ", 1)[1].splitlines()[0]
        args = [str(root) if arg == "<仓库根目录>" else arg for arg in shlex.split(command)]
        env["UV_OFFLINE"] = "1"
        params = StdioServerParameters(
            command=shutil.which("uv"), args=["run", *args], env=env, cwd=tmp_path
        )
    async with (
        asyncio.timeout(30),
        stdio_client(params) as streams,
        ClientSession(*streams) as client,
    ):
        await client.initialize()
        result = await client.call_tool(TOOLS[0], {})
        assert not result.is_error
        check(json.loads(result.content[0].text), "paused", VERIFY, "小红书要求安全验证")
        scenario.write_text('{"scenario":"complete"}')
        result = await client.call_tool(TOOLS[1], {})
        check(
            json.loads(result.content[0].text),
            "updated",
            ("小红书清单已更新：共 3 条，新增 1 条。去 Obsidian 的收件箱勾选吧。"),
        )


@pytest.mark.parametrize(
    "name,status,reason",
    [
        ("complete", "updated", None),
        ("limit", "partial", "读到上限"),
        ("stalled", "partial", "页面没加载出新内容"),
        ("timeout", "partial", "清点超时"),
        ("verification", "paused", "小红书要求安全验证"),
        ("expired", "paused", "小红书登录已失效"),
        ("account_changed", "paused", "清点中途换了小红书账号"),
        ("not_logged_in", "not_logged_in", None),
        ("account_mismatch", "account_mismatch", None),
        ("page_unconfirmed", "page_unconfirmed", None),
        ("start_failed", "browser_failed", None),
        ("browser_error", "partial", "专用浏览器中途出错"),
        ("busy", "busy", None),
        ("write_failed", "internal_error", None),
    ],
)
async def test_scenarios(runtime, tmp_path, monkeypatch, name, status, reason):
    from douyin_wiki import xhs_mcp
    from tests.support import xhs_fake_mcp as service

    file = tmp_path / "scenario.json"
    file.write_text(json.dumps({"scenario": name}))
    monkeypatch.setenv("XHS_FAKE_SCENARIO_FILE", str(file))
    monkeypatch.setattr(xhs_mcp, "refresh_xhs", service.fake_refresh)
    monkeypatch.setattr(xhs_profile, "profile_ready", lambda path: name != "not_logged_in")
    monkeypatch.setattr(xiaohongshu_browser, "open_browser", service.open_browser)
    result = await mcp.refresh_xiaohongshu_favorites()
    assert (result["status"], result["stop_reason"]) == (status, reason), result
    if status == "paused":
        assert result["read"] == 2
        again = await mcp.refresh_xiaohongshu_favorites()
        assert again["message"].startswith("小红书清点仍在暂停。")
        assert again["read"] == 0


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("fault", ["config", "thread", "notice"])
async def test_public_failure(configured, monkeypatch, caplog, tool, fault):
    from douyin_wiki import sediment_mcp_upgrade

    fail = Mock(side_effect=RuntimeError(" ".join(PROBES)))
    if fault == "config":
        monkeypatch.setattr(mcp, "load_config", fail)
    elif fault == "thread":
        monkeypatch.setattr(asyncio, "to_thread", fail)
    else:
        monkeypatch.setattr(xhs_profile, "profile_ready", lambda path: False)
        monkeypatch.setattr(sediment_mcp_upgrade, "take_notice", fail)
    result = await getattr(mcp, tool)()
    fail.assert_called_once()
    check(result, "internal_error", INTERNAL)
    assert result["read"] == result["total"] == result["new"] == 0
    assert not result["complete"] and not result["can_continue"]
    assert caplog.messages == ["RuntimeError"]
    assert all(probe not in str(result) + caplog.text for probe in PROBES)


def test_start_failure_is_never_partial(runtime, monkeypatch):
    from douyin_wiki import xhs_mcp

    fake = RefreshResult(Status.START_FAILED, stop=R.BROWSER_ERROR)
    monkeypatch.setattr(xhs_mcp, "refresh_xhs", lambda *a, **kw: fake)
    check(xhs_mcp.refresh(runtime, resume=False), "browser_failed", FAILED, "专用浏览器中途出错")


def test_mcp_module_size():
    assert len(Path(mcp.__file__).read_text().splitlines()) <= 500


def test_fake_seed_survives_refresh(tmp_path):
    from datetime import datetime
    from types import SimpleNamespace

    from douyin_wiki.xhs_checklist import UpdateKind, XhsChecklistUpdate, write_xhs_checklist
    from tests.support.xhs_fake_mcp import seed_checked

    app = SimpleNamespace(batches=SimpleNamespace(vault=tmp_path, verify_path=lambda path: None))
    seed_checked(app, 2)
    path = tmp_path / XIAOHONGSHU.checklist
    update = XhsChecklistUpdate(UpdateKind.COMPLETE, [], 0)
    write_xhs_checklist(path, update, datetime(2000, 1, 2).astimezone(), lock_path=tmp_path / "l")
    from douyin_wiki.inbox import parse_selection

    assert len(parse_selection(path.read_text(), platform=XIAOHONGSHU)) == 2
