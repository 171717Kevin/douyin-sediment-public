"""在小红书操作锁内获取一条笔记，并在关闭浏览器后下载媒体。"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import NoReturn

from .adapters.xiaohongshu_favorites import PageSnapshot, account_key, own_user_id
from .adapters.xiaohongshu_note import NoteDetail, NoteProblem, note_url, read_note
from .errors import (
    CollectionPausedError,
    DouyinWikiError,
    ImportPreparationStopped,
    VideoUnavailableError,
)
from .xhs_inventory import (
    StopReason,
    XhsPause,
    _bound_account,
    complete_run_since,
    expire_tokens,
    last_open,
    note_token,
    open_xhs_state,
    read_pause,
    set_last_open,
    write_pause,
)
from .xhs_refresh import OperationBusy, _signal, operation_lock

GONE = "收藏页里已经找不到"
_LOG = logging.getLogger(__name__)
PAUSE_REASONS = {
    StopReason.VERIFICATION: "captcha",
    StopReason.PERMISSION: "captcha",
    StopReason.RATE_LIMIT: "rate_limit",
    StopReason.EXPIRED: "login",
    StopReason.ACCOUNT_CHANGED: "account",
}
_DOWNLOAD_SIGNALS = {
    "captcha": StopReason.VERIFICATION,
    "login": StopReason.EXPIRED,
    "rate_limit": StopReason.RATE_LIMIT,
    "account": StopReason.ACCOUNT_CHANGED,
}


class XhsPaused(CollectionPausedError):
    def __init__(self, reason: str, *, token_time: str | None = None):
        self.reason = reason
        self.token_time = token_time
        DouyinWikiError.__init__(self, reason)


def _now(clock):
    return datetime.fromtimestamp(clock()).astimezone()


def _pause(db, bound, signal, clock) -> NoReturn:
    with db.connect() as conn:
        write_pause(conn, XhsPause(signal, _now(clock).isoformat(), bound))
    raise XhsPaused(PAUSE_REASONS[signal]) from None


def _unavailable(reason):
    return VideoUnavailableError(reason, details={"user_reason": reason})


def _token(db, note_id, clock):
    row = note_token(db, note_id)
    if row is None:
        now = _now(clock).isoformat()
        expire_tokens(db, [note_id], not_after=now, now=now)
    elif row[0]:
        return row
    elif complete_run_since(db, row[1]):
        raise _unavailable(GONE)
    raise XhsPaused("link_expired")


def _visit(db, bound, url, browser_factory, api_hosts, clock, sleep, before_open):
    before_open()
    try:
        browser = browser_factory()
    except Exception:
        raise XhsPaused("browser") from None

    signal = user = page = None
    failed = logged_out = False

    def check():
        nonlocal signal, user, logged_out
        for event in browser.drain():
            found = _signal(event, api_hosts, user)
            signal = signal or found
            if isinstance(event, PageSnapshot):
                user = user or own_user_id(event)
                logged_out = event.login_button_visible or event.guest

    try:
        before_open()
        try:
            page = browser.open_note(url)
        finally:
            set_last_open(db, clock())
        check()
        if not signal:
            sleep(2)
            browser.snapshot()
            check()
        if logged_out and not signal:
            # 渲染途中可能短暂出现登录按钮，再看一次仍是访客才算掉线。
            sleep(3)
            browser.snapshot()
            check()
    except ImportPreparationStopped:
        raise
    except Exception:
        failed = True
    finally:
        # 关闭期间收到的验证、限流等信号优先于浏览器自身的错误。
        for action in (browser.close, check):
            try:
                action()
            except Exception:
                failed = True
                _LOG.warning("小红书浏览器收尾失败")
    if logged_out:
        signal = signal or StopReason.EXPIRED
    if signal:
        _pause(db, bound, signal, clock)
    if failed or page is None:
        raise XhsPaused("browser")
    return page, user


def _verify(db, bound, page, user, note_id, fetched_at, clock) -> NoteDetail:
    if page.status == 0 or page.status >= 500:
        raise XhsPaused("browser")
    result = read_note(page.html, note_id)
    if result.problem is NoteProblem.UNREADABLE:
        raise XhsPaused("page_changed")
    if result.owner is None:
        _pause(db, bound, StopReason.EXPIRED, clock)
    if user and user != result.owner:
        _pause(db, bound, StopReason.ACCOUNT_CHANGED, clock)
    if not bound or account_key(result.owner) != bound:
        raise XhsPaused("account")
    if result.problem is NoteProblem.MISSING:
        now = _now(clock)
        if now - datetime.fromisoformat(fetched_at) > timedelta(days=1):
            expire_tokens(db, [note_id], not_after=fetched_at, now=now.isoformat())
            raise XhsPaused("link_expired", token_time=fetched_at)
        raise _unavailable("笔记已删除、设为私密或不可访问")
    if result.note is None:
        raise XhsPaused("page_changed")
    return result.note


def fetch_note[T](
    state_root: Path,
    note_id: str,
    *,
    browser_factory: Callable,
    api_hosts: frozenset[str],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    uniform: Callable[[float, float], float],
    before_open: Callable[[], None],
    download: Callable[[NoteDetail], T],
) -> tuple[NoteDetail, T]:
    try:
        with operation_lock(state_root):
            db = open_xhs_state(state_root)
            if previous := read_pause(db):
                raise XhsPaused(PAUSE_REASONS[previous.reason])
            token, fetched_at = _token(db, note_id, clock)
            with db.connect() as conn:
                bound = _bound_account(conn)
            last = last_open(db)
            if last is not None:
                remaining = last + uniform(8, 15) - clock()
                if remaining > 0:
                    sleep(remaining)
            page, user = _visit(
                db,
                bound,
                note_url(note_id, token),
                browser_factory,
                api_hosts,
                clock,
                sleep,
                before_open,
            )
            note = _verify(db, bound, page, user, note_id, fetched_at, clock)
            try:
                return note, download(note)
            except CollectionPausedError as exc:
                _pause(db, bound, _DOWNLOAD_SIGNALS[exc.reason], clock)
    except OperationBusy:
        raise XhsPaused("busy") from None
