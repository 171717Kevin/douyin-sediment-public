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
