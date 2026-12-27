"""小红书专用浏览器。所有 Playwright 操作在同一个后台事件循环中执行。"""

import asyncio
import logging
import threading
import time
from collections import deque
from contextlib import AsyncExitStack, ExitStack, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from weakref import WeakKeyDictionary

from playwright.async_api import async_playwright

from ..config import AppConfig
from ..xhs_profile import profile_lock, profile_ready, validate_profile
from ..xhs_refresh import Event
from .egress import XIAOHONGSHU_EGRESS, install_browser_guard
from .egress_proxy import browser_network, proxy_options
from .xiaohongshu_favorites import (
    REDNOTE_HOST,
    ObservedResponse,
    PageSnapshot,
    Rejection,
    is_collect_path,
    is_favorites_url,
    logged_in,
    read_first_page,
)

_LOG = logging.getLogger(__name__)

_CALL_TIMEOUT = 60
_CLOSE_TIMEOUT = 10

_SNAPSHOT = """() => {
    const visible = el => !!el && el.getClientRects().length > 0 &&
        getComputedStyle(el).visibility !== 'hidden';
    const find = selector => [...document.querySelectorAll(selector)].find(visible);
    // 别人写的正文和标题里也可能出现这些词，不能当成网站的提示。
    const written = '#noteContainer, .note-item';
    const warning = /安全验证|安全限制|IP存在风险/;
    const warns = el => {
        if (!el || el.matches(written)) return false;
        const passthrough = getComputedStyle(el).display === 'contents';
        if (!passthrough && !el.querySelector(written))
            return el.getClientRects().length > 0 && warning.test(el.innerText);
        return [...el.childNodes].some(node => node.nodeType === 3
            ? (passthrough || visible(el)) && warning.test(node.data)
            : node.nodeType === 1 && warns(node));
    };
    const unwrap = value => value?._value ?? value;
    const user = unwrap(window.__INITIAL_STATE__?.user);
    const info = unwrap(user?.userInfo);
    // 未登录的访客也可能带有用户 ID，不能当成本人账号。
    const guest = unwrap(user?.loggedIn) === false || info?.guest === true;
    const id = guest ? null : info?.userId;
    return {
        final_url: location.href,
        guest,
        initial_state: typeof id === 'string' && id.trim()
            ? {user: {userInfo: {userId: id}}} : null,
        login_button_visible: [...document.querySelectorAll('button, .login-btn')]
            .some(el => visible(el) && ['登录', '登錄', 'Log in'].includes(el.innerText?.trim())),
        active_tab: unwrap(user?.activeTab)?.query ?? null,
        active_subtab: unwrap(user?.activeSubTab)?.query ?? null,
        current_page_user_id: unwrap(user?.currentPageUserId) ?? null,
        verification_visible: !!find('.verify-slider, .captcha-slider, #captcha') ||
            warns(document.body),
        login_modal_visible: !!find('.login-container, .login-modal, .login-box, ' +
            '.xhs-login-modal.reds-modal-open')
    };
}"""


async def _read_body(response, event, document_user=None):
    try:
        async with asyncio.timeout(30):
            if document_user is not None:
                return replace(event, body=read_first_page(await response.text(), document_user))
            return replace(event, body=await response.json())
    except (Exception, asyncio.CancelledError):
        return replace(event, body=Rejection.BODY) if document_user is not None else event


async def _cleanup(callback, *args, network=False):
    try:
        async with asyncio.timeout(_CLOSE_TIMEOUT):
            await callback(*args)
    except BaseException:
        if network:
            # 代理未正常退出时仍要保存已作出的出站决定。
            XIAOHONGSHU_EGRESS.ledger.flush()
        raise


@dataclass(frozen=True)
class NotePage:
    status: int
    final_url: str = field(repr=False)
    html: str = field(repr=False)


