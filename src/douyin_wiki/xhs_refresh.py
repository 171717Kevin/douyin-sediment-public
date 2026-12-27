"""通过按到达顺序排队的浏览器事件清点小红书收藏。"""

import fcntl
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .adapters.xiaohongshu_favorites import (
    REDNOTE_HOST,
    CollectPage,
    ObservedResponse,
    PageSnapshot,
    Rejection,
    account_key,
    favorites_url,
    is_collect_path,
    logged_in,
    on_own_favorites,
    own_user_id,
    read_collect_page,
)
from .inbox import (
    ChecklistConflict,
    checklist_rows,
    is_imported_row,
    is_unavailable_row,
    parse_selection,
)
from .sediment_platforms import XIAOHONGSHU
from .xhs_checklist import FailureReason, UpdateKind, XhsChecklistUpdate, write_xhs_checklist
from .xhs_inventory import (
    StopReason,
    XhsPause,
    XhsRun,
    binding_matches,
    clear_pause,
    open_xhs_state,
    read_pause,
    run_start,
    save_run,
    write_pause,
)

_LOG = logging.getLogger(__name__)
Event = ObservedResponse | PageSnapshot


class Browser(Protocol):
    """工厂从启动前开始监听全部响应和页面变化，关闭后仍可取完事件。

    snapshot() 在采集时将快照与响应按发生顺序放入同一队列。
    返回值只供登录和身份判断，所有事件统一通过 drain() 处理。
    """

    def navigate(self, url: str) -> int: ...
    def snapshot(self) -> PageSnapshot: ...
    def scroll(self) -> None: ...
    def close(self) -> None: ...
    def drain(self) -> list[Event]: ...


class Status(StrEnum):
    UPDATED = "updated"
    PARTIAL = "partial"
    PAUSED = "paused"
    NOT_LOGGED_IN = "not_logged_in"
    ACCOUNT_MISMATCH = "account_mismatch"
    PAGE_UNCONFIRMED = "page_unconfirmed"
    BUSY = "busy"
    START_FAILED = "start_failed"
    BROWSER_FAILED = "browser_failed"


@dataclass(frozen=True)
class RefreshResult:
    status: Status
    read: int = 0
    new: int = 0
    complete: bool = False
    pause_reason: StopReason | None = None
    can_continue: bool = False
    stop: StopReason | None = None
    already_paused: bool = False


class OperationBusy(Exception):
    def __init__(self):
        super().__init__("小红书清点正在进行，请等这次结束")


@contextmanager
def operation_lock(state_root: Path) -> Iterator[None]:
    directory = state_root / "xiaohongshu"
    if state_root.is_symlink() or directory.is_symlink():
        raise OSError("小红书状态目录不能是软链接。")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fchmod(parent, 0o700)
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        fd = os.open("operation.lock", flags, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationBusy() from None
        yield
    finally:
        os.close(fd)


def _signal(event: Event, api_hosts: frozenset[str], user: str | None) -> StopReason | None:
    if isinstance(event, PageSnapshot):
        if event.verification_visible:
            return StopReason.VERIFICATION
        try:
            path = urlsplit(event.final_url).path
        except ValueError:
            path = ""
        if path == "/website-login/captcha" or path.startswith("/website-login/captcha/"):
            return StopReason.VERIFICATION
        if event.login_modal_visible or "/website-login/" in path:
            return StopReason.EXPIRED
        current = own_user_id(event)
        if user and current and user != current:
            return StopReason.ACCOUNT_CHANGED
        return None

    try:
        url = urlsplit(event.url)
    except ValueError:
        return None
    host = url.hostname or ""
    if (
        host not in api_hosts
        and host not in ("xiaohongshu.com", "rednote.com")
        and not host.endswith((".xiaohongshu.com", ".rednote.com"))
    ):
        return None
    if event.status in (461, 471):
        return StopReason.VERIFICATION
    if event.status == 429:
        return StopReason.RATE_LIMIT
    if event.status in (401, 403, 406):
        return StopReason.PERMISSION
    body = event.body
    if is_collect_path(url.path) and isinstance(body, dict) and body.get("success") is not True:
        return StopReason.EXPIRED if body.get("code") in (-100, -101) else StopReason.PERMISSION
    return None


def refresh_xhs(
    state_root: Path,
    checklist_path: Path,
    lock_path: Path,
    *,
    browser_factory: Callable[[], Browser],
    limit: int,
    api_hosts: frozenset[str],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    uniform: Callable[[float, float], float],
    resume: bool = False,
) -> RefreshResult:
    """clock 返回 Unix 秒数，等待和随机间隔均由调用方提供。"""
    try:
        with operation_lock(state_root):
            return _refresh(
                state_root,
                checklist_path,
                lock_path,
                browser_factory,
                limit,
                api_hosts,
                clock,
                sleep,
                uniform,
                resume,
            )
    except OperationBusy:
        return RefreshResult(Status.BUSY)


def wanted_notes(db, path: Path) -> frozenset[str]:
    try:
        if path.is_symlink():
            return frozenset()
        text = path.read_text(encoding="utf-8")
        selected = parse_selection(text, platform=XIAOHONGSHU)
        rows = checklist_rows(text, platform=XIAOHONGSHU)
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeError, ChecklistConflict):
        _LOG.warning("小红书清单读取失败")
        return frozenset()
    wanted = {
        key for key in selected
        if not is_imported_row(rows[key], XIAOHONGSHU)
        and not is_unavailable_row(rows[key], XIAOHONGSHU)
    }
    if wanted:
        with db.connect() as conn:
            wanted.difference_update(
                row[0] for row in conn.execute("SELECT note_id FROM xhs_tokens WHERE token<>''")
            )
    return frozenset(wanted)


