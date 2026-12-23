import sqlite3
from dataclasses import replace
from stat import S_IMODE

import pytest

from douyin_wiki import xhs_refresh as refresh
from douyin_wiki.adapters.xiaohongshu_favorites import (
    ObservedResponse,
    PageSnapshot,
    account_key,
    favorites_url,
)
from douyin_wiki.xhs_inventory import StopReason as R
from douyin_wiki.xhs_inventory import open_xhs_state, read_pause
from douyin_wiki.xhs_refresh import OperationBusy, Status, operation_lock

USER = "a" * 24
OTHER = "b" * 24
HOST = "api.example.invalid"
EXPLORE = "https://www.rednote.com/explore"
TOKEN, SIG, COOKIE = "SYNTHETIC_TOKEN", "SYNTHETIC_SIG", "SYNTHETIC_COOKIE"


def snapshot(user=USER, url=EXPLORE):
    state = {"user": {"userInfo": {"userId": user}}, "cookie": COOKIE}
    return PageSnapshot(url, state, False, "fav", "note", current_page_user_id=user)


def page(i=1, more=True):
    cursor = "" if i == 1 else str(i - 1)
    url = f"https://{HOST}/api/sns/web/v2/note/collect/page?user_id={USER}&cursor={cursor}"
    note = {
        "note_id": f"{i:024x}",
        "xsec_token": TOKEN,
        "image_list": [{"url": f"https://example.invalid/?sign={SIG}"}],
    }
    data = {"notes": [note], "cursor": str(i), "has_more": more}
    return ObservedResponse(url, "GET", "xhr", True, 2, 200, {"success": True, "data": data})


def http(status, host="xiaohongshu.com"):
    return replace(
        page(),
        status=status,
        url=f"https://{host}/asset?sign={SIG}",
        main_frame=False,
        navigation=0,
    )


SIGNALS = {
    R.VERIFICATION: (http(461), "小红书要求安全验证"),
    R.RATE_LIMIT: (http(429), "小红书限制了访问频率"),
    R.EXPIRED: (replace(snapshot(), login_modal_visible=True), "小红书登录已失效"),
    R.PERMISSION: (http(403), "小红书要求安全验证"),
    R.ACCOUNT_CHANGED: (snapshot(OTHER), "清点中途换了小红书账号"),
}


class Browser:
    def __init__(self, root):
        self.root = root
        self.path = root / "list.md"
        self.queue = []
        self.events = {
            "explore": [snapshot()],
            "favorites": [],
            "first": [page()],
            "scroll": [page(2, False)],
            "close": [],
        }
        self.urls = []
        self.scrolls = self.opens = self.closes = 0
        self.now = 1000000000
        self.waits = []
        self.login = snapshot()
        self.profile = snapshot(USER, favorites_url(USER))
        self.fail = False

    def factory(self):
        self.opens += 1
        if self.fail:
            raise RuntimeError(COOKIE)
        return self

    def navigate(self, url):
        self.urls.append(url)
        self.queue.extend(self.events["explore" if url == EXPLORE else "favorites"])
        return len(self.urls)

    def snapshot(self):
        if len(self.urls) == 1:
            self.queue.append(self.login)
            return self.login
        self.queue.extend(self.events.pop("first", []))
        self.queue.append(self.profile)
        return self.profile

    def scroll(self):
        self.scrolls += 1
        self.queue.extend(self.events["scroll"])

    def close(self):
        self.closes += 1
        self.queue.extend(self.events["close"])

    def drain(self):
        events, self.queue = self.queue, []
        return events

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds

    def run(self, resume=False, limit=10):
        return refresh.refresh_xhs(
            self.root,
            self.path,
            self.root / "list.lock",
            browser_factory=self.factory,
            resume=resume,
            limit=limit,
            api_hosts=frozenset({HOST}),
            clock=lambda: self.now,
            sleep=self.sleep,
            uniform=lambda low, high: (low + high) / 2,
        )

    def rows(self, table):
        with open_xhs_state(self.root).connect() as conn:
            return list(map(tuple, conn.execute(f"SELECT * FROM {table}")))

    def pause(self):
        return read_pause(open_xhs_state(self.root))


