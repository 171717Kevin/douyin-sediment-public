import sqlite3
from stat import S_IMODE

import pytest

from douyin_wiki.sediment_state import UpgradeError
from douyin_wiki.xhs_inventory import open_xhs_state


def test_open_twice(tmp_path):
    path = tmp_path / "xiaohongshu" / "xhs-state.sqlite3"
    douyin = tmp_path / "state.sqlite3"
    douyin.write_bytes(b"synthetic")
    before = douyin.stat().st_mtime_ns
    for _ in range(2):
        db = open_xhs_state(tmp_path)
        assert db.path == path
        assert S_IMODE(path.parent.stat().st_mode) == 0o700
        assert S_IMODE(path.stat().st_mode) == 0o600
        with db.connect() as conn:
            tables = conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            assert {row[0] for row in tables} == {
                "xhs_binding", "xhs_tokens", "xhs_notes", "xhs_runs", "xhs_pause", "xhs_meta",
            }
            assert list(map(tuple, conn.execute("SELECT key,value FROM xhs_meta"))) == [
                ("schema", "1")
            ]
        assert douyin.read_bytes() == b"synthetic"
        assert douyin.stat().st_mtime_ns == before


@pytest.mark.parametrize("table,columns", [
    ("xhs_binding", "account_key,bound_at"), ("xhs_pause", "reason,created_at")
])
def test_singleton(tmp_path, table, columns):
    db = open_xhs_state(tmp_path)
    with db.connect() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"INSERT INTO {table}(id,{columns}) VALUES (2,'synthetic','synthetic')")


@pytest.mark.parametrize("suffix", [None, "", "-wal", "-shm", "-journal"])
def test_refuse_link(tmp_path, suffix):
    directory = tmp_path / "xiaohongshu"
    target = tmp_path / "target"
    if suffix is None:
        target.mkdir()
        directory.symlink_to(target)
    else:
        directory.mkdir()
        target.write_bytes(b"synthetic")
        (directory / ("xhs-state.sqlite3" + suffix)).symlink_to(target)
    mode = target.stat().st_mode
    with pytest.raises(UpgradeError):
        open_xhs_state(tmp_path)
    assert target.stat().st_mode == mode
    if suffix is None:
        assert not list(target.iterdir())
    else:
        assert target.read_bytes() == b"synthetic"


def test_incompatible_schema_unchanged(tmp_path):
    path = tmp_path / "xiaohongshu" / "xhs-state.sqlite3"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    try:
        conn.executescript("""
            CREATE TABLE xhs_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO xhs_meta VALUES ('schema', '2');
        """)
    finally:
        conn.close()
    path.chmod(0o644)
    before = path.read_bytes(), sorted(p.name for p in path.parent.iterdir())
    with pytest.raises(UpgradeError, match="^小红书状态库版本不兼容。$"):
        open_xhs_state(tmp_path)
    assert (path.read_bytes(), sorted(p.name for p in path.parent.iterdir())) == before
    # Permissions are tightened before SQLite ever opens the file.
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_expiry_and_wanted(tmp_path):
    from douyin_wiki import xhs_inventory as inv
    from douyin_wiki.adapters.xiaohongshu_favorites import CollectPage, XhsNote
    from douyin_wiki.xhs_refresh import wanted_notes

    db = open_xhs_state(tmp_path)
    a, b, c, d, e, f = [char * 24 for char in "abcdef"]
    first = "2025-01-01T09:00:00+08:00"
    later = "2025-01-01T02:00:00+00:00"
    last = "2025-01-01T03:00:00+00:00"
    token = "SYNTHETIC_TOKEN"
    note = XhsNote(a, "题", "作者", True, "", "")
    run = inv.XhsRun(frozenset({a}), True, 10, wanted=frozenset({a}))
    run.add_page(CollectPage("", "1", True, (note,), 0))
    assert run.stop is None
    run.add_page(CollectPage("1", "", False, (), 0))
    inv.expire_tokens(db, [a], not_after=first, now=first)
    inv.save_run(db, "bound", run, later, last)
    assert inv.note_token(db, a) == ("", last)
    assert inv.note_record(db, a) == ("题", "作者", True)
    assert inv.complete_run_since(db, first) and not inv.complete_run_since(db, later)
    with db.connect() as conn:
        conn.execute("INSERT INTO xhs_tokens VALUES (?, ?, ?)", (b, token, later))
    inv.expire_tokens(db, [b], not_after=first, now=last)
    assert inv.note_token(db, b) == (token, later)
    path = tmp_path / "check.md"
    path.write_text(
        f"- [x] 🎬 A ^xhs{a}\n- [x] B ^xhs{b}\n- [x] 🆕 🎬 ✅ 已入库 · C ^xhs{c}\n"
        f"- [x] 🆕 ✅ 已入库 · 🎬 D ^xhs{d}\n- [x] ⚠️ 不可用 · E ^xhs{e}\n- [x] F ^xhs{f}"
    )
    assert wanted_notes(db, path) == {a, f}
    inv.expire_tokens(db, [b], not_after=later, now=last)
    assert inv.note_token(db, b) == ("", last)


