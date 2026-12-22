import asyncio
import gc
import logging

import pytest
from playwright.async_api import async_playwright as real_driver

from douyin_wiki import xhs_profile
from douyin_wiki.adapters import xiaohongshu_browser as browser
from tests.test_xhs_browser import setup  # noqa: F401  复用同一套假浏览器夹具


def test_real_driver_start_failure_keeps_error_and_logs(setup, monkeypatch, caplog, capfd):  # noqa: F811
    async def refuse(*args, **kwargs):
        raise OSError("SYNTHETIC_TOKEN")

    monkeypatch.setattr(browser, "async_playwright", real_driver)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(OSError):
        setup.open()
    gc.collect()
    setup.network_exit.assert_awaited_once()
    setup.launch.assert_not_called()
    output = capfd.readouterr()
    assert "SYNTHETIC_TOKEN" not in caplog.text + output.out + output.err
    with xhs_profile.profile_lock(setup.path, blocking=False):
        pass


@pytest.fixture
async def offline_page():
    async with real_driver() as playwright:
        chromium = await playwright.chromium.launch(headless=True)
        try:
            context = await chromium.new_context(offline=True)
            await context.route("**/*", lambda route: route.abort())
            yield await context.new_page()
        finally:
            await chromium.close()


async def test_rednote_user_info(offline_page):
    user = {"userId": "a" * 24}
    await offline_page.set_content("<main></main>")
    expected = {"user": {"userInfo": user}}
    for info, state in (
        (user, expected),
        ({"_value": user}, expected),
        (None, None),
        ({}, None),
        ({"userId": ""}, None),
        ({"_value": {"userId": " "}}, None),
        ({"userId": 42}, None),
    ):
        await offline_page.evaluate(
            "info => window.__INITIAL_STATE__ = {user: {userInfo: info}}", info
        )
        assert (await offline_page.evaluate(browser._SNAPSHOT))["initial_state"] == state


async def test_rednote_guest_is_not_an_account(offline_page):
    await offline_page.set_content("<main></main>")
    info = {"userId": "a" * 24}
    expected = {"user": {"userInfo": info}}
    for user, state in (
        ({"loggedIn": True, "userInfo": info | {"guest": False}}, expected),
        ({"loggedIn": {"_value": True}, "userInfo": {"_value": info}}, expected),
        ({"loggedIn": False, "userInfo": info}, None),
        ({"loggedIn": {"_value": False}, "userInfo": {"_value": info}}, None),
        ({"userInfo": info | {"guest": True}}, None),
        ({"loggedIn": True, "userInfo": {"_value": info | {"guest": True}}}, None),
    ):
        await offline_page.evaluate("user => window.__INITIAL_STATE__ = {user}", user)
        snap = await offline_page.evaluate(browser._SNAPSHOT)
        assert snap["initial_state"] == state
        assert snap["guest"] is (state is None)


async def test_rednote_active_tabs(offline_page):
    await offline_page.set_content("""
        <div class="reds-tabs-list"><div class="reds-tab-item active"></div></div>
        <div class="reds-sticky-box user-page-sticky"><div class="reds-sticky">
          <div class="reds-tabs-list">
            <div hidden class="reds-tab-item active sub-tab-list">发布</div>
            <div id="main" class="reds-tab-item active sub-tab-list">收藏</div>
          </div>
        </div></div>
        <div class="tab-content-item"><div class="sub-tab-list"><div class="reds-tabs-list">
          <div style="visibility:hidden" class="reds-tab-item active">专辑・3</div>
          <div id="sub" class="reds-tab-item active">笔记・12</div>
        </div></div></div>
    """)
    snap = await offline_page.evaluate(browser._SNAPSHOT)
    assert (snap["active_tab"], snap["active_subtab"]) == ("收藏", "笔记")
    for label in ("专辑・3", "笔记本・3", "笔记・1万", "笔记・1,234", "笔记・", ""):
        await offline_page.eval_on_selector("#sub", "(el, s) => el.textContent = s", label)
        snap = await offline_page.evaluate(browser._SNAPSHOT)
        assert snap["active_tab"] == "收藏" and snap["active_subtab"] != "笔记"
    await offline_page.eval_on_selector("#main", "el => el.hidden = true")
    await offline_page.eval_on_selector("#sub", "el => el.textContent = '笔记'")
    snap = await offline_page.evaluate(browser._SNAPSHOT)
    assert snap["active_tab"] is None and snap["active_subtab"] == "笔记"


@pytest.mark.parametrize("variant", ["xhs-third-party-modal", "xhs-adaptive-login-modal"])
async def test_rednote_login_modal(offline_page, variant):
    await offline_page.set_content(f"""
        <div id="modal" class="reds-modal reds-modal-open {variant} xhs-login-modal">登录</div>
    """)

    async def seen():
        return (await offline_page.evaluate(browser._SNAPSHOT))["login_modal_visible"]

    assert await seen()
    await offline_page.eval_on_selector("#modal", "el => el.style.display = 'none'")
    assert not await seen()
    await offline_page.eval_on_selector(
        "#modal", "el => { el.style.display = ''; el.classList.remove('reds-modal-open'); }"
    )
    assert not await seen()
    await offline_page.eval_on_selector(
        "#modal", "el => el.className = 'reds-modal reds-modal-open'"
    )
    assert not await seen()