@pytest.fixture
def browser(tmp_path):
    return Browser(tmp_path)


@pytest.mark.parametrize("reason", SIGNALS)
@pytest.mark.parametrize(
    "stage,count,actions",
    [
        ("explore", 0, (1, 0)),
        ("favorites", 0, (2, 0)),
        ("first", 0, (2, 0)),
        ("scroll", 1, (2, 1)),
        ("close", 2, (2, 1)),
    ],
)
def test_pause_order(browser, stage, count, actions, reason):
    event, alert = SIGNALS[reason]
    browser.events[stage] = ([snapshot()] if stage == "explore" else []) + [event, page(count + 1)]
    result = browser.run()
    assert result.status is Status.PAUSED and result.pause_reason is reason
    assert result.read == result.new == count and not result.complete and result.can_continue
    assert (len(browser.urls), browser.scrolls) == actions
    assert browser.closes == 1 and not browser.queue
    assert browser.pause().reason is reason
    assert browser.rows("xhs_runs")[0][3:] == ("partial", reason.value, count)
    text = browser.path.read_text()
    assert alert in text
    ids = {f"{i:024x}" for i in range(1, count + 1)}
    for table in ("xhs_notes", "xhs_tokens"):
        assert {row[0] for row in browser.rows(table)} == ids
    assert all(key in text for key in ids) and f"{count + 1:024x}" not in text
    if reason is R.ACCOUNT_CHANGED:
        assert (
            "> [!danger] ⏸ 已暂停：清点中途换了小红书账号\n"
            f"> 换号前读到的 {count} 条已保存，换号之后的内容没有写入。"
            "请换回原来的账号登录，然后对 Codex 说「继续刷新小红书清单」。v0.4.0 不支持换绑。"
        ) in text


@pytest.mark.parametrize(
    "first,second", [(R.PERMISSION, R.RATE_LIMIT), (R.RATE_LIMIT, R.PERMISSION)]
)
def test_first_signal(browser, first, second, caplog):
    browser.events["favorites"] = [SIGNALS[first][0], SIGNALS[second][0], page()]
    assert browser.run().pause_reason is first
    assert browser.pause().reason is first and not browser.rows("xhs_notes")
    assert second.value in caplog.text and SIG not in caplog.text


@pytest.mark.parametrize(
    "event,reason",
    [
        (http(471, "www.xiaohongshu.com"), R.VERIFICATION),
        (http(401, HOST), R.PERMISSION),
        (http(406), R.PERMISSION),
        (replace(snapshot(), verification_visible=True), R.VERIFICATION),
        (snapshot(None, EXPLORE + "/website-login/"), R.EXPIRED),
        (replace(snapshot(None), login_modal_visible=True), R.EXPIRED),
        *[
            (replace(page(), body={"success": False, "code": code}), reason)
            for code, reason in [
                (-100, R.EXPIRED),
                (-101, R.EXPIRED),
                (-104, R.PERMISSION),
                (300012, R.PERMISSION),
            ]
        ],
    ],
)
def test_signals(browser, event, reason):
    browser.events["explore"] = [event]
    if reason is R.EXPIRED:
        assert browser.run().status is Status.NOT_LOGGED_IN
        assert browser.pause() is None and not browser.rows("xhs_runs")
        assert not browser.path.exists()
        return
    assert browser.run().pause_reason is reason
    assert browser.pause().account_key is None
    assert not browser.path.exists()


def test_complete(browser):
    browser.events["explore"] += [http(403, "example.invalid"), http(429, "notxiaohongshu.com")]
    result = browser.run()
    assert result.status is Status.UPDATED and result.complete and not result.can_continue
    assert result.read == result.new == 2
    assert browser.urls == [EXPLORE, favorites_url(USER)]
    assert browser.pause() is None and "[!" not in browser.path.read_text()


def paused(root):
    b = Browser(root)
    b.events["scroll"] = [http(429)]
    assert b.run().status is Status.PAUSED
    assert b.pause().account_key == account_key(USER)
    return b.pause()


