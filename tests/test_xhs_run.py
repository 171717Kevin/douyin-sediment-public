import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import astuple
from datetime import UTC, datetime
from threading import Barrier

import pytest

from douyin_wiki.adapters.xiaohongshu_favorites import CollectPage, XhsNote
from douyin_wiki.xhs_checklist import UpdateKind, write_xhs_checklist
from douyin_wiki.xhs_inventory import (
    StopReason,
    XhsRun,
    binding_matches,
    open_xhs_state,
    run_start,
    save_run,
)

KEY = "a" * 64
TOKEN = "SYNTHETIC_TOKEN"


def page(cursor, next_cursor, *numbers, more=True, token="", title="标题"):
    notes = tuple(
        XhsNote(f"{n:024x}", title, "用户", True, "时长未知", token) for n in numbers
    )
    return CollectPage(cursor, next_cursor, more, notes, 0)


@pytest.fixture
def db(tmp_path):
    return open_xhs_state(tmp_path)


def rows(db, table):
    with db.connect() as conn:
        return [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]


def test_complete(db):
    run = XhsRun(*run_start(db), limit=20)
    run.add_page(page("", "a", 3, 1))
    run.add_page(page("a", "b", 1, 2))
    assert run.stop is None
    run.add_page(page("b", "", 4, more=False))
    assert run.stop is StopReason.END
    assert run.outcome() == "complete"
    update = save_run(db, KEY, run, "start", "finish")
    assert update.kind is UpdateKind.COMPLETE
    assert [item.work_id for item in update.items] == [f"{n:024x}" for n in (3, 1, 2, 4)]
    assert rows(db, "xhs_runs") == [(1, "start", "finish", "complete", "end", 4)]
    assert rows(db, "xhs_binding") == [(1, KEY, "finish")]
    assert run_start(db) == (frozenset(f"{n:024x}" for n in range(1, 5)), True)


def test_incremental_requires_last_complete(db):
    first = XhsRun(*run_start(db), limit=10)
    first.add_page(page("", "", 1, 2, more=False))
    save_run(db, KEY, first, "start", "finish")
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "a", 3))
    assert run.stop is None
    run.add_page(page("a", "b", 2, 1))
    assert run.stop is StopReason.INCREMENTAL
    assert run.outcome() == "incremental"
    update = save_run(db, KEY, run, "start", "finish")
    assert update.kind is UpdateKind.COMPLETE
    assert update.read_count == 3
    assert rows(db, "xhs_runs")[-1][3:] == ("incremental", "incremental", 3)
    again = XhsRun(*run_start(db), limit=10)
    again.add_page(page("", "a", 1, 2))
    assert again.stop is None


def test_known_snapshot_and_empty_page(db):
    assert run_start(db) == (frozenset(), False)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO xhs_notes VALUES (?, '', '', 1, '', '')", ("a" * 24,)
        )
    known, complete = run_start(db)
    run = XhsRun(known, complete, 10)
    run.add_page(page("", "a", int("a" * 24, 16)))
    assert run.stop is None
    run = XhsRun(known, True, 10)
    run.add_page(page("", "a", 1))
    run.add_page(page("a", "b", 1))
    run.add_page(page("b", "c"))
    assert run.stop is None
    assert len(run.notes) == 1


def test_limit_keeps_whole_page(db):
    run = XhsRun(*run_start(db), limit=5)
    run.add_page(page("", "a", 1, 2, 3, 4))
    assert run.stop is None
    run.add_page(page("a", "b", 5, 6, 7, 8))
    assert run.stop is StopReason.LIMIT
    assert run.outcome() == "partial"
    update = save_run(db, KEY, run, "start", "finish")
    assert update.kind is UpdateKind.LIMIT
    assert update.read_count == len(update.items) == 8
    assert rows(db, "xhs_binding") == [(1, KEY, "finish")]