def _refresh(
    state_root: Path,
    checklist_path: Path,
    lock_path: Path,
    browser_factory: Callable[[], Browser],
    limit: int,
    api_hosts: frozenset[str],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    uniform: Callable[[float, float], float],
    resume: bool,
) -> RefreshResult:
    db = open_xhs_state(state_root)
    previous = read_pause(db)
    if previous and not resume:
        return RefreshResult(
            Status.PAUSED, pause_reason=previous.reason, can_continue=True, already_paused=True
        )

    started = clock()
    run = XhsRun(*run_start(db), limit, wanted=wanted_notes(db, checklist_path))
    user = None
    early_logout = False
    navigation = None
    deadline = 0.0
    own = False
    confirmed = False
    pending: list[CollectPage] = []
    missing_first = False
    failure = FailureReason.OWNERSHIP

    def process(event: Event) -> None:
        nonlocal user, own, confirmed, failure, early_logout, missing_first
        if isinstance(event, PageSnapshot) and event.final_url == "about:blank":
            return
        signal = _signal(event, api_hosts, user)
        # 页面渲染途中可能短暂出现登录按钮或访客状态，确认收藏页之后再出现才算掉线。
        lost = isinstance(event, PageSnapshot) and (event.login_button_visible or event.guest)
        if confirmed and lost:
            signal = signal or StopReason.EXPIRED
        if signal:
            _LOG.warning("%s", signal.value)
            if signal is StopReason.EXPIRED and user is None:
                early_logout = True
            elif signal is StopReason.ACCOUNT_CHANGED:
                run.account_changed()
            else:
                run.pause(signal)
            return
        if early_logout or run.stop is not None:
            return
        if isinstance(event, PageSnapshot):
            user = user or own_user_id(event)
        if navigation is None or not user or (not confirmed and clock() > deadline):
            return
        if isinstance(event, PageSnapshot):
            own = (
                on_own_favorites(event, user)
                and own_user_id(event) == user
                and not event.login_button_visible
            )
        else:
            page = read_collect_page(
                event, user_id=user, api_hosts=api_hosts, navigation=navigation
            )
            if isinstance(page, Rejection):
                if page in (Rejection.BODY, Rejection.DATA):
                    failure = FailureReason.STRUCTURE
                return
            # 首份数据已越过第一页，迟到的第一页也不能补作本次确认。
            if not confirmed and not pending and page.requested_cursor:
                missing_first = True
                failure = FailureReason.STRUCTURE
            if missing_first:
                return
            pending.append(page)
        if own and pending:
            confirmed = True
            for page in pending:
                run.add_page(page)
            pending.clear()

    def checkpoint() -> bool:
        run.check_time(clock() - started)
        events = browser.drain()
        run.check_time(clock() - started)
        for event in events:
            process(event)
        return not early_logout and run.stop is None

    def collect() -> Status | None:
        nonlocal navigation, deadline
        if not checkpoint():
            return None
        browser.navigate(f"https://{REDNOTE_HOST}/explore")
        if not checkpoint():
            return None
        first = browser.snapshot()
        if not checkpoint():
            return None
        sleep(0.8)
        if not checkpoint():
            return None
        second = browser.snapshot()
        if not checkpoint():
            return None
        if not logged_in(first, second) or not user:
            return Status.NOT_LOGGED_IN
        if not binding_matches(db, account_key(user)):
            return Status.ACCOUNT_MISMATCH
        try:
            url = favorites_url(user)
        except ValueError:
            return Status.PAGE_UNCONFIRMED
        if not checkpoint():
            return None
        deadline = clock() + 15
        navigation = browser.navigate(url)
        while checkpoint() and not confirmed:
            browser.snapshot()
            if not checkpoint() or confirmed:
                break
            remaining = deadline - clock()
            if remaining <= 0:
                navigation = None
                return Status.PAGE_UNCONFIRMED
            sleep(min(0.2, remaining))

        while confirmed and checkpoint():
            before = run.page_count
            browser.scroll()
            checkpoint()
            if run.paused:
                break
            browser.snapshot()
            if not checkpoint():
                break
            sleep(uniform(2, 5))
            checkpoint()
            if run.paused:
                break
            browser.snapshot()
            if checkpoint() and before == run.page_count:
                run.scrolled_without_progress()
        return None

    try:
        browser = browser_factory()
    except Exception:
        return RefreshResult(Status.START_FAILED, can_continue=previous is not None)
    status = None
    try:
        status = collect()
    except Exception:
        status = Status.BROWSER_FAILED
    finally:
        try:
            browser.close()
        except Exception:
            status = Status.BROWSER_FAILED
        finally:
            try:
                checkpoint()
            except Exception:
                status = Status.BROWSER_FAILED

    now = datetime.fromtimestamp(clock()).astimezone()
    finished = now.isoformat()
    key = account_key(user) if user else None
    if not run.paused and (early_logout or status is Status.NOT_LOGGED_IN):
        if previous:
            with db.connect() as conn:
                write_pause(conn, XhsPause(StopReason.EXPIRED, finished, previous.account_key))
            return RefreshResult(
                Status.NOT_LOGGED_IN, pause_reason=StopReason.EXPIRED, can_continue=True
            )
        return RefreshResult(Status.NOT_LOGGED_IN)

    if status is Status.BROWSER_FAILED:
        _LOG.warning("%s", status.value)
        if not run.paused:
            if not confirmed:
                return RefreshResult(status, can_continue=previous is not None)
            run.stop = StopReason.BROWSER_ERROR

    if not run.paused and not confirmed:
        if status is Status.ACCOUNT_MISMATCH:
            update = XhsChecklistUpdate(UpdateKind.MISMATCH, [], 0)
        else:
            status = Status.PAGE_UNCONFIRMED
            update = XhsChecklistUpdate(UpdateKind.FAILED, [], 0, failure)
        write_xhs_checklist(checklist_path, update, now, lock_path=lock_path)
        return RefreshResult(status, can_continue=previous is not None)

    update = save_run(
        db,
        key,
        run,
        datetime.fromtimestamp(started).astimezone().isoformat(),
        finished,
        confirmed=confirmed,
    )
    write_xhs_checklist(
        checklist_path, update, now, lock_path=lock_path, alert_only=key is None
    )
    complete = run.outcome() != "partial"
    if run.paused:
        status = Status.PAUSED
    elif run.stop is StopReason.BROWSER_ERROR:
        status = Status.BROWSER_FAILED
    else:
        if previous and resume:
            with db.connect() as conn:
                clear_pause(conn)
        status = Status.UPDATED if complete else Status.PARTIAL
    return RefreshResult(
        status,
        update.read_count,
        run.new_count,
        complete,
        run.stop if run.paused else None,
        not complete,
        stop=run.stop if not complete and not run.paused else None,
    )
