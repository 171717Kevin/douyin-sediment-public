import asyncio
import fcntl
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from douyin_wiki import xhs_profile
from douyin_wiki.adapters import egress
from douyin_wiki.adapters import xiaohongshu_browser as browser
from douyin_wiki.adapters.xiaohongshu_favorites import (
    CollectPage,
    ObservedResponse,
    PageSnapshot,
    Rejection,
    favorites_url,
    read_collect_page,
)

URL = "https://www.rednote.com/explore"
COLLECT = "/api/sns/web/v2/note/collect/page"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    events = []
    listeners = {}
    page = Mock()
    page.main_frame.page = page
    page.main_frame.url = URL
    page_listeners = {}
    page.on.side_effect = lambda key, handler: page_listeners.update({key: handler})
    page.evaluate = AsyncMock(
        return_value=dict(
            final_url=URL,
            initial_state=None,
            login_button_visible=True,
            active_tab=None,
            active_subtab=None,
            verification_visible=False,
            login_modal_visible=False,
        )
    )
    page.mouse.wheel = AsyncMock()
    context = Mock(pages=[])
    context.on.side_effect = lambda key, handler: listeners.update({key: handler})

    async def new_page():
        return page

    async def goto(url, **kwargs):
        assert {"request", "response", "framenavigated"} <= listeners.keys()
        page.main_frame.url = url
        events.append("goto")
        listeners["framenavigated"](page.main_frame)

    page.goto = goto
    context.new_page = new_page
    context.close = AsyncMock(side_effect=lambda: events.append("closed"))
    launch = AsyncMock(return_value=context)
    policy = replace(browser.XIAOHONGSHU_EGRESS, api_hosts=frozenset({"api.invalid"}))
    monkeypatch.setattr(browser, "XIAOHONGSHU_EGRESS", policy)

    flush = Mock()
    monkeypatch.setattr(policy.ledger, "flush", flush)
    network_exit = AsyncMock()
    driver_exit = AsyncMock()

    @asynccontextmanager
    async def network(selected):
        assert selected is policy
        try:
            yield "http://proxy.invalid"
        finally:
            await network_exit()
            selected.ledger.flush()
            events.append("released")

    @asynccontextmanager
    async def playwright():
        try:
            yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
        finally:
            await driver_exit()

    guard = AsyncMock(side_effect=lambda *_: events.append("guard"))
    monkeypatch.setattr(browser, "browser_network", network)
    monkeypatch.setattr(browser, "async_playwright", playwright)
    monkeypatch.setattr(browser, "install_browser_guard", guard)
    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", str(tmp_path / "protected"))
    (tmp_path / "protected").mkdir()
    config = SimpleNamespace(vault_path=tmp_path / "vault", browser_profile_dir=tmp_path / "dy")
    config.vault_path.mkdir()
    path = Path(os.environ["DOUYIN_SEDIMENT_XHS_PROFILE"])
    xhs_profile.prepare_profile(path)
    return SimpleNamespace(
        open=lambda: browser.open_browser(config, tmp_path / "state", headless=True),
        path=path,
        network_exit=network_exit,
        driver_exit=driver_exit,
        flush=flush,
        events=events,
        launch=launch,
        guard=guard,
        context=context,
        listeners=listeners,
        page=page,
    )


def test_open_close(setup):
    b = setup.open()
    try:
        setup.guard.assert_awaited_once_with(setup.context, browser.XIAOHONGSHU_EGRESS)
        assert setup.launch.await_args.kwargs == dict(
            user_data_dir=os.environ["DOUYIN_SEDIMENT_XHS_PROFILE"],
            headless=True,
            service_workers="block",
            locale="zh-CN",
            viewport={"width": 1440, "height": 1000},
            **browser.proxy_options("http://proxy.invalid"),
        )
        assert b.navigate(URL) == 1
        b.scroll()
        setup.page.mouse.wheel.assert_awaited_once()
        snap = b.snapshot()
    finally:
        b.close()
    b.close()
    assert setup.events == ["guard", "goto", "closed", "released"]
    assert b.drain()[-1] == snap
    assert not b.drain()


def test_failed_open(setup):
    setup.guard.side_effect = RuntimeError("SYNTHETIC_TOKEN")
    with pytest.raises(RuntimeError):
        setup.open()
    assert setup.events == ["closed", "released"]