@pytest.mark.parametrize(
    "mode", ["success", "signal", "start", "logout", "ownership", "structure", "mismatch"]
)
def test_resume(browser, mode):
    previous = paused(browser.root)
    before = browser.path.read_text()
    assert browser.run().pause_reason is R.RATE_LIMIT and browser.opens == 0
    browser.now += 100
    if mode == "signal":
        browser.events["favorites"] = [http(461)]
    if mode == "start":
        browser.fail = True
    if mode == "logout":
        browser.login = snapshot(None)
    if mode == "ownership":
        browser.profile = snapshot()
    if mode == "structure":
        browser.events["first"] = [replace(page(), body={"success": True})]
    if mode == "mismatch":
        browser.events["explore"] = [snapshot(OTHER)]
        browser.login = snapshot(OTHER)
        notes, tokens = browser.rows("xhs_notes"), browser.rows("xhs_tokens")
        other_page = page()
        other_page.body["data"]["notes"][0]["xsec_token"] = "SYNTHETIC_OTHER_TOKEN"
        browser.events["first"] = [replace(other_page, url=other_page.url.replace(USER, OTHER))]
    result = browser.run(True)
    if mode == "success":
        assert result.status is Status.UPDATED and browser.pause() is None and result.new == 1
        assert "[!" not in browser.path.read_text()
        return
    if mode in ("signal", "logout"):
        assert result.status is (Status.PAUSED if mode == "signal" else Status.NOT_LOGGED_IN)
        assert browser.pause().reason is (R.VERIFICATION if mode == "signal" else R.EXPIRED)
        assert browser.pause().created_at != previous.created_at
    else:
        assert browser.pause() == previous
    after = browser.path.read_text()
    expected = before
    if mode == "signal":
        assert before.count("🆕 ") == 1
        expected = before.replace("🆕 ", "", 1)
    assert after.split("## ")[1:] == expected.split("## ")[1:]
    assert len(browser.rows("xhs_tokens")) == len(browser.rows("xhs_notes")) == 1
    if mode in ("ownership", "structure"):
        assert result.status is Status.PAGE_UNCONFIRMED and browser.scrolls == 0
        assert (
            "页面结构可能已变化" if mode == "structure" else "确认不了这是本人的收藏页"
        ) in after
        assert 15 <= sum(browser.waits) <= 16
    if mode == "mismatch":
        assert browser.urls == [EXPLORE]
        assert browser.rows("xhs_notes") == notes and browser.rows("xhs_tokens") == tokens
        assert result.status is Status.ACCOUNT_MISMATCH and "当前登录的不是之前绑定的账号" in after
    if mode == "start":
        assert result.status is Status.START_FAILED
    if mode in ("start", "logout"):
        assert before == after


def test_logged_out(browser):
    browser.login = snapshot(None)
    assert browser.run().status is Status.NOT_LOGGED_IN
    assert not browser.path.exists() and browser.pause() is None


def test_lock(browser, monkeypatch):
    def check_busy():
        with (
            pytest.raises(OperationBusy, match="小红书清点正在进行，请等这次结束"),
            operation_lock(browser.root),
        ):
            pytest.fail()
        for resume in (True, False):
            second = Browser(browser.root)
            assert second.run(resume).status is Status.BUSY
            assert second.opens == 0

    with operation_lock(browser.root):
        check_busy()
        assert browser.run().status is Status.BUSY and browser.opens == 0
        path = browser.root / "xiaohongshu" / "operation.lock"
        assert (
            S_IMODE(path.stat().st_mode) == 0o600 and S_IMODE(path.parent.stat().st_mode) == 0o700
        )

    def write(*args, **kwargs):
        check_busy()
        raise ValueError("synthetic")

    monkeypatch.setattr(refresh, "write_xhs_checklist", write)
    with pytest.raises(ValueError, match="synthetic"):
        browser.run()
    with operation_lock(browser.root):
        pass


def test_link(browser):
    directory = browser.root / "xiaohongshu"
    directory.mkdir()
    (directory / "operation.lock").symlink_to(browser.root / "target")
    with pytest.raises(OSError), operation_lock(browser.root):
        pytest.fail()
    assert not (browser.root / "target").exists()


