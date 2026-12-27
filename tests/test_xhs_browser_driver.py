import asyncio
import gc
import json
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
    await offline_page.set_content("<div>Favorites</div><div>Notes</div>")
    for tab, subtab in (("fav", "note"), ("posted", "note"), ("fav", "album"), (None, "note")):
        user = {
            "activeTab": {"_value": {"query": tab}},
            "activeSubTab": {"query": subtab},
            "currentPageUserId": {"_value": "a" * 24},
        }
        await offline_page.evaluate("user => window.__INITIAL_STATE__ = {user}", user)
        snap = await offline_page.evaluate(browser._SNAPSHOT)
        assert (snap["active_tab"], snap["active_subtab"]) == (tab, subtab)
        assert snap["current_page_user_id"] == "a" * 24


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


async def test_old_page_cannot_supply_first_page(offline_page):
    from douyin_wiki.adapters import xiaohongshu_favorites as fav

    page = offline_page
    user = "a" * 24
    target = fav.favorites_url(user)
    old = "https://www.rednote.com/explore"
    api = f"https://webapi.rednote.com/api/sns/web/v2/note/collect/page?user_id={user}"
    driver = browser.XhsBrowser()
    driver._page = page
    page.on("request", driver._request)
    page.on("response", driver._response)
    page.on("framenavigated", driver._frame)

    async def serve(route):
        if route.request.url == old:
            return await route.fulfill(body="<main>old</main>", content_type="text/html")
        if route.request.url == target:
            await asyncio.sleep(0.4)
            user_state = {
                "userInfo": {"userId": user}, "currentPageUserId": user,
                "activeTab": {"query": "fav", "index": 0}, "activeSubTab": {"query": "note"},
                "notes": [[{"noteId": "b" * 24, "ssrRendered": True}]],
                "noteQueries": [{"cursor": "", "hasMore": False}],
            }
            data = json.dumps({"user": user_state})
            return await route.fulfill(
                body=f"<script>window.__INITIAL_STATE__={data}</script>", content_type="text/html"
            )
        if route.request.url.endswith(api):
            return await route.fulfill(
                headers={"Access-Control-Allow-Origin": "*"},
                json={"success": True, "data": {"notes": [], "cursor": "", "has_more": False}}
            )
        await route.abort()

    try:
        await page.context.route("**/*", serve)
        await driver._navigate(old)
        await page.evaluate("""([url, api]) => setTimeout(() => {
            history.pushState({}, '', url);
            fetch(api);
        }, 80)""", [target, api])
        navigation = await driver._navigate(target)
        await driver._settle()
        pages = [
            fav.read_collect_page(event, user_id=user, navigation=navigation,
                                  api_hosts=frozenset({"webapi.rednote.com"}))
            for event in driver._take() if isinstance(event, fav.ObservedResponse)
        ]
        assert [len(p.notes) for p in pages if isinstance(p, fav.CollectPage)] == [1]
    finally:
        driver.close()


def test_open_note_response_and_blank_failure():
    from unittest.mock import AsyncMock, Mock

    driver = browser.XhsBrowser()
    url = "https://www.rednote.com/explore/" + "b" * 24 + "?xsec_token=SYNTHETIC_TOKEN"
    response = Mock(status=410, url=url, text=AsyncMock(return_value="SYNTHETIC_SIG"))
    driver._page = Mock(goto=AsyncMock(side_effect=[None, response, None, response, OSError()]))
    try:
        page = driver.open_note(url)
        assert (page.status, page.final_url, page.html) == (410, url, "SYNTHETIC_SIG")
        assert "SYNTHETIC" not in repr(page)
        response.text.side_effect = OSError()
        assert driver.open_note(url).html == ""
        with pytest.raises(OSError):
            driver.navigate(url)
        assert driver._navigation == 2 and driver._target_url is None and driver._active == 0
    finally:
        driver.close()


def test_open_note_navigation_error_hides_url():
    from unittest.mock import AsyncMock, Mock

    driver = browser.XhsBrowser()
    url = "https://www.rednote.com/explore/" + "b" * 24 + "?xsec_token=SYNTHETIC_TOKEN"
    driver._page = Mock(goto=AsyncMock(side_effect=[None, RuntimeError(url)]))
    try:
        with pytest.raises(RuntimeError) as exc:
            driver.open_note(url)
        assert "SYNTHETIC" not in repr(exc.value)
    finally:
        driver.close()


async def test_note_text_is_not_a_verification_page(offline_page):
    async def seen(html):
        await offline_page.set_content(html)
        return (await offline_page.evaluate(browser._SNAPSHOT))["verification_visible"]

    text = "<p>遇到安全验证怎么办</p>"
    assert not await seen(f"<div id='noteContainer'>{text}</div>")
    assert not await seen(f"<section class='note-item'>{text}</section>")
    assert await seen(f"<main>{text}</main>")
    assert await seen("安全验证")
    assert await seen(f"<div id='noteContainer'>正文</div><div role='dialog'>{text}</div>")
    split = "安全<span>验证</span>"
    note = "<div id='noteContainer'>正文</div>"
    assert await seen(f"<p>{split}</p>")
    assert await seen(f"<main>{note}<div style='display:contents'><p>{split}</p></div></main>")
    assert not await seen(f"<div id='noteContainer'>{split}</div>")
    assert not await seen(f"<main>{note}<p style='display:none'>{split}</p></main>")
    assert not await seen(f"<main>{note}<p style='visibility:hidden'>{split}</p></main>")
    assert not await seen("<p>账号安全</p><p>验证码登录</p>")
    shown = f"<p style='visibility:visible'>{split}</p>"
    assert await seen(f"<div style='visibility:hidden'>{shown}</div>")
