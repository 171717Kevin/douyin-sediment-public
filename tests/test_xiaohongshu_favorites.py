import hashlib
from dataclasses import asdict, replace

import pytest

from douyin_wiki.adapters import xiaohongshu_favorites
from douyin_wiki.adapters.xiaohongshu_favorites import (
    CollectPage,
    ObservedResponse,
    PageSnapshot,
    Rejection,
    XhsNote,
    account_key,
    favorites_url,
    logged_in,
    on_own_favorites,
    own_user_id,
    read_collect_page,
    to_checklist_item,
)
from douyin_wiki.inbox_render import ChecklistItem
from douyin_wiki.sediment_platforms import XIAOHONGSHU
from douyin_wiki.xhs_checklist import _render_line

USER = "a" * 24
OTHER = "b" * 24
NOTE = "c" * 24
TOKEN = "SYNTHETIC_TOKEN"
PROFILE = f"https://www.rednote.com/user/profile/{USER}"
SNAP = PageSnapshot(
    PROFILE + "?tab=fav&subTab=note",
    {"user": {"userInfo": {"userId": USER}}}, False, "fav", "note", current_page_user_id=USER
)
HOST = "api.example.invalid"
PATH = "/api/sns/web/v2/note/collect/page"
ENDPOINT = f"https://{HOST}{PATH}"
URL = f"{ENDPOINT}?user_id={USER}"
DATA = {"notes": [], "has_more": True, "cursor": "next"}
RESP = ObservedResponse(URL, "GET", "xhr", True, 2, 200, {"success": True, "data": DATA})


def read(**changes):
    return read_collect_page(
        replace(RESP, **changes), user_id=USER, api_hosts=frozenset({HOST}), navigation=2
    )


def test_account():
    assert own_user_id(SNAP) == USER
    assert logged_in(SNAP, SNAP)
    assert account_key(USER) == hashlib.sha256(USER.encode()).hexdigest()
    assert favorites_url(USER) == SNAP.final_url
    assert on_own_favorites(SNAP, USER)


@pytest.mark.parametrize("state", [
    None, {}, {"user": None}, {"user": {"userInfo": []}},
    *[{"user": {"userInfo": {"userId": value}}} for value in ("", 123, "  ")],
])
def test_missing_id(state):
    bad = replace(SNAP, initial_state=state)
    assert own_user_id(bad) is None
    assert not logged_in(bad, SNAP)
    assert not logged_in(SNAP, bad)


@pytest.mark.parametrize("bad", [
    replace(SNAP, login_button_visible=True),
    replace(SNAP, verification_visible=True),
    replace(SNAP, login_modal_visible=True),
    replace(SNAP, final_url="https://www.rednote.com/website-login/"),
    replace(SNAP, final_url="https://www.xiaohongshu.com/website-login/"),
])
def test_login_signals(bad):
    assert not logged_in(SNAP, bad)
    assert not logged_in(bad, SNAP)


@pytest.mark.parametrize("value", [USER + "/", USER + "?", "..", USER.upper(), "", "a" * 33])
def test_invalid_user(value):
    with pytest.raises(ValueError):
        favorites_url(value)


@pytest.mark.parametrize("changes", [
    {"final_url": PROFILE.replace(".com", ".com.invalid")},
    {"final_url": PROFILE.replace(USER, OTHER)},
    {"final_url": PROFILE + "/extra"},
    {"final_url": PROFILE.replace("https:", "http:")},
    {"final_url": "https://["},
    {"final_url": PROFILE.replace(".com", ".com:443")},
    {"final_url": PROFILE.replace("www.", "user@www.")},
    {"final_url": PROFILE + "#section"},
    {"final_url": PROFILE + "#"},
    {"final_url": PROFILE + "?tab=posted"},
    {"final_url": SNAP.final_url + "&extra=1"},
    {"active_tab": "发布"}, {"active_subtab": "专辑"},
])
def test_wrong_page(changes):
    assert not on_own_favorites(replace(SNAP, **changes), USER)


