import json
import time
from contextlib import closing
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from douyin_wiki.adapters import xiaohongshu_browser as driver
from douyin_wiki.adapters import xiaohongshu_favorites as fav
from tests.test_xhs_browser import COLLECT, setup  # noqa: F401
from tests.test_xhs_browser_driver import offline_page  # noqa: F401
from tests.test_xhs_refresh import EXPLORE, OTHER, TOKEN, USER, Browser, R, Status, page, snapshot

URL = fav.favorites_url(USER)
TITLE = 'a ":undefined," b \\ ":undefined, new Set([]) new Map()'
CURSOR = "SYNTHETIC_CURSOR"


def state():
    card = {"noteId": f"{1:024x}", "displayTitle": TITLE, "xsecToken": TOKEN}
    return {
        "userInfo": {"userId": USER},
        "currentPageUserId": USER,
        "activeTab": {"query": "fav", "index": 1},
        "activeSubTab": {"query": "note"},
        "notes": [
            [],
            [
                {"ssrRendered": True, "noteCard": card},
                {"ssrRendered": False, "noteCard": card | {"noteId": f"{3:024x}"}},
            ],
        ],
        "noteQueries": [{}, {"cursor": CURSOR, "hasMore": True}],
    }


def html(user):
    data = json.dumps({"user": user, "unused": None}).replace(
        '"unused": null',
        '"unused":undefined,"a":new Set([]),"b":new Map([["k",new Set(["x)"])]]),"c":new Map()',
    )
    return f'<script nonce="x">window.__INITIAL_STATE__ = {data};</script>'


@pytest.mark.parametrize(
    "change",
    [
        {"active_tab": "posted"},
        {"active_subtab": "album"},
        {"guest": True},
        {"current_page_user_id": OTHER},
        {"current_page_user_id": None},
    ],
)
def test_owner(change):
    snap = snapshot(url=URL)
    assert fav.on_own_favorites(snap, USER)
    assert not fav.on_own_favorites(replace(snap, **change), USER)


@pytest.mark.parametrize(
    "change",
    [
        {"loggedIn": False},
        {"userInfo": {"guest": True, "userId": USER}},
        {"userInfo": {"userId": OTHER}},
        {"currentPageUserId": OTHER},
        {"activeTab": {"query": "posted", "index": 1}},
        {"activeSubTab": {"query": "album"}},
        {"activeTab": {"query": "fav", "index": -1}},
        {"notes": [[], {}]},
        *[
            {"noteQueries": [{}, {"cursor": c, "hasMore": m}]}
            for c, m in [
                ("", True),
                (1, False),
                ("x", 1),
            ]
        ],
    ],
)
def test_invalid_state(change):
    assert fav.read_first_page(html(state() | change), USER) is fav.Rejection.DATA


def document(user):
    return fav.ObservedResponse(
        URL, "GET", "document", True, 2, 200, fav.read_first_page(html(user), USER)
    )


def test_document_then_api(tmp_path, caplog):
    browser = Browser(tmp_path)
    first = document({k: {"_value": v} for k, v in state().items()})
    assert first.body.notes[0].title == TITLE
    assert first.body.notes[0].xsec_token == TOKEN
    second = replace(page(2, False), url=page(2).url.replace("cursor=1", "cursor=" + CURSOR))
    browser.events["first"] = [first, second]
    result = browser.run()
    assert result.complete and result.read == 2 and browser.scrolls == 0
    text = browser.path.read_text()
    assert text.index(f"{1:024x}") < text.index(f"{2:024x}")
    output = repr((first, first.body, second, browser.profile, result)) + caplog.text + text
    for secret in (TOKEN, USER, CURSOR, "<script", "__INITIAL_STATE__"):
        assert secret not in output


@pytest.mark.parametrize("empty", [True, False])
def test_single_page(tmp_path, empty):
    user = state()
    user["noteQueries"][1] = {"cursor": "", "hasMore": False}
    if empty:
        user["notes"][1] = []
    browser = Browser(tmp_path)
    browser.events["first"] = [document(user)] + ([page(1, False)] if empty else [])
    result = browser.run()
    assert result.read == 1 and result.complete and not browser.scrolls


@pytest.mark.parametrize("mode", ["bad", "later", "reversed"])
def test_no_first_page(tmp_path, mode):
    browser = Browser(tmp_path)
    browser.events["first"] = {
        "bad": [fav.ObservedResponse(URL, "GET", "document", True, 2, 200, fav.Rejection.DATA)],
        "later": [page(2, False)],
        "reversed": [page(2, False), page()],
    }[mode]
    assert browser.run().status is Status.PAGE_UNCONFIRMED
    assert sum(browser.waits) == pytest.approx(15.8)
    assert not browser.rows("xhs_binding") and not browser.rows("xhs_notes")
    assert "页面结构可能已变化" in browser.path.read_text()


@pytest.mark.parametrize("stage", ["explore", "favorites"])
@pytest.mark.parametrize("path", ["captcha", "captcha/check"])
def test_captcha(tmp_path, stage, path):
    browser = Browser(tmp_path)
    url = "https://www.rednote.com/website-login/" + path
    browser.events[stage] = [replace(snapshot(None, url), login_modal_visible=True)]
    assert browser.run().pause_reason is R.VERIFICATION
    assert browser.pause().reason is R.VERIFICATION
    assert (browser.pause().account_key is None) == (stage == "explore")