def test_page_cap_and_duplicate_pages(db):
    run = XhsRun(*run_start(db), limit=10)
    for cursor, following in zip(["", "a", "b", "c", "d"], "abcde", strict=True):
        run.add_page(page(cursor, following, 1))
        run.add_page(page(cursor, "f", 2, more=False))
        assert run.stop is None
    run.add_page(page("e", "f", 1))
    assert run.stop is StopReason.PAGE_CAP
    assert run.outcome() == "partial"
    assert len(run.notes) == 1
    assert save_run(db, KEY, run, "start", "finish").kind is UpdateKind.LIMIT


def test_stalled_without_pages(db):
    run = XhsRun(*run_start(db), limit=10)
    run.scrolled_without_progress()
    run.scrolled_without_progress()
    assert run.stop is None
    run.scrolled_without_progress()
    assert run.stop is StopReason.STALLED
    update = save_run(db, KEY, run, "start", "finish")
    assert update.kind is UpdateKind.STALLED
    assert update.read_count == 0
    assert update.items == rows(db, "xhs_notes") == []
    assert rows(db, "xhs_runs") == [(1, "start", "finish", "partial", "stalled", 0)]


def test_only_new_pages_reset_stall_count():
    run = XhsRun(frozenset(), False, 10)
    run.scrolled_without_progress()
    run.add_page(page("", "a", 1))
    run.scrolled_without_progress()
    run.scrolled_without_progress()
    assert run.stop is None
    run.add_page(page("", "a", 1))
    run.scrolled_without_progress()
    assert run.stop is StopReason.STALLED


@pytest.mark.parametrize("first", [True, False])
def test_gap(db, first):
    run = XhsRun(frozenset(), True, 10)
    if not first:
        run.add_page(page("", "a", 1))
    run.add_page(page("b", "", 2, more=False))
    assert run.stop is StopReason.GAP
    assert run.outcome() == "partial"
    assert save_run(db, KEY, run, "start", "finish").kind is UpdateKind.STALLED


def test_cursor_loop(db):
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "a", 1))
    run.add_page(page("a", "b", 2))
    run.add_page(page("b", "a", 3))
    assert run.stop is StopReason.CURSOR_LOOP
    assert run.outcome() == "partial"
    assert save_run(db, KEY, run, "start", "finish").kind is UpdateKind.STALLED


def test_timeout(db):
    run = XhsRun(*run_start(db), limit=10)
    run.check_time(1799)
    assert run.stop is None
    run.check_time(1800)
    assert run.stop is StopReason.TIMEOUT
    assert run.outcome() == "partial"
    assert save_run(db, KEY, run, "start", "finish").kind is UpdateKind.TIMEOUT


def test_account_change_freezes_run(db):
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "a", 1))
    run.account_changed()
    run.add_page(page("a", "", 2, more=False, token=TOKEN))
    run.check_time(1800)
    for _ in range(3):
        run.scrolled_without_progress()
    assert run.stop is StopReason.ACCOUNT_CHANGED
    assert run.outcome() == "partial"
    update = save_run(db, KEY, run, "start", "finish")
    assert update.kind is UpdateKind.ACCOUNT_SWITCHED
    assert update.read_count == 1
    assert run_start(db) == (frozenset({f"{1:024x}"}), False)
    assert rows(db, "xhs_tokens") == []
    assert rows(db, "xhs_binding") == [(1, KEY, "finish")]


def test_resume(db):
    previous = XhsRun(*run_start(db), limit=100)
    previous.add_page(page("", "a", *range(100)))
    save_run(db, KEY, previous, "start", "finish")
    run = XhsRun(*run_start(db), limit=10)
    cursor = ""
    for i in range(10):
        following = f"{i:x}"
        run.add_page(page(cursor, following, *range(i * 10, i * 10 + 10)))
        assert run.stop is None
        cursor = following
    run.add_page(page(cursor, "a", *range(100, 110)))
    assert run.stop is StopReason.LIMIT
    update = save_run(db, KEY, run, "next", "done")
    assert update.read_count == len(update.items) == 110
    assert [row[-1] for row in rows(db, "xhs_notes")] == ["finish"] * 100 + ["done"] * 10