@pytest.mark.parametrize(("changes", "reason"), [
    ({"main_frame": False}, Rejection.FRAME),
    ({"navigation": 1}, Rejection.NAVIGATION),
    ({"method": "POST"}, Rejection.METHOD),
    ({"resource_type": "document"}, Rejection.RESOURCE_TYPE),
    ({"url": URL.replace(HOST, HOST + ".invalid")}, Rejection.HOST),
    ({"url": "https://["}, Rejection.HOST),
    ({"url": URL.replace(PATH, "/api/sns/web/v1/user_posted")}, Rejection.PATH),
    ({"url": URL.replace(PATH, "/api/sns/web/v1/homefeed")}, Rejection.PATH),
    ({"url": URL.replace(HOST, "sub." + HOST)}, Rejection.HOST),
    ({"url": URL.replace(PATH, PATH + "/")}, Rejection.PATH),
    ({"url": URL.replace("page", "%70age")}, Rejection.PATH),
    ({"url": ENDPOINT + "?user_id="}, Rejection.OTHER_USER),
    ({"url": URL + "&user%5Fid=" + USER}, Rejection.MULTIPLE_USERS),
    ({"url": ENDPOINT}, Rejection.MISSING_USER),
    ({"url": URL + "&user_id="}, Rejection.MULTIPLE_USERS),
    ({"url": URL + "&user_id=" + USER}, Rejection.MULTIPLE_USERS),
    ({"url": URL.replace(USER, OTHER)}, Rejection.OTHER_USER),
    ({"status": 461}, Rejection.STATUS),
    ({"body": None}, Rejection.BODY),
    ({"body": {"success": False, "data": DATA}}, Rejection.SUCCESS),
    ({"body": {"success": 1, "data": DATA}}, Rejection.SUCCESS),
    ({"body": {"success": True, "data": []}}, Rejection.DATA),
])
def test_reject(changes, reason):
    assert read(**changes) is reason
    url = changes.get("url", URL)
    probe = url + ("&" if "?" in url else "?") + "xsec_token=" + TOKEN
    body = changes.get("body", RESP.body)
    if isinstance(body, dict):
        body = body | {"xsec_token": TOKEN}
    result = read(**(changes | {"url": probe, "body": body}))
    assert result is reason
    assert TOKEN not in repr(result) and TOKEN not in str(result)


@pytest.mark.parametrize(
    "changes", [{"notes": {}}, {"has_more": "true"}, {"has_more": 1}, {"cursor": 1}]
)
def test_bad_data(changes):
    assert read(body={"success": True, "data": DATA | changes}) is Rejection.DATA


def test_empty_page():
    assert read() == CollectPage("", "next", True, (), 0)


def test_notes():
    video = {"note_id": NOTE, "display_title": "标题", "user": {"nickname": "用户"},
             "type": "video", "duration": 65, "xsec_token": TOKEN}
    images = {"noteId": "d" * 24, "xsecToken": TOKEN,
              "noteCard": {"displayTitle": "图文", "type": "normal", "image_list": [{}, {}]}}
    notes = [
        video, images, {"note_card": {"noteId": "e" * 24, "type": "video"}},
        {"note_id": "f" * 24, "display_title": 1, "user": {"nickname": []},
         "image_list": 2, "xsec_token": 1},
        {"note_id": NOTE}, {"note_id": NOTE.upper()}, {}, None,
    ]
    page = read(url=URL + "&cursor=a%2Bb", resource_type="fetch",
                body={"success": True, "data": DATA | {"notes": notes}})
    assert page == CollectPage("a+b", "next", True, (
        XhsNote(NOTE, "标题", "用户", True, "1:05", TOKEN),
        XhsNote("d" * 24, "图文", "", False, "2 张图", TOKEN),
        XhsNote("e" * 24, "", "", True, "", ""),
        XhsNote("f" * 24, "", "", False, "", ""),
    ), 3)
    for entry in page.notes[:2]:
        assert entry.xsec_token == TOKEN
        rendered = to_checklist_item(entry)
        assert all(TOKEN not in str(value) for value in asdict(rendered).values())
        assert TOKEN not in _render_line(rendered)
        assert "?" not in rendered.url
    assert to_checklist_item(page.notes[1]).image_post
    note = page.notes[0]
    item = to_checklist_item(note)
    assert item == ChecklistItem(NOTE, "标题", "用户",
                                 f"https://www.xiaohongshu.com/explore/{NOTE}", "1:05")
    for value in (repr(note), str(note), repr(page), repr(asdict(item)), repr(list(Rejection))):
        assert TOKEN not in value