def test_document_filter_and_queue(setup):  # noqa: F811
    frame = setup.page.main_frame
    popup = Mock()
    popup.main_frame.page = popup
    denied = []
    original = setup.page.goto

    def emit(url, source=frame, status=200, method="GET"):
        req = Mock(frame=source, method=method, resource_type="document")
        setup.listeners["request"](req)
        response = Mock(
            request=req,
            status=status,
            url=url,
            text=AsyncMock(return_value=html(state())),
            json=AsyncMock(),
        )
        setup.listeners["response"](response)
        return response

    async def goto(url, **kwargs):
        if url == "about:blank":
            return await original(url, **kwargs)
        denied.extend(
            [
                emit(EXPLORE),
                emit(fav.favorites_url(OTHER)),
                emit(URL.replace("fav", "posted")),
                emit(URL.partition("?")[0]),
                emit(URL.replace("&subTab=note", "")),
                emit(URL, Mock(page=setup.page)),
                emit(URL, popup.main_frame),
                emit(URL, status=302),
                emit(URL, method="POST"),
                emit("https://api.invalid" + COLLECT),
                emit(URL.replace("www.", "other.")),
            ]
        )
        accepted.append(emit(url))
        await original(url, **kwargs)

    accepted = []
    setup.page.goto = goto
    with closing(setup.open()) as browser:
        navigation = browser.navigate(URL)
        events = browser.drain()
    for response in denied:
        response.text.assert_not_called()
        response.json.assert_not_called()
    accepted[0].text.assert_awaited_once()
    event = events[-2]
    assert event.navigation == navigation and isinstance(event.body, fav.CollectPage)
    assert isinstance(events[-1], fav.PageSnapshot)


@pytest.mark.parametrize("label", ["登录", "登錄", "Log in", "Login"])
async def test_dom_login(offline_page, label):  # noqa: F811
    await offline_page.set_content(f"<button> {label} </button>")
    snap = await offline_page.evaluate(driver._SNAPSHOT)
    assert snap["login_button_visible"] is (label != "Login")


def test_empty_document_waits_for_api(tmp_path):
    browser = Browser(tmp_path)
    browser.events["first"] = [document(state() | {"notes": [[], []]})]
    assert browser.run().status is Status.PAGE_UNCONFIRMED
    assert "确认不了这是本人的收藏页" in browser.path.read_text()
    assert not browser.rows("xhs_binding")


def test_malformed_document_and_later_page(tmp_path):
    browser = Browser(tmp_path)
    browser.events["first"] = [document(state() | {"noteQueries": []}), page(2, False)]
    assert browser.run().status is Status.PAGE_UNCONFIRMED
    assert not browser.rows("xhs_notes") and not browser.rows("xhs_binding")


def test_stale_document(setup):  # noqa: F811
    request = Mock(frame=setup.page.main_frame, method="GET", resource_type="document")
    response = Mock(request=request, url=URL, text=AsyncMock(), json=AsyncMock(), status=200)

    async def emit(key, value):
        setup.listeners[key](value)

    with closing(setup.open()) as browser:
        browser.navigate(URL)
        browser._call(emit("request", request))
        browser.navigate(URL)
        browser._call(emit("response", response))
        browser.drain()
    response.text.assert_not_called()
    response.json.assert_not_called()


def test_other_login_path(tmp_path):
    browser = Browser(tmp_path)
    browser.events["favorites"] = [snapshot(url="https://www.rednote.com/website-login/captchaX")]
    assert browser.run().pause_reason is R.EXPIRED


@pytest.mark.parametrize("tail", ["", "\\"])
def test_unclosed_string_is_rejected_quickly(tail):
    broken = '<script>window.__INITIAL_STATE__={"a":"' + '\\"' * 20_000 + tail + "}</script>"
    started = time.perf_counter()
    assert fav.read_first_page(broken, USER) is fav.Rejection.DATA
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize("mode", ["late", "redirected", "left"])
def test_old_page_address_change_during_navigation(setup, mode):  # noqa: F811
    frame = setup.page.main_frame

    def move(url):
        frame.url = url
        setup.listeners["framenavigated"](frame)

    def respond(url, kind, **kwargs):
        request = Mock(frame=frame, method="GET", resource_type=kind)
        setup.listeners["request"](request)
        response = Mock(request=request, url=url, status=200, **kwargs)
        setup.listeners["response"](response)

    api = "https://api.invalid" + COLLECT + "?user_id=" + USER

    async def goto(url, **kwargs):
        if url == "about:blank":
            return move(url)
        move("https://www.rednote.com/")  # 旧页面的脚本在新页面就位前改了自己的地址
        respond(api, "xhr", json=AsyncMock(return_value={}))
        if mode == "redirected":
            return
        respond(url, "document", text=AsyncMock(return_value=html(state())))
        move(url)
        if mode == "left":
            move(EXPLORE)
            move(url)

    async def after():
        if mode == "redirected":
            move(URL)
        respond(api, "xhr", json=AsyncMock(return_value={}))

    setup.page.goto = goto
    with closing(setup.open()) as browser:
        navigation = browser.navigate(URL)
        browser._call(after())
        events = [e for e in browser.drain() if isinstance(e, fav.ObservedResponse)]
    # 旧页面发出的请求始终不算；离开过目标页或被带去别处后也不再算。
    assert events[0].navigation == 0
    assert events[-1].navigation == (navigation if mode == "late" else 0)
    if mode != "redirected":
        assert isinstance(events[1].body, fav.CollectPage)