def test_deleted_row_returns_as_new(db, tmp_path):
    path = tmp_path / "checklist.md"
    marker = f"^xhs{1:024x}"
    for i in range(2):
        run = XhsRun(*run_start(db), limit=10)
        run.add_page(page("", "", 1, 2, more=False))
        update = save_run(db, KEY, run, "start", "finish")
        write_xhs_checklist(path, update, datetime.now(UTC), lock_path=tmp_path / "lock")
        lines = path.read_text().splitlines(keepends=True)
        assert sum(marker in line and "🆕" in line for line in lines) == 1
        if i == 0:
            path.write_text("".join(line for line in lines if marker not in line))
            assert marker not in path.read_text()


def test_empty_binding_and_mismatch(db):
    assert binding_matches(db, KEY)
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "", more=False))
    update = save_run(db, KEY, run, "start", "finish")
    assert update.kind is UpdateKind.COMPLETE
    assert update.read_count == 0
    assert rows(db, "xhs_binding") == [(1, KEY, "finish")]
    assert binding_matches(db, KEY)
    other = "b" * 64
    assert not binding_matches(db, other)
    tables = ("xhs_binding", "xhs_notes", "xhs_tokens", "xhs_runs")
    before = [rows(db, table) for table in tables]
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "", 1, more=False, token=TOKEN))
    mismatch = save_run(db, other, run, "next", "done")
    assert mismatch.kind is UpdateKind.MISMATCH
    assert mismatch.items == [] and mismatch.read_count == 0
    assert [rows(db, table) for table in tables] == before


def test_tokens(db):
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "a", 1, token=TOKEN))
    run.add_page(page("a", "", 2, more=False))
    update = save_run(db, KEY, run, "start", "finish")
    assert TOKEN not in repr(update)
    assert all(TOKEN not in str(value) for item in update.items for value in astuple(item))
    for table in ("xhs_notes", "xhs_runs", "xhs_binding", "xhs_meta", "xhs_pause"):
        assert TOKEN not in repr(rows(db, table))
    assert rows(db, "xhs_tokens") == [(f"{1:024x}", TOKEN, "finish")]
    original = rows(db, "xhs_notes")
    again = XhsRun(*run_start(db), limit=10)
    again.add_page(page("", "", 1, more=False, token=TOKEN + "b", title="新标题"))
    save_run(db, KEY, again, "next", "done")
    assert rows(db, "xhs_notes") == original
    assert rows(db, "xhs_tokens") == [(f"{1:024x}", TOKEN + "b", "done")]


def test_run_failure_rolls_back(db):
    with db.connect() as conn:
        conn.execute(
            """CREATE TRIGGER fail_run BEFORE INSERT ON xhs_runs
               BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"""
        )
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "", 1, more=False, token=TOKEN))
    with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
        save_run(db, KEY, run, "start", "finish")
    for table in ("xhs_binding", "xhs_notes", "xhs_tokens", "xhs_runs"):
        assert rows(db, table) == []


@pytest.mark.parametrize(
    ("last_cursor", "limit", "last_complete"),
    [("a", 10, False), ("b", 2, False), ("b", 10, True)],
)
def test_end_precedes_loop_limit_and_incremental(last_cursor, limit, last_complete):
    known = frozenset({f"{2:024x}"}) if last_complete else frozenset()
    run = XhsRun(known, last_complete, limit)
    run.add_page(page("", "a", 1))
    assert run.stop is None
    run.add_page(page("a", last_cursor, 2, more=False))
    assert run.stop is StopReason.END
    assert run.outcome() == "complete"
    assert [n.note_id for n in run.notes] == [f"{1:024x}", f"{2:024x}"]