@pytest.mark.parametrize("value", [
    replace(SNAP, final_url=PROFILE + "?xsec_token=" + TOKEN),
    replace(SNAP, initial_state={"xsec_token": TOKEN}),
    replace(RESP, url=URL + "&xsec_token=" + TOKEN),
    replace(RESP, body={"xsec_token": TOKEN}),
])
def test_sensitive_fields(value):
    assert TOKEN not in repr(value)
    assert TOKEN not in str(value)


def test_platform_pattern(monkeypatch):
    platform = replace(XIAOHONGSHU, id_pattern=OTHER)
    monkeypatch.setattr(xiaohongshu_favorites, "XIAOHONGSHU", platform)
    with pytest.raises(ValueError):
        favorites_url(USER)


def test_allowed_urls():
    assert on_own_favorites(replace(SNAP, final_url=PROFILE), USER)
    for url in (URL.replace(HOST, HOST.upper()), URL.replace(USER, "%61" * 24)):
        assert read(url=url) == CollectPage("", "next", True, (), 0)


@pytest.mark.parametrize("duration", [
    True, -1, 0, float("nan"), float("inf"), 86401, pytest.param(10**5000, id="huge"),
])
def test_invalid_duration(duration):
    row = {"note_id": NOTE, "type": "video", "duration": duration}
    page = read(body={"success": True, "data": DATA | {"notes": [row]}})
    assert page.notes == (XhsNote(NOTE, "", "", True, "", ""),)


@pytest.mark.parametrize("card", [None, [], "invalid", 1])
def test_non_object_card(card):
    row = {"note_id": NOTE, "noteCard": card, "type": "video", "duration": 86400.0}
    page = read(body={"success": True, "data": DATA | {"notes": [row]}})
    assert page.notes == (XhsNote(NOTE, "", "", True, "1440:00", ""),)


@pytest.mark.parametrize("origin", [
    "https://www.xiaohongshu.com", "https://notrednote.com",
    "https://www.rednote.com.example.invalid", "https://webapi.rednote.com",
    "http://www.rednote.com", "https://www.rednote.com:443", "https://[",
])
def test_wrong_origin(origin):
    bad = replace(SNAP, final_url=PROFILE.replace("https://www.rednote.com", origin))
    assert not logged_in(bad, SNAP)
    assert not logged_in(SNAP, bad)
    assert not on_own_favorites(bad, USER)


@pytest.mark.parametrize("query", [
    "tab=fav", "subTab=note", "xsec_token=", "xsec_source=web",
    f"subTab=note&xsec_token={TOKEN}&tab=fav&xsec_source=web",
])
def test_favorites_query(query):
    assert on_own_favorites(replace(SNAP, final_url=PROFILE + "?" + query), USER)


@pytest.mark.parametrize("query", [
    "tab=favorite", "tab=", "subTab=", "subTab=album", "extra=", "extra", "=value",
    "tab=fav&tab=fav", "subTab=note&subTab=", "xsec_token=&xsec_token=a",
    "xsec_source=web&xsec_source=web", "tab=fav&%74ab=fav", "tab=fav&extra=",
])
def test_invalid_favorites_query(query):
    assert not on_own_favorites(replace(SNAP, final_url=PROFILE + "?" + query), USER)