@pytest.mark.parametrize(
    "status",
    [Status.UPDATED, Status.PARTIAL, Status.PAUSED, Status.PAGE_UNCONFIRMED, Status.START_FAILED],
)
def test_private_data(browser, caplog, status):
    browser.profile = snapshot(url=favorites_url(USER) + "&xsec_token=" + TOKEN)
    if status is Status.START_FAILED:
        browser.fail = True
    if status is Status.PAUSED:
        browser.events["scroll"] = [http(429)]
    if status is Status.PAGE_UNCONFIRMED:
        browser.events["first"] = [replace(page(), body=COOKIE)]
    result = browser.run(limit=1 if status is Status.PARTIAL else 10)
    assert result.status is status
    output = repr(result) + caplog.text + repr(browser.pause())
    if browser.path.exists():
        output += browser.path.read_text()
    for table in ("xhs_runs", "xhs_meta", "xhs_pause", "xhs_binding", "xhs_notes"):
        output += repr(browser.rows(table))
    assert all(secret not in output for secret in (TOKEN, SIG, COOKIE))
    if result.read:
        assert browser.rows("xhs_tokens")[0][1] == TOKEN


def test_pause_transaction(browser):
    with open_xhs_state(browser.root).connect() as conn:
        conn.execute(
            "CREATE TRIGGER reject_pause BEFORE INSERT ON xhs_pause "
            "BEGIN SELECT RAISE(ABORT,'synthetic'); END"
        )
    browser.events["scroll"] = [http(403)]
    with pytest.raises(sqlite3.IntegrityError):
        browser.run()
    for table in ("xhs_binding", "xhs_notes", "xhs_runs", "xhs_tokens", "xhs_pause"):
        assert not browser.rows(table)
    assert not browser.path.exists()


def test_scroll_snapshot_switch(browser):
    browser.events["scroll"] = []
    original = browser.snapshot

    def current():
        if browser.scrolls:
            browser.profile = snapshot(OTHER)
        return original()

    browser.snapshot = current
    browser.events["close"] = [page(2, False)]
    result = browser.run()
    assert result.pause_reason is R.ACCOUNT_CHANGED and result.read == 1
    assert browser.scrolls == 1 and len(browser.rows("xhs_notes")) == 1


def test_wait_and_stall(browser):
    browser.events["scroll"] = []
    assert browser.run().status is Status.PARTIAL
    assert browser.waits == [0.8, 3.5, 3.5, 3.5]
    assert browser.rows("xhs_runs")[0][4] == "stalled"


def test_same_batch_before_and_after(browser):
    browser.events["favorites"] = [
        browser.profile, page(), http(429), page(2, False),
    ]
    result = browser.run()
    assert result.pause_reason is R.RATE_LIMIT and result.read == 1
    assert browser.rows("xhs_notes")[0][0] == f"{1:024x}"
    assert len(browser.rows("xhs_tokens")) == 1


@pytest.mark.parametrize("first", ["login", "logout", "refresh", "resume"])
@pytest.mark.parametrize("second", ["login", "logout", "refresh", "resume"])
def test_operation_pairs(browser, first, second):
    def contend():
        if second in ("login", "logout"):
            with pytest.raises(OperationBusy), operation_lock(browser.root):
                pytest.fail()
        else:
            other = Browser(browser.root)
            assert other.run(second == "resume").status is Status.BUSY
            assert other.opens == 0

    if first in ("login", "logout"):
        with operation_lock(browser.root):
            contend()
    else:
        original = browser.close

        def close():
            contend()
            original()

        browser.close = close
        assert browser.run(first == "resume").status is Status.UPDATED


def test_signal_during_wait(browser):
    browser.events["scroll"] = []
    advance = browser.sleep

    def wait(seconds):
        advance(seconds)
        if browser.scrolls:
            browser.queue.extend([http(429), page(2, False)])

    browser.sleep = wait
    result = browser.run()
    assert result.pause_reason is R.RATE_LIMIT and result.read == 1
    assert browser.waits == [0.8, 3.5] and browser.scrolls == 1