class XhsBrowser:
    def __init__(self):
        self._loop = asyncio.new_event_loop()
        # 没人取走的后台任务异常只记类别，不让默认日志带出异常原文。
        self._loop.set_exception_handler(
            lambda _loop, context: _LOG.warning(
                "小红书浏览器后台任务出错：%s",
                type(context.get("exception")).__name__,
            )
        )
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._stack = AsyncExitStack()
        self._locks = ExitStack()
        self._navigation = 0
        self._active = 0
        self._target_url = None
        self._loading = False
        self._page = None
        self._requests = WeakKeyDictionary()
        self._events: deque[Event | asyncio.Task] = deque()
        self._closing = threading.Lock()
        self._shutdown_future = None
        self._closed = False
        self._thread.start()

    def _run_loop(self):
        try:
            with asyncio.Runner(loop_factory=lambda: self._loop) as runner:
                runner.get_loop().run_forever()
        finally:
            # 同步调用方可能已经超时，只有后台线程结束清理后才能交还目录。
            self._locks.close()
            self._closed = True

    def _call(self, coroutine, *, timeout=None):
        limit = _CALL_TIMEOUT if timeout is None else timeout

        finished = threading.Event()

        async def run():
            try:
                return await coroutine
            finally:
                finished.set()

        future = asyncio.run_coroutine_threadsafe(run(), self._loop)
        try:
            return future.result(timeout=limit)
        except TimeoutError:
            # 跨线程 Future 的取消立即生效，协程的清理可能仍在进行。
            if future.cancel():
                finished.wait(timeout=3 * _CLOSE_TIMEOUT + 1)
            raise

    async def _open(self, path, headless):
        network = browser_network(XIAOHONGSHU_EGRESS)
        endpoint = await network.__aenter__()
        self._stack.push_async_callback(_cleanup, network.__aexit__, None, None, None, network=True)
        driver = async_playwright()
        # Playwright 在进入阶段就启动连接，进入失败或取消也需要退出驱动。
        self._stack.push_async_callback(_cleanup, driver.__aexit__, None, None, None)
        playwright = await driver.__aenter__()
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(path),
            headless=headless,
            service_workers="block",
            locale="zh-CN",
            viewport={"width": 1440, "height": 1000},
            **proxy_options(endpoint),
        )
        self._stack.push_async_callback(_cleanup, context.close)
        await install_browser_guard(context, XIAOHONGSHU_EGRESS)
        context.on("request", self._request)
        context.on("response", self._response)
        context.on("framenavigated", self._frame)
        self._page = await context.new_page()

    def _request(self, request):
        with suppress(Exception):
            frame = request.frame
            if self._page is not None and frame == self._page.main_frame:
                # 主文档请求早于 framenavigated，接口请求仍须等主框架就位。
                self._requests[request] = (
                    self._navigation if request.resource_type == "document" else self._active
                )

    def _matches_target(self, url):
        target = self._target_url
        if target is None:
            return False
        if url == target:
            return True
        user = urlsplit(target).path.rsplit("/", 1)[-1]
        # 这里只复用收藏页的地址判定，真实标签仍由 snapshot 采集并校验。
        return all(is_favorites_url(address, user) for address in (target, url))

    def _frame(self, frame):
        if frame == frame.page.main_frame:
            if frame.page == self._page:
                if self._matches_target(frame.url):
                    self._active = self._navigation
                else:
                    # 跳转途中旧页面的脚本仍可能改自己的地址，这时目标页还没就位，不能丢掉目标。
                    if self._active or not self._loading:
                        self._target_url = None
                    self._active = 0
            # 跳转即刻入队，以免后续跳转覆盖登录失效地址。
            self._events.append(PageSnapshot(frame.url, None, False, None, None, False, False))

    def _response(self, response):
        request = response.request
        main = False
        with suppress(Exception):
            frame = request.frame
            main = frame == frame.page.main_frame
        event = ObservedResponse(
            response.url,
            request.method,
            request.resource_type,
            main,
            self._requests.get(request, 0),
            response.status,
            None,
        )
        with suppress(ValueError):
            url = urlsplit(event.url)
            if event.resource_type == "document":
                user = url.path.rsplit("/", 1)[-1]
                query = parse_qs(url.query)
                if (
                    main
                    and (query.get("tab"), query.get("subTab")) == (["fav"], ["note"])
                    and event.navigation == self._navigation
                    and event.navigation > 0
                    and event.method == "GET"
                    and event.status == 200
                    and user
                    and is_favorites_url(event.url, user)
                    and self._matches_target(event.url)
                ):
                    self._events.append(asyncio.create_task(_read_body(response, event, user)))
                    return
            elif url.hostname in XIAOHONGSHU_EGRESS.api_hosts and is_collect_path(url.path):
                self._events.append(asyncio.create_task(_read_body(response, event)))
                return
        self._events.append(event)

    async def _navigate(self, url, *, document=False):
        # 旧页面仍可用 pushState 冒充目标地址，先销毁旧文档再登记新目标。
        self._target_url = None
        self._active = 0
        await self._page.goto("about:blank")
        self._navigation += 1
        self._target_url = url
        self._loading = True
        try:
            response = await self._page.goto(url, wait_until="domcontentloaded")
        except BaseException as exc:
            self._active = 0
            if document and isinstance(exc, Exception):
                raise RuntimeError("小红书笔记跳转失败") from None
            raise
        finally:
            self._loading = False
            if not self._active:
                self._target_url = None
        if not document:
            return self._navigation
        if response is None:
            return NotePage(0, self._page.url, "")
        try:
            async with asyncio.timeout(30):
                html = await response.text()
        except Exception:
            _LOG.warning("小红书主文档读取失败")
            html = ""
        return NotePage(response.status, response.url, html)

    def open_note(self, url: str, *, timeout=None) -> NotePage:
        return self._call(self._navigate(url, document=True), timeout=timeout)

    def navigate(self, url: str, *, timeout=None) -> int:
        return self._call(self._navigate(url), timeout=timeout)

    async def _snapshot(self):
        snapshot = PageSnapshot(**await self._page.evaluate(_SNAPSHOT))
        self._events.append(snapshot)
        return snapshot

    def snapshot(self, *, timeout=None) -> PageSnapshot:
        return self._call(self._snapshot(), timeout=timeout)

    async def _scroll(self):
        await self._page.mouse.wheel(0, 1000)

    def scroll(self) -> None:
        self._call(self._scroll())

    def _take(self):
        result = []
        while self._events:
            item = self._events[0]
            if isinstance(item, asyncio.Task):
                if not item.done():
                    break
                item = item.result()
            result.append(item)
            self._events.popleft()
        return result

    async def _settle(self):
        # 正文没读完就返回会挡住排在后面的暂停信号，调用方可能继续滚动。
        while pending := [
            item for item in self._events if isinstance(item, asyncio.Task) and not item.done()
        ]:
            await asyncio.wait(pending)

    def drain(self) -> list[Event]:
        if not self._closed:
            self._call(self._settle())
        # 由调用方取出：等待超时的话事件仍在队列里，关闭后还能取到。
        return self._take()

    async def _shutdown(self):
        try:
            await self._stack.aclose()
        finally:
            pending = [item for item in self._events if isinstance(item, asyncio.Task)]
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def close(self) -> None:
        with self._closing:
            if self._closed:
                return
            if self._shutdown_future is None:
                self._shutdown_future = asyncio.run_coroutine_threadsafe(
                    self._shutdown(), self._loop
                )
                self._shutdown_future.add_done_callback(
                    lambda _: self._loop.call_soon_threadsafe(self._loop.stop)
                )
        # 超时只结束本次等待，不取消后台清理，也不重复派发关闭任务。
        self._thread.join(timeout=4 * _CLOSE_TIMEOUT + 1)
        if self._thread.is_alive():
            raise TimeoutError("小红书浏览器线程未退出")
        self._shutdown_future.result()