def test_run_start_uses_one_snapshot(db, monkeypatch):
    connect = db.connect
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")

    def commit_between_reads(sql):
        if "FROM xhs_runs" in sql:
            with connect() as writer:
                writer.execute(
                    "INSERT INTO xhs_notes VALUES (?, '', '', 1, '', '')", ("a" * 24,)
                )
                writer.execute("INSERT INTO xhs_runs (started_at, outcome) VALUES ('', 'complete')")

    @contextmanager
    def traced_connect():
        with connect() as reader:
            reader.set_trace_callback(commit_between_reads)
            yield reader

    with monkeypatch.context() as patch:
        patch.setattr(db, "connect", traced_connect)
        snapshot = run_start(db)
    assert run_start(db) == (frozenset({"a" * 24}), True)
    assert snapshot == (frozenset(), False)


def test_unfinished_run_never_connects(db, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: pytest.fail("未结束时不应打开连接"))
    with pytest.raises(ValueError):
        save_run(db, KEY, XhsRun(frozenset(), False, 2), "start", "finish")


def test_distinct_limit_across_pages(db):
    run = XhsRun(*run_start(db), limit=2)
    run.add_page(page("", "a", 1))
    run.add_page(page("a", "b", 1))
    assert run.stop is None
    run.add_page(page("b", "c", 2))
    assert run.stop is StopReason.LIMIT
    update = save_run(db, KEY, run, "start", "finish")
    assert [item.work_id for item in update.items] == [f"{1:024x}", f"{2:024x}"]
    assert rows(db, "xhs_runs")[0][-1] == update.read_count == len(update.items) == 2


def test_last_nonempty_token_preserves_order(db):
    run = XhsRun(*run_start(db), limit=10)
    run.add_page(page("", "a", 2, token=TOKEN))
    run.add_page(page("a", "b", 1))
    run.add_page(page("b", "c", 2, token=TOKEN + "b"))
    run.add_page(page("c", "", 2, more=False))
    update = save_run(db, KEY, run, "start", "finish")
    assert rows(db, "xhs_tokens") == [(f"{2:024x}", TOKEN + "b", "finish")]
    assert [item.work_id for item in update.items] == [f"{2:024x}", f"{1:024x}"]
    assert rows(db, "xhs_runs")[0][-1] == update.read_count == len(update.items) == 2


@pytest.mark.parametrize("same_account", [False, True])
def test_concurrent_first_binding(db, same_account):
    ready = Barrier(2, timeout=5)
    keys = [KEY, KEY if same_account else "b" * 64]

    def save(index):
        assert binding_matches(db, keys[index])
        run = XhsRun(*run_start(db), limit=10)
        run.add_page(page("", "", 1 if same_account else index + 1, more=False, token=TOKEN))
        ready.wait()
        return save_run(db, keys[index], run, str(index), str(index))

    with ThreadPoolExecutor(max_workers=2) as pool:
        updates = list(pool.map(save, range(2)))
    runs = rows(db, "xhs_runs")
    assert len(rows(db, "xhs_notes")) == len(rows(db, "xhs_tokens")) == 1
    if same_account:
        assert all(update.kind is UpdateKind.COMPLETE for update in updates)
        assert sorted(row[1] for row in runs) == ["0", "1"]
        assert rows(db, "xhs_binding") == [(1, KEY, runs[0][2])]
    else:
        winner = [update.kind for update in updates].index(UpdateKind.COMPLETE)
        rejected = updates[1 - winner]
        assert rejected.kind is UpdateKind.MISMATCH
        assert rejected.items == [] and rejected.read_count == 0
        stamp = str(winner)
        note_id = f"{winner + 1:024x}"
        assert rows(db, "xhs_binding") == [(1, keys[winner], stamp)]
        assert rows(db, "xhs_notes")[0][0] == note_id
        assert rows(db, "xhs_tokens") == [(note_id, TOKEN, stamp)]
        assert runs == [(1, stamp, stamp, "complete", "end", 1)]