def test_response_order(setup):
    b = setup.open()
    gate = asyncio.Event()
    listeners = setup.listeners
    request = Mock(frame=setup.page.main_frame, method="GET", resource_type="xhr")
    slow = Mock(request=request, url="https://api.invalid" + COLLECT, status=200)

    async def body():
        await gate.wait()
        return {"success": True}

    slow.json = AsyncMock(side_effect=body)
    others = [
        Mock(request=request, url=url, status=429, json=AsyncMock())
        for url in ["https://api.invalid/other", "https://other.invalid" + COLLECT]
    ]

    async def emit():
        for response in [slow, *others]:
            listeners["response"](response)
        await asyncio.sleep(0)

    try:
        first = b.navigate(URL)

        async def start():
            listeners["request"](request)

        b._call(start())
        assert b.navigate(URL) > first
        b.drain()
        b._call(emit())
        snap = b.snapshot()

        async def release():
            listeners["response"](others[0])  # 等待期间新到的响应也要一起交出
            gate.set()

        # 正文没读完时 drain 不能先返回，否则调用方看不到后面的 429，会继续滚动。
        with ThreadPoolExecutor(1) as pool:
            drained = pool.submit(b.drain)
            try:
                with pytest.raises(TimeoutError):
                    drained.result(timeout=0.2)
            finally:
                b._call(release())
            events = drained.result(timeout=5)
    finally:
        b.close()
    assert events[0] == ObservedResponse(
        slow.url, "GET", "xhr", True, first, 200, {"success": True}
    )
    assert [event.status for event in events[1:3]] == [429, 429]
    assert events[3] == snap
    assert [event.status for event in events[4:]] == [429]
    for response in others:
        response.json.assert_not_called()


def test_drain_timeout_keeps_events(setup, monkeypatch):
    b = setup.open()
    request = Mock(frame=setup.page.main_frame, method="GET", resource_type="xhr")
    response = Mock(request=request, url="https://api.invalid/other", status=429)
    call = b._call

    async def emit():
        setup.listeners["response"](response)

    def late(coroutine, **kwargs):
        call(coroutine, **kwargs)
        raise TimeoutError

    try:
        call(emit())
        with monkeypatch.context() as patch:
            patch.setattr(b, "_call", late)
            with pytest.raises(TimeoutError):
                b.drain()
    finally:
        b.close()
    assert [event.status for event in b.drain()] == [429]


@pytest.mark.parametrize(
    ("host", "path", "readable"),
    [
        ("webapi.rednote.com", COLLECT, True),
        ("webapi.rednote.com", "/prefix" + COLLECT, True),
        ("webapi.rednote.com", "/api/sns/web/v2/user/me", False),
        ("webapi.rednote.com", COLLECT + "/", False),
        ("webapi.rednote.com", COLLECT + "/other", False),
        ("webapi.rednote.com", "/other?next=" + COLLECT, False),
        # 页面能连接的主机不等于工具能读取的主机。
        ("www.rednote.com", COLLECT, False),
        ("fe-platform-s10.rednotecdn.com", COLLECT, False),
        ("as.rednote.com", COLLECT, False),
        ("a.webapi.rednote.com", COLLECT, False),
    ],
)
def test_only_approved_api_host_exposes_collect_body(setup, monkeypatch, host, path, readable):
    b = setup.open()
    # 启动时用测试名单，收响应时换回真实名单。
    monkeypatch.setattr(browser, "XIAOHONGSHU_EGRESS", egress.XIAOHONGSHU_EGRESS)
    request = Mock(frame=setup.page.main_frame, method="GET", resource_type="xhr")
    body = {"success": True}
    response = Mock(
        request=request,
        url=f"https://{host}{path}",
        status=200,
        json=AsyncMock(return_value=body),
    )

    async def emit():
        setup.listeners["response"](response)
        await asyncio.sleep(0)

    try:
        b._call(emit())
    finally:
        b.close()
    (event,) = b.drain()
    assert event.status == 200
    assert event.body == (body if readable else None)
    if readable:
        response.json.assert_awaited_once_with()
    else:
        response.json.assert_not_called()


@pytest.mark.parametrize("logged", [True, False])
def test_wait(logged):
    clock = [0.0]
    snap = PageSnapshot(
        URL, {"user": {"userInfo": {"userId": "synthetic"}}}, not logged, None, None
    )
    fake = Mock()
    fake.snapshot.return_value = snap
    result = browser.wait_for_login(
        fake, 2, clock=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)
    )
    fake.navigate.assert_called_once_with(URL, timeout=2)
    assert result is logged
    assert clock[0] == (0.8 if logged else 2)