def test_refresh_finds_checked_token_after_old_page(tmp_path):
    from douyin_wiki import xhs_inventory as inv
    from douyin_wiki.adapters.xiaohongshu_favorites import PageSnapshot
    from tests.test_xhs_refresh import Browser, Status

    first, second = "c" * 24, "d" * 24

    def create():
        browser = Browser(tmp_path)
        browser.events["explore"].insert(0, PageSnapshot("about:blank", None, False, None, None))
        for step, key in (("first", first), ("scroll", second)):
            browser.events[step][0].body["data"]["notes"][0]["note_id"] = key
        return browser

    browser = create()
    assert browser.run().status is Status.UPDATED
    db = open_xhs_state(tmp_path)
    inv.clear_tokens(db)
    lines = browser.path.read_text().splitlines()
    browser.path.write_text("\n".join(
        line.replace("[ ]", "[x]") if second in line else line for line in lines
    ))
    browser = create()
    assert browser.run().read == 2
    assert inv.note_token(db, second)[0] == "SYNTHETIC_TOKEN"


def test_run_with_unread_items_is_no_proof_of_removal(tmp_path):
    from douyin_wiki import xhs_inventory as inv
    from douyin_wiki.adapters.xiaohongshu_favorites import CollectPage, XhsNote

    db = open_xhs_state(tmp_path)
    before, start, end = (f"2025-01-0{day}T00:00:00+00:00" for day in (1, 2, 3))
    note = XhsNote("a" * 24, "题", "作者", True, "", "")
    for skipped in (1, 0):
        run = inv.XhsRun(frozenset(), False, 10)
        run.add_page(CollectPage("", "", False, (note,), skipped))
        inv.save_run(db, "bound", run, start, end)
        assert run.outcome() == "complete"
        assert inv.complete_run_since(db, before) is (skipped == 0)


def test_duplicate_row_keeps_the_token():
    from douyin_wiki.adapters.xiaohongshu_favorites import _collect

    def row(token):
        return {"note_id": "a" * 24, "display_title": "题", "type": "video", "xsec_token": token}

    for tokens in (["", "SYNTHETIC_TOKEN"], ["SYNTHETIC_TOKEN", ""]):
        page = _collect([row(t) for t in tokens], "", "", False)
        assert [n.xsec_token for n in page.notes] == ["SYNTHETIC_TOKEN"]


@pytest.mark.parametrize("title", ["⚠️ 不可用 ", "✅ 已入库", "❌ 失败 2 次以后"])
def test_title_cannot_pose_as_status(title):
    from douyin_wiki.adapters.xiaohongshu_favorites import XhsNote, to_checklist_item
    from douyin_wiki.inbox import is_imported_row, is_unavailable_row, row_title
    from douyin_wiki.inbox_render import render_checklist_line
    from douyin_wiki.sediment_platforms import XIAOHONGSHU

    item = to_checklist_item(XhsNote("a" * 24, title, "作者", True, "", ""))
    line = render_checklist_line(item, platform=XIAOHONGSHU)
    assert not is_imported_row(line, XIAOHONGSHU) and not is_unavailable_row(line, XIAOHONGSHU)
    assert title.strip() in row_title(line, XIAOHONGSHU)