def open_browser(config: AppConfig, state: Path, *, headless: bool = True) -> XhsBrowser:
    path = validate_profile(config, state)
    browser = XhsBrowser()
    try:
        browser._locks.enter_context(profile_lock(path, blocking=False))
        if not profile_ready(path):
            raise RuntimeError("小红书专用目录尚未初始化")
        browser._call(browser._open(path, headless))
        return browser
    except BaseException:
        # 各层清理仍逐层执行；清理中的异常不能盖掉原始的启动失败。
        with suppress(Exception):
            browser.close()
        raise


def wait_for_login(
    browser: XhsBrowser, timeout: float, *, clock=time.monotonic, sleep=time.sleep
) -> bool:
    deadline = clock() + timeout

    def remaining():
        budget = deadline - clock()
        if budget <= 0:
            raise TimeoutError
        return min(_CALL_TIMEOUT, budget)

    try:
        browser.navigate(f"https://{REDNOTE_HOST}/explore", timeout=remaining())
        while clock() < deadline:
            first = browser.snapshot(timeout=remaining())
            sleep(min(0.8, remaining()))
            second = browser.snapshot(timeout=remaining())
            if clock() >= deadline:
                return False
            if logged_in(first, second):
                return True
            sleep(min(0.2, remaining()))
    except TimeoutError:
        return False
    return False