def test_navigation_ownership(setup):
    b = setup.open()
    popup = Mock()
    popup.main_frame.page = popup
    target = setup.page.main_frame
    listeners = setup.listeners

    def request(frame):
        return Mock(frame=frame, method="GET", resource_type="fetch")

    old = request(target)
    between = request(target)
    original = setup.page.goto

    async def goto(url, **kwargs):
        listeners["request"](between)
        await original(url, **kwargs)

    async def emit():
        other, current, unknown = request(popup.main_frame), request(target), request(target)
        listeners["request"](other)
        listeners["request"](current)
        for req in (old, between, other, unknown, current):
            listeners["response"](
                Mock(
                    request=req,
                    url="https://api.invalid" + COLLECT + "?user_id=synthetic",
                    status=200,
                    json=AsyncMock(
                        return_value={
                            "success": True,
                            "data": {"notes": [], "has_more": False, "cursor": ""},
                        }
                    ),
                )
            )
        listeners["response"](Mock(request=other, url=URL, status=429))

    async def start():
        listeners["request"](old)

    try:
        first = b.navigate(URL)
        b._call(start())
        setup.page.goto = goto
        second = b.navigate(URL + "/next")
        b._call(emit())
    finally:
        b.close()
    responses = [item for item in b.drain() if isinstance(item, ObservedResponse)]
    assert responses[-1].status == 429
    assert responses[0].navigation == first
    parsed = [
        read_collect_page(
            item, user_id="synthetic", api_hosts=frozenset({"api.invalid"}), navigation=second
        )
        for item in responses[:-1]
    ]
    assert parsed[:4] == [Rejection.NAVIGATION] * 4
    assert isinstance(parsed[4], CollectPage)


def test_deadline_after_second_snapshot():
    now = [0.0]
    snap = PageSnapshot(URL, {"user": {"userInfo": {"userId": "synthetic"}}}, False, None, None)

    def snapshot(**kwargs):
        if now[0]:
            now[0] += 0.3
        return snap

    fake = Mock()
    fake.snapshot.side_effect = snapshot
    assert not browser.wait_for_login(
        fake, 1, clock=lambda: now[0], sleep=lambda dt: now.__setitem__(0, now[0] + dt)
    )
    assert fake.snapshot.call_args_list[1].kwargs["timeout"] == pytest.approx(0.2)


@pytest.mark.parametrize("method", ["goto", "evaluate"])
def test_login_bounds_real_calls(setup, method):
    b = setup.open()
    cancelled = []
    snapshot = setup.page.evaluate.return_value

    async def slow(*args, **kwargs):
        try:
            await asyncio.sleep(0.2)
            return snapshot
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    setattr(setup.page, method, slow)
    try:
        assert not browser.wait_for_login(b, 0.05)
    finally:
        b.close()
    assert cancelled == [True]


def test_lock_busy(setup):
    lock = setup.path.with_name(setup.path.name + ".lock")
    with ThreadPoolExecutor(max_workers=1) as pool, xhs_profile.profile_lock(setup.path):
        result = pool.submit(setup.open)
        try:
            with pytest.raises(BlockingIOError):
                result.result(timeout=0.5)
        finally:
            with lock.open("a+") as probe, pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    setup.launch.assert_not_called()


