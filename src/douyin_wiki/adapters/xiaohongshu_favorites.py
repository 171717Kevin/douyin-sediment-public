"""离线识别用户的收藏页和该页收到的笔记列表。"""

import hashlib
import re
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import parse_qs, urlsplit

from ..inbox_render import ChecklistItem
from ..sediment_platforms import XIAOHONGSHU

REDNOTE_HOST = "www.rednote.com"
_PROFILE = "/user/profile/"
_LOGIN = "/website-login/"
_TABS = ("收藏", "笔记")
_COLLECT = "/api/sns/web/v2/note/collect/page"


@dataclass(frozen=True)
class PageSnapshot:
    final_url: str = field(repr=False)
    initial_state: dict | None = field(repr=False)
    login_button_visible: bool
    active_tab: str | None
    active_subtab: str | None
    verification_visible: bool = False
    login_modal_visible: bool = False
    guest: bool = False


@dataclass(frozen=True)
class ObservedResponse:
    url: str = field(repr=False)
    method: str
    resource_type: str
    main_frame: bool
    navigation: int
    status: int
    body: object = field(repr=False)


@dataclass(frozen=True)
class XhsNote:
    note_id: str
    title: str
    author: str
    is_video: bool
    media_label: str
    xsec_token: str = field(repr=False)


@dataclass(frozen=True)
class CollectPage:
    requested_cursor: str
    next_cursor: str
    has_more: bool
    notes: tuple[XhsNote, ...]
    skipped: int


class Rejection(StrEnum):
    FRAME = "frame"
    NAVIGATION = "navigation"
    METHOD = "method"
    RESOURCE_TYPE = "resource_type"
    HOST = "host"
    PATH = "path"
    MISSING_USER = "missing_user"
    MULTIPLE_USERS = "multiple_users"
    OTHER_USER = "other_user"
    STATUS = "status"
    BODY = "body"
    SUCCESS = "success"
    DATA = "data"


def own_user_id(snapshot: PageSnapshot) -> str | None:
    value = snapshot.initial_state
    for key in ("user", "userInfo", "userId"):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value if isinstance(value, str) and value.strip() else None


def logged_in(first: PageSnapshot, second: PageSnapshot) -> bool:
    for snapshot in (first, second):
        try:
            url = urlsplit(snapshot.final_url)
        except ValueError:
            return False
        if (
            url.scheme != "https"
            or url.netloc != REDNOTE_HOST
            or own_user_id(snapshot) is None
            or snapshot.login_button_visible
            or snapshot.verification_visible
            or snapshot.login_modal_visible
            or _LOGIN in snapshot.final_url
        ):
            return False
    return True


def account_key(user_id: str) -> str:
    return hashlib.sha256(user_id.encode()).hexdigest()


def favorites_url(user_id: str) -> str:
    if not isinstance(user_id, str) or not re.fullmatch(XIAOHONGSHU.id_pattern, user_id):
        raise ValueError("用户 ID 格式不正确")
    return f"https://{REDNOTE_HOST}{_PROFILE}{user_id}?tab=fav&subTab=note"


def on_own_favorites(snapshot: PageSnapshot, user_id: str) -> bool:
    try:
        url = urlsplit(snapshot.final_url)
    except ValueError:
        return False
    query = parse_qs(url.query, keep_blank_values=True)
    return (
        url.scheme == "https"
        and url.netloc == REDNOTE_HOST
        and "#" not in snapshot.final_url
        and query.keys() <= {"tab", "subTab", "xsec_token", "xsec_source"}
        and all(len(values) == 1 for values in query.values())
        and ("tab" not in query or query["tab"] == ["fav"])
        and ("subTab" not in query or query["subTab"] == ["note"])
        and url.path == _PROFILE + user_id
        and (snapshot.active_tab, snapshot.active_subtab) == _TABS
    )


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _media_label(card: dict, video: bool) -> str:
    if video:
        seconds = card.get("duration")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            return ""
        if not 0 < seconds <= 86400:
            return ""
        minutes, rest = divmod(int(seconds), 60)
        return f"{minutes}:{rest:02d}"
    images = card.get("image_list")
    return f"{len(images)} 张图" if isinstance(images, list) else ""


def _note(raw: object) -> XhsNote | None:
    if not isinstance(raw, dict):
        return None
    nested = raw.get("noteCard", raw.get("note_card"))
    card = raw | nested if isinstance(nested, dict) else raw
    note_id = _text(card.get("note_id", card.get("noteId")))
    if not re.fullmatch(XIAOHONGSHU.id_pattern, note_id):
        return None
    user = card.get("user")
    video = card.get("type") == "video"
    return XhsNote(
        note_id=note_id,
        title=_text(card.get("display_title", card.get("displayTitle"))),
        author=_text(user.get("nickname")) if isinstance(user, dict) else "",
        is_video=video,
        media_label=_media_label(card, video),
        xsec_token=_text(card.get("xsec_token", card.get("xsecToken"))),
    )


def is_collect_path(path: str) -> bool:
    return path.endswith(_COLLECT)


def read_collect_page(
    resp: ObservedResponse, *, user_id: str, api_hosts: frozenset[str], navigation: int
) -> CollectPage | Rejection:
    if not resp.main_frame:
        return Rejection.FRAME
    if resp.navigation != navigation:
        return Rejection.NAVIGATION
    if resp.method != "GET":
        return Rejection.METHOD
    if resp.resource_type not in ("xhr", "fetch"):
        return Rejection.RESOURCE_TYPE
    try:
        url = urlsplit(resp.url)
    except ValueError:
        return Rejection.HOST
    if url.hostname not in api_hosts:
        return Rejection.HOST
    if not is_collect_path(url.path):
        return Rejection.PATH
    query = parse_qs(url.query, keep_blank_values=True)
    users = query.get("user_id", [])
    if not users:
        return Rejection.MISSING_USER
    if len(users) != 1:
        return Rejection.MULTIPLE_USERS
    if users[0] != user_id:
        return Rejection.OTHER_USER

    if resp.status != 200:
        return Rejection.STATUS
    if not isinstance(resp.body, dict):
        return Rejection.BODY
    if resp.body.get("success") is not True:
        return Rejection.SUCCESS
    data = resp.body.get("data")
    if not isinstance(data, dict):
        return Rejection.DATA
    rows, more, cursor = data.get("notes"), data.get("has_more"), data.get("cursor")
    if not isinstance(rows, list) or not isinstance(more, bool) or not isinstance(cursor, str):
        return Rejection.DATA

    notes: dict[str, XhsNote] = {}
    skipped = 0
    for row in rows:
        note = _note(row)
        if note is None:
            skipped += 1
        else:
            notes.setdefault(note.note_id, note)
    return CollectPage(query.get("cursor", [""])[0], cursor, more, tuple(notes.values()), skipped)


def to_checklist_item(note: XhsNote) -> ChecklistItem:
    return ChecklistItem(
        work_id=note.note_id,
        title=note.title,
        author=note.author,
        url=f"https://www.xiaohongshu.com/explore/{note.note_id}",
        media_label=note.media_label,
        image_post=not note.is_video,
    )