def test_total_timeout(browser):
    browser.events["scroll"] = []
    advance = browser.sleep

    def wait(seconds):
        advance(1800 if browser.scrolls else seconds)

    browser.sleep = wait
    assert browser.run().status is Status.PARTIAL
    assert browser.rows("xhs_runs")[0][4] == "timeout" and browser.scrolls == 1


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("event", [
    snapshot(None, EXPLORE + "/website-login/"),
    replace(snapshot(None), login_modal_visible=True),
    replace(page(), body={"success": False, "code": -100}),
    replace(page(), body={"success": False, "code": -101}),
])
def test_expired_before_identity(browser, resume, event):
    if resume:
        previous = paused(browser.root)
        browser.now += 100
    else:
        browser.path.write_bytes(b"# synthetic\r\n")
    before = browser.path.read_bytes()
    runs = browser.rows("xhs_runs")
    browser.events["explore"] = [event, snapshot(), page()]
    result = browser.run(resume)
    assert result.status is Status.NOT_LOGGED_IN and browser.urls == [EXPLORE]
    assert browser.rows("xhs_runs") == runs and browser.path.read_bytes() == before
    if resume:
        assert browser.pause().reason is R.EXPIRED
        assert browser.pause().account_key == previous.account_key
        assert browser.pause().created_at != previous.created_at
    else:
        assert browser.pause() is None


@pytest.mark.parametrize("reason", [R.PERMISSION, R.RATE_LIMIT, R.VERIFICATION])
def test_early_pause_existing_list(browser, reason):
    browser.path.write_text("# synthetic\n")
    event, alert = SIGNALS[reason]
    browser.events["explore"] = [event]
    assert browser.run().pause_reason is reason
    assert browser.pause().account_key is None and alert in browser.path.read_text()


def test_snapshot_event_order(browser):
    browser.events["scroll"] = []
    original = browser.snapshot

    def capture():
        if not browser.scrolls:
            return original()
        browser.queue.append(page(2))
        browser.profile = snapshot(OTHER)
        current = original()
        browser.queue.extend([page(3, False), http(429)])
        return current

    browser.snapshot = capture
    result = browser.run()
    assert result.pause_reason is R.ACCOUNT_CHANGED and result.read == 2
    assert browser.pause().reason is R.ACCOUNT_CHANGED
    expected = {f"{i:024x}" for i in (1, 2)}
    for table in ("xhs_notes", "xhs_tokens"):
        assert {row[0] for row in browser.rows(table)} == expected
    text = browser.path.read_text()
    assert all(key in text for key in expected) and f"{3:024x}" not in text


def test_checklist_error_keeps_pause(browser, monkeypatch):
    previous = paused(browser.root)

    def fail(*args, **kwargs):
        assert browser.pause() == previous
        raise OSError("synthetic")

    monkeypatch.setattr(refresh, "write_xhs_checklist", fail)
    with pytest.raises(OSError, match="synthetic"):
        browser.run(True)
    restarted = Browser(browser.root)
    assert restarted.pause() == previous
    assert restarted.run().status is Status.PAUSED and restarted.opens == 0


@pytest.mark.parametrize("signal", [False, True])
def test_timeout_before_last_page(browser, signal):
    browser.events["scroll"] = []
    advance = browser.sleep

    def wait(seconds):
        advance(1800 if browser.scrolls else seconds)
        if browser.scrolls:
            browser.queue.append(page(2, False))
            if signal:
                browser.queue.append(http(429))

    browser.sleep = wait
    result = browser.run()
    assert result.read == 1 and not result.complete
    assert result.status is (Status.PAUSED if signal else Status.PARTIAL)
    assert browser.rows("xhs_runs")[0][3:] == ("partial", "rate_limit" if signal else "timeout", 1)