@pytest.mark.parametrize("stage", ["open", "context", "driver", "proxy"])
@pytest.mark.parametrize("failure", ["error", "timeout"])
def test_cleanup_faults(setup, monkeypatch, caplog, stage, failure):
    monkeypatch.setattr(browser, "_CALL_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(browser, "_CLOSE_TIMEOUT", 0.05, raising=False)
    thread = []
    finished = []
    tasks = []

    async def faulty(*args):
        thread.append(threading.current_thread())
        tasks.append(asyncio.current_task())
        try:
            if failure == "error":
                raise RuntimeError("SYNTHETIC_TOKEN")
            await asyncio.sleep(0.2)
        finally:
            await asyncio.sleep(0.01)
            finished.append(True)

    {
        "open": setup.guard,
        "context": setup.context.close,
        "driver": setup.driver_exit,
        "proxy": setup.network_exit,
    }[stage].side_effect = faulty
    expected = TimeoutError if failure == "timeout" else RuntimeError
    if stage == "open":
        with pytest.raises(expected), closing(setup.open()):
            pass
    else:
        b = setup.open()
        with pytest.raises(expected):
            b.close()
        b.close()
    assert finished == [True]
    assert tasks[0].done()
    assert not thread[0].is_alive()
    setup.context.close.assert_awaited_once()
    setup.driver_exit.assert_awaited_once()
    setup.network_exit.assert_awaited_once()
    setup.flush.assert_called_once()
    lock = setup.path.with_name(setup.path.name + ".lock")
    with lock.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert "Task was destroyed but it is pending" not in caplog.text


def test_close_waits_for_cleanup(setup):
    b = setup.open()
    started = threading.Event()
    release = threading.Event()

    async def closing_context():
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.005)

    setup.context.close.side_effect = closing_context
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(b.close)
        try:
            assert started.wait(timeout=1)
            assert not b._closed
            second = pool.submit(b.close)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.03)
        finally:
            release.set()
        first.result(timeout=1)
        second.result(timeout=1)
    assert b._closed
    setup.flush.assert_called_once()


def test_blocking_cleanup_keeps_lock(setup, monkeypatch):
    monkeypatch.setattr(browser, "_CLOSE_TIMEOUT", 0.02)
    b = setup.open()
    release = threading.Event()
    order = []

    def block():
        assert release.wait(6)
        order.append("context")

    setup.context.close.side_effect = block
    setup.driver_exit.side_effect = lambda: order.append("driver")
    setup.network_exit.side_effect = lambda: order.append("proxy")
    b._locks.callback(order.append, "unlock")
    try:
        with pytest.raises(TimeoutError):
            b.close()
        assert b._thread.is_alive()
        with pytest.raises(BlockingIOError), xhs_profile.profile_lock(setup.path, blocking=False):
            pytest.fail("清理未完成时目录锁已释放")
    finally:
        release.set()
        b._thread.join(timeout=2)
    assert not b._thread.is_alive()
    assert order == ["context", "driver", "proxy", "unlock"]
    with xhs_profile.profile_lock(setup.path, blocking=False):
        assert b._closed


def test_equivalent_favorites(setup):
    user = "a" * 24
    url = favorites_url(user)
    bare = url.split("?")[0]
    frame = setup.page.main_frame
    b = setup.open()

    async def visit(address):
        frame.url = address
        setup.listeners["framenavigated"](frame)
        req = Mock(frame=frame, method="GET", resource_type="xhr")
        setup.listeners["request"](req)
        body = {"success": True, "data": {"notes": [], "has_more": False, "cursor": ""}}
        setup.listeners["response"](
            Mock(
                request=req,
                status=200,
                json=AsyncMock(return_value=body),
                url=f"https://api.invalid{COLLECT}?user_id={user}",
            )
        )

    with closing(b):
        first = b.navigate(url)
        tagged = url + "&xsec_token=SYNTHETIC_TOKEN&xsec_source=web"
        for address in (bare, url, tagged, favorites_url("b" * 24), bare):
            b._call(visit(address))
        second = b.navigate(url)
        b._call(visit(bare))
    responses = [item for item in b.drain() if isinstance(item, ObservedResponse)]
    assert [item.navigation for item in responses] == [first, first, first, 0, 0, second]
    assert second > first
    assert isinstance(
        read_collect_page(
            responses[0], user_id=user, navigation=first, api_hosts=frozenset({"api.invalid"})
        ),
        CollectPage,
    )


@pytest.mark.parametrize("expected", [TimeoutError, RuntimeError])
def test_driver_entry(setup, monkeypatch, expected):
    monkeypatch.setattr(browser, "_CALL_TIMEOUT", 0.05)
    threads = []

    async def start():
        threads.append(threading.current_thread())
        if expected is TimeoutError:
            await asyncio.Event().wait()
        raise RuntimeError("SYNTHETIC_TOKEN")

    driver = SimpleNamespace(__aenter__=start, __aexit__=setup.driver_exit)
    monkeypatch.setattr(browser, "async_playwright", lambda: driver)
    with pytest.raises(expected):
        setup.open()
    setup.driver_exit.assert_awaited_once()
    setup.network_exit.assert_awaited_once()
    setup.flush.assert_called_once()
    assert not threads[0].is_alive()
    with xhs_profile.profile_lock(setup.path, blocking=False):
        setup.launch.assert_not_called()

