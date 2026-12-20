"""小红书独立状态库。"""

import os
from pathlib import Path

from .database import Database
from .sediment_state import UpgradeError, _reject_links, _state_files

_SCHEMA = """
CREATE TABLE IF NOT EXISTS xhs_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO xhs_meta(key, value) VALUES ('schema', '1');
CREATE TABLE IF NOT EXISTS xhs_binding (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    account_key TEXT NOT NULL,
    bound_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS xhs_tokens (
    note_id TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS xhs_notes (
    note_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    is_video INTEGER NOT NULL,
    media_label TEXT NOT NULL,
    first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS xhs_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT,
    stop_reason TEXT,
    read_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS xhs_pause (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def open_xhs_state(state_root: Path) -> Database:
    directory = state_root / "xiaohongshu"
    path = directory / "xhs-state.sqlite3"
    if state_root.is_symlink() or directory.is_symlink():
        raise UpgradeError("小红书状态库目录不能是软链接。")
    _reject_links(path)
    if Path(f"{path}-journal").is_symlink():
        raise UpgradeError("小红书状态库日志不能是软链接。")
    db = Database(path)
    # Tighten permissions before SQLite opens the file, so recovery never runs on a loose file.
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, 0o700)
        for file in _state_files(path):
            flags = os.O_RDWR | os.O_NOFOLLOW
            if file == path:
                flags |= os.O_CREAT
            elif not file.exists():
                continue
            with os.fdopen(os.open(file.name, flags, 0o600, dir_fd=fd), "r+b") as handle:
                os.fchmod(handle.fileno(), 0o600)
    finally:
        os.close(fd)

    _reject_links(path)
    with db.connect() as conn:
        meta = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='xhs_meta'"
        ).fetchone()
        if meta:
            row = conn.execute("SELECT value FROM xhs_meta WHERE key='schema'").fetchone()
            if row is not None and row[0] != "1":
                raise UpgradeError("小红书状态库版本不兼容。")
        conn.executescript(_SCHEMA)
    return db