@pytest.mark.parametrize("method,count", [
    ("navigate", 0), ("snapshot", 1), ("scroll", 1), ("drain", 1), ("close", 2),
])
@pytest.mark.parametrize("resume", [False, True])
def test_browser_exception(browser, caplog, method, count, resume):
    previous = paused(browser.root) if resume else None
    original = getattr(browser, method)
    if method != "close":
        browser.events["scroll"] = []

    def fail(*args):
        if method in ("snapshot", "drain") and (not browser.scrolls or browser.closes):
            return original(*args)
        if method == "close":
            original()
        raise RuntimeError(COOKIE)

    setattr(browser, method, fail)
    result = browser.run(resume)
    with operation_lock(browser.root):
        assert browser.closes == 1 and not browser.queue
    assert result.status is Status.BROWSER_FAILED and not result.complete
    assert result.read == count and browser.pause() == previous
    text = browser.path.read_text() if browser.path.exists() else ""
    output = repr(result) + caplog.text + text + repr(browser.pause())
    assert all(secret not in output for secret in (COOKIE, SIG, TOKEN))
    if count:
        assert browser.rows("xhs_runs")[-1][3:] == ("partial", "browser_error", count)
        assert len(browser.rows("xhs_tokens")) == len(browser.rows("xhs_notes")) == count
        assert (
            "> [!warning] ⏳ 还没读完\n"
            f"> 已读 {count} 条，专用浏览器中途出错，先停下了。\n"
            "> 对 Codex 说「继续刷新小红书清单」接着读。已勾选的不受影响。"
        ) in text
    else:
        assert len(browser.rows("xhs_runs")) == int(resume)


@pytest.mark.parametrize("early", [True, False])
def test_exception_close_drain_pause(browser, early, caplog):
    browser.events["scroll"] = [http(429)] if early else []
    browser.events["close"] = [http(461), page(2, False)]
    original = browser.close

    def fail_close():
        original()
        raise RuntimeError(COOKIE)

    def fail_scroll():
        raise RuntimeError(COOKIE)

    browser.close = fail_close
    if not early:
        browser.scroll = fail_scroll
    result = browser.run()
    assert result.status is Status.PAUSED and result.read == 1
    assert result.pause_reason is (R.RATE_LIMIT if early else R.VERIFICATION)
    assert browser.pause().reason is result.pause_reason
    assert not browser.queue and len(browser.rows("xhs_notes")) == 1
    assert COOKIE not in caplog.text + repr(result) + browser.path.read_text()


@pytest.mark.parametrize("paused_first", [False, True])
def test_final_drain_failure(browser, paused_first, caplog):
    original = browser.drain
    if paused_first:
        browser.events["scroll"] = [http(429)]

    def drain():
        if browser.closes:
            raise RuntimeError(COOKIE)
        return original()

    browser.drain = drain
    result = browser.run()
    assert not result.complete
    if paused_first:
        assert result.status is Status.PAUSED and browser.pause().reason is R.RATE_LIMIT
        assert result.read == 1
    else:
        assert result.status is Status.BROWSER_FAILED and result.read == 2
    assert COOKIE not in caplog.text + repr(result) + browser.path.read_text()
    with operation_lock(browser.root):
        assert browser.closes == 1


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("stage,code,reason", [
    ("explore", 429, R.RATE_LIMIT),
    ("close", 461, R.VERIFICATION),
    ("explore", 403, R.PERMISSION),
])
def test_login_redirect_then_pause(browser, resume, stage, code, reason):
    if resume:
        initial = Browser(browser.root)
        initial.events["scroll"] = [SIGNALS[R.EXPIRED][0]]
        assert initial.run().pause_reason is R.EXPIRED
        browser.now += 100
    browser.events["explore"] = [snapshot(None, EXPLORE + "/website-login/")]
    browser.events[stage].extend([http(code), snapshot(), page(), http(471)])
    result = browser.run(resume)
    assert result.status is Status.PAUSED and result.pause_reason is reason
    assert result.read == 0 and browser.urls == [EXPLORE] and not browser.waits
    assert browser.closes == 1 and not browser.queue
    assert browser.pause().reason is reason and browser.pause().account_key is None
    assert browser.rows("xhs_runs")[-1][3:] == ("partial", reason.value, 0)
    assert browser.path.exists() is resume


def test_early_pause_only_changes_alert(browser):
    paused(browser.root)
    text = browser.path.read_text().replace("- [ ] 🆕", "- [x] 🆕")
    text = text.replace(" ^xhs", " // 用户备注 ^xhs").rstrip("\n")
    assert "更新于" in text and "- [x] 🆕" in text and "用户备注" in text
    before = text.replace("\n", "\r\n").encode()
    browser.path.write_bytes(before)
    browser.events["explore"] = [http(461)]
    assert browser.run(True).pause_reason is R.VERIFICATION
    after = browser.path.read_bytes()
    assert "小红书要求安全验证".encode() in after
    assert "小红书限制了访问频率".encode() not in after
    assert after.split(b"\r\n", 3)[::3] == before.split(b"\r\n", 3)[::3]


