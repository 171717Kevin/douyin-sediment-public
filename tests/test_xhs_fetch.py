from datetime import datetime
from unittest.mock import Mock

import pytest

from douyin_wiki import xhs_inventory as inv
from douyin_wiki.adapters.xiaohongshu_browser import NotePage
from douyin_wiki.adapters.xiaohongshu_favorites import ObservedResponse, account_key
from douyin_wiki.errors import (
    CollectionPausedError,
    ImportPreparationStopped,
    VideoUnavailableError,
)
from douyin_wiki.xhs_fetch import XhsPaused, fetch_note
from douyin_wiki.xhs_refresh import OperationBusy, operation_lock
from tests.test_xhs_note import ID, OWNER, html

NOW = 1750000000
TOKEN = "SYNTHETIC_TOKEN"


def stamp(offset=0):
    return datetime.fromtimestamp(NOW + offset).astimezone().isoformat()


@pytest.fixture
def job(tmp_path):
    db = inv.open_xhs_state(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO xhs_binding VALUES (1, ?, ?)", (account_key(OWNER), stamp()))
        conn.execute("INSERT INTO xhs_tokens VALUES (?, ?, ?)", (ID, TOKEN, stamp()))
    browser = Mock()
    browser.open_note.return_value = NotePage(200, TOKEN, html())
    browser.drain.return_value = []

    def download(note):
        browser.close.assert_called_once()
        with pytest.raises(OperationBusy), operation_lock(tmp_path):
            pytest.fail()
        return note.title

    options = dict(
        browser_factory=Mock(return_value=browser),
        api_hosts=frozenset(),
        clock=lambda: NOW,
        sleep=Mock(),
        uniform=lambda a, b: 10,
        before_open=Mock(),
        download=download,
    )
    return db, browser, options, lambda: fetch_note(tmp_path, ID, **options)


def test_fetch(job):
    db, browser, opts, run = job
    inv.set_last_open(db, NOW - 3)
    note, result = run()
    assert result == note.title and inv.last_open(db) == NOW
    assert opts["before_open"].call_count == 2
    assert [call.args[0] for call in opts["sleep"].call_args_list] == [7, 2]
    assert TOKEN in browser.open_note.call_args.args[0]


@pytest.mark.parametrize("second", [True, False])
def test_stop(job, second):
    db, browser, opts, run = job
    opts["before_open"].side_effect = ([None] if second else []) + [ImportPreparationStopped()]
    with pytest.raises(ImportPreparationStopped):
        run()
    assert browser.close.call_count == int(second)
    browser.open_note.assert_not_called()
    assert inv.last_open(db) is None


@pytest.mark.parametrize("status,reason", [(429, "rate_limit"), (461, "captcha"), (403, "captcha")])
def test_close_signal_wins(job, status, reason, caplog):
    db, browser, opts, run = job
    event = ObservedResponse(
        "https://www.rednote.com/?s=SYNTHETIC_SIG", "GET", "document", True, 1, status, None
    )
    browser.open_note.side_effect = RuntimeError(TOKEN)
    browser.close.side_effect = RuntimeError(TOKEN)
    browser.drain.return_value = [event]
    for _ in range(2):
        with pytest.raises(XhsPaused) as exc:
            run()
        assert exc.value.reason == reason
        assert "SYNTHETIC" not in repr(exc.value) + caplog.text + repr(event)
    assert inv.read_pause(db) and inv.last_open(db) == NOW
    opts["browser_factory"].assert_called_once()


@pytest.mark.parametrize(
    "source,reason",
    [
        ("", "page_changed"),
        (html(guest=True), "login"),
        (html(owner="c" * 24), "account"),
    ],
)
def test_document(job, source, reason):
    db, browser, opts, run = job
    browser.open_note.return_value = NotePage(404, TOKEN, source)
    with pytest.raises(XhsPaused) as exc:
        run()
    assert exc.value.reason == reason
    assert bool(inv.read_pause(db)) == (reason == "login")


def test_expired(job):
    db, browser, opts, run = job
    browser.open_note.return_value = NotePage(410, TOKEN, html(None))
    with pytest.raises(VideoUnavailableError):
        run()
    with db.connect() as conn:
        conn.execute("UPDATE xhs_tokens SET fetched_at=?", (stamp(-86401),))
    with pytest.raises(XhsPaused) as exc:
        run()
    assert exc.value.token_time == stamp(-86401)
    opts["clock"] = lambda: NOW + 20
    with pytest.raises(XhsPaused, match="link_expired"):
        run()
    assert inv.note_token(db, ID) == ("", stamp())
    with db.connect() as conn:
        conn.execute("INSERT INTO xhs_runs(started_at,outcome) VALUES (?, 'complete')", (stamp(1),))
    with pytest.raises(VideoUnavailableError, match="收藏页里已经找不到"):
        run()
    assert browser.open_note.call_count == 2


def test_busy_and_download(job, tmp_path):
    db, browser, opts, run = job
    with operation_lock(tmp_path), pytest.raises(XhsPaused, match="busy"):
        run()
    opts["download"] = Mock(side_effect=CollectionPausedError("captcha"))
    with pytest.raises(XhsPaused, match="captcha"):
        run()
    assert inv.read_pause(db).reason == inv.StopReason.VERIFICATION


@pytest.mark.parametrize("stage", ["factory", "open_note", "snapshot", "close"])
def test_browser_failure(job, stage, caplog):
    db, browser, opts, run = job
    method = opts["browser_factory"] if stage == "factory" else getattr(browser, stage)
    method.side_effect = RuntimeError(TOKEN)
    with pytest.raises(XhsPaused, match="browser") as exc:
        run()
    assert "SYNTHETIC" not in repr(exc.value) + caplog.text
    assert inv.read_pause(db) is None
    assert inv.last_open(db) == (None if stage == "factory" else NOW)


def test_missing_token_and_no_binding(job):
    db, browser, opts, run = job
    with db.connect() as conn:
        conn.execute("DELETE FROM xhs_binding")
    with pytest.raises(XhsPaused, match="account"):
        run()
    assert not inv.read_pause(db)
    with db.connect() as conn:
        assert not conn.execute("SELECT * FROM xhs_binding").fetchall()
        conn.execute("DELETE FROM xhs_tokens")
    with pytest.raises(XhsPaused, match="link_expired"):
        run()
    assert inv.note_token(db, ID) == ("", stamp())
    opts["browser_factory"].assert_called_once()


def test_changed_account_during_visit(job):
    from douyin_wiki.adapters.xiaohongshu_favorites import PageSnapshot

    db, browser, opts, run = job

    def snap(user):
        return PageSnapshot("", {"user": {"userInfo": {"userId": user}}}, False, None, None)

    browser.drain.side_effect = [[snap(OWNER)], [], [snap("c" * 24)]]
    with pytest.raises(XhsPaused, match="account"):
        run()
    assert inv.read_pause(db).reason == inv.StopReason.ACCOUNT_CHANGED


def _snap(*, guest=False, button=False):
    from douyin_wiki.adapters.xiaohongshu_favorites import PageSnapshot

    state = {"user": {"userInfo": {"userId": OWNER}}}
    return PageSnapshot("", state, button, None, None, guest=guest)


@pytest.mark.parametrize("flags", [{"guest": True}, {"button": True}])
def test_logged_out_after_load(job, flags):
    db, browser, opts, run = job
    opts["download"] = Mock()
    browser.drain.side_effect = [[], [_snap(**flags)], [_snap(**flags)], []]
    with pytest.raises(XhsPaused, match="login"):
        run()
    assert inv.read_pause(db).reason == inv.StopReason.EXPIRED
    opts["download"].assert_not_called()


def test_login_button_during_render_is_not_logout(job):
    db, browser, opts, run = job
    browser.drain.side_effect = [[], [_snap(button=True)], [_snap()], []]
    run()
    assert inv.read_pause(db) is None


@pytest.mark.parametrize("status", [0, 500, 503])
def test_server_error_is_not_unavailable(job, status):
    db, browser, opts, run = job
    browser.open_note.return_value = NotePage(status, TOKEN, html(None))
    with pytest.raises(XhsPaused, match="browser"):
        run()
    assert inv.read_pause(db) is None


def test_unavailable_reason_reaches_report(job):
    db, browser, opts, run = job
    browser.open_note.return_value = NotePage(200, TOKEN, html(None))
    with pytest.raises(VideoUnavailableError) as exc:
        run()
    assert exc.value.details["user_reason"] == "笔记已删除、设为私密或不可访问"
    with db.connect() as conn:
        conn.execute("UPDATE xhs_tokens SET token=''")
        conn.execute(
            "INSERT INTO xhs_runs(started_at,outcome,stop_reason) VALUES (?, 'complete', 'end')",
            (stamp(1),),
        )
    with pytest.raises(VideoUnavailableError) as exc:
        run()
    assert exc.value.details["user_reason"] == "收藏页里已经找不到"