@pytest.mark.parametrize("signal", [False, True])
def test_timeout_inside_drain(browser, signal):
    start = browser.now
    original = browser.drain
    browser.events["scroll"] = []
    advance = browser.sleep

    def wait(seconds):
        if browser.scrolls:
            browser.now = start + 1799.999
            browser.queue.append(page(2, False))
            if signal:
                browser.queue.append(http(429))
        else:
            advance(seconds)

    def drain():
        events = original()
        if browser.now == start + 1799.999:
            browser.now = start + 1800.001
        return events

    browser.sleep = wait
    browser.drain = drain
    result = browser.run()
    assert result.status is (Status.PAUSED if signal else Status.PARTIAL)
    assert result.read == 1 and not result.complete
    assert browser.rows("xhs_runs")[0][3:] == ("partial", "rate_limit" if signal else "timeout", 1)
    assert len(browser.rows("xhs_notes")) == len(browser.rows("xhs_tokens")) == 1


@pytest.mark.parametrize("reason", [R.PERMISSION, R.RATE_LIMIT, R.VERIFICATION])
def test_early_pause_missing_list_and_lock_dir(browser, reason):
    missing = browser.root / "absent"
    browser.path = missing / "list.md"
    browser.events["explore"] = [SIGNALS[reason][0]]
    result = refresh.refresh_xhs(
        browser.root,
        browser.path,
        missing / "list.lock",
        browser_factory=browser.factory,
        limit=10,
        api_hosts=frozenset({HOST}),
        clock=lambda: browser.now,
        sleep=browser.sleep,
        uniform=lambda low, high: (low + high) / 2,
    )
    assert result.status is Status.PAUSED and result.pause_reason is reason
    assert browser.pause().reason is reason
    assert not missing.exists()


@pytest.mark.parametrize("host", ["rednote.com", "www.rednote.com", "webapi.rednote.com"])
@pytest.mark.parametrize("status,reason", [
    (461, R.VERIFICATION), (471, R.VERIFICATION), (429, R.RATE_LIMIT),
    (401, R.PERMISSION), (403, R.PERMISSION), (406, R.PERMISSION),
])
def test_rednote_pause(browser, host, status, reason):
    browser.events["explore"] = [http(status, host)]
    result = browser.run()
    assert result.status is Status.PAUSED and result.pause_reason is reason
    assert browser.pause().reason is reason
    assert browser.urls == [EXPLORE] and browser.scrolls == 0
    assert browser.opens == browser.closes == 1


@pytest.mark.parametrize("host", ["notrednote.com", "rednote.com.example.invalid"])
def test_rednote_lookalike(browser, host):
    browser.events["explore"] += [http(code, host) for code in (461, 471, 429, 401, 403, 406)]
    assert browser.run().status is Status.UPDATED
    assert browser.pause() is None


def test_old_site_stops_before_profile(browser):
    browser.login = snapshot(url="https://www.xiaohongshu.com/explore")
    assert browser.run().status is Status.NOT_LOGGED_IN
    assert browser.urls == [EXPLORE]


@pytest.mark.parametrize("change", [
    {"initial_state": None}, {"login_button_visible": True},
    {"initial_state": None, "login_button_visible": True},
])
def test_favorites_page_without_the_account_is_not_confirmed(browser, change):
    browser.profile = replace(browser.profile, **change)
    result = browser.run()
    assert result.status is Status.PAGE_UNCONFIRMED and result.read == 0
    assert browser.scrolls == 0


@pytest.mark.parametrize("change", [{"login_button_visible": True}, {"guest": True}])
@pytest.mark.parametrize("stage", ["scroll", "close"])
def test_logout_after_confirmation_pauses_and_drops_later_pages(browser, change, stage):
    logged_out = replace(browser.profile, initial_state=None, **change)
    browser.events["scroll"] = []
    browser.events[stage] = [logged_out, page(2, False)]
    result = browser.run()
    assert result.status is Status.PAUSED and result.pause_reason is R.EXPIRED
    assert result.read == 1
    assert stage == "close" or browser.scrolls == 1
    assert browser.pause().reason is R.EXPIRED
