"""小红书独立状态库。"""

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from .adapters.xiaohongshu_favorites import CollectPage, XhsNote, to_checklist_item
from .database import Database
from .sediment_state import UpgradeError, _reject_links, _state_files
from .xhs_checklist import UpdateKind, XhsChecklistUpdate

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
    created_at TEXT NOT NULL,
    account_key TEXT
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


class StopReason(StrEnum):
    END = "end"
    INCREMENTAL = "incremental"
    LIMIT = "limit"
    PAGE_CAP = "page_cap"
    STALLED = "stalled"
    BROWSER_ERROR = "browser_error"
    CURSOR_LOOP = "cursor_loop"
    GAP = "gap"
    TIMEOUT = "timeout"
    VERIFICATION = "verification"
    RATE_LIMIT = "rate_limit"
    EXPIRED = "expired"
    PERMISSION = "permission"
    ACCOUNT_CHANGED = "account_changed"


_UPDATE_KIND = {
    StopReason.END: UpdateKind.COMPLETE,
    StopReason.INCREMENTAL: UpdateKind.COMPLETE,
    StopReason.LIMIT: UpdateKind.LIMIT,
    StopReason.PAGE_CAP: UpdateKind.LIMIT,
    StopReason.STALLED: UpdateKind.STALLED,
    StopReason.BROWSER_ERROR: UpdateKind.BROWSER_ERROR,
    StopReason.CURSOR_LOOP: UpdateKind.STALLED,
    StopReason.GAP: UpdateKind.STALLED,
    StopReason.TIMEOUT: UpdateKind.TIMEOUT,
    StopReason.ACCOUNT_CHANGED: UpdateKind.ACCOUNT_SWITCHED,
    StopReason.VERIFICATION: UpdateKind.VERIFICATION,
    StopReason.RATE_LIMIT: UpdateKind.RATE_LIMIT,
    StopReason.EXPIRED: UpdateKind.EXPIRED,
    StopReason.PERMISSION: UpdateKind.VERIFICATION,
}


_PAUSES = {
    StopReason.VERIFICATION, StopReason.RATE_LIMIT, StopReason.EXPIRED,
    StopReason.PERMISSION, StopReason.ACCOUNT_CHANGED,
}


@dataclass(frozen=True)
class XhsPause:
    reason: StopReason
    created_at: str
    account_key: str | None


def read_pause(db: Database) -> XhsPause | None:
    with db.connect() as conn:
        row = conn.execute("SELECT reason, created_at, account_key FROM xhs_pause").fetchone()
    return XhsPause(StopReason(row[0]), row[1], row[2]) if row else None


def write_pause(conn: sqlite3.Connection, pause: XhsPause) -> None:
    conn.execute(
        """INSERT INTO xhs_pause (id, reason, created_at, account_key) VALUES (1, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET reason=excluded.reason,
           created_at=excluded.created_at, account_key=excluded.account_key""",
        (pause.reason.value, pause.created_at, pause.account_key),
    )


def clear_pause(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM xhs_pause")


class XhsRun:
    def __init__(
        self, known: frozenset[str], last_complete: bool, limit: int, max_seconds: int = 1800,
        wanted: frozenset[str] = frozenset(),
    ):
        self._wanted = set(wanted)
        self._known = known
        self._last_complete = last_complete
        self._limit = limit
        self._max_seconds = max_seconds
        self._page_cap = (len(known) + limit) // 10 + 5
        self._requested: set[str] = set()
        self._expected = ""
        self._idle = 0
        self._new_count = 0
        self._notes: dict[str, XhsNote] = {}
        self.stop: StopReason | None = None
        self.skipped = 0

    @property
    def notes(self) -> list[XhsNote]:
        return list(self._notes.values())

    def add_page(self, page: CollectPage) -> None:
        if self.stop is not None or page.requested_cursor in self._requested:
            return
        if page.requested_cursor != self._expected:
            self.stop = StopReason.GAP
            return

        self._requested.add(page.requested_cursor)
        self.skipped += page.skipped
        self._idle = 0
        self._expected = page.next_cursor
        for note in page.notes:
            if note.xsec_token:
                self._wanted.discard(note.note_id)
            previous = self._notes.get(note.note_id)
            if previous is None:
                self._new_count += note.note_id not in self._known
            if previous is None or note.xsec_token:
                self._notes[note.note_id] = note

        if not page.has_more:
            self.stop = StopReason.END
        elif page.next_cursor in self._requested:
            self.stop = StopReason.CURSOR_LOOP
        elif self._new_count >= self._limit:
            self.stop = StopReason.LIMIT
        elif (
            self._last_complete
            and not self._wanted
            and page.notes
            and all(note.note_id in self._known for note in page.notes)
        ):
            self.stop = StopReason.INCREMENTAL
        elif len(self._requested) >= self._page_cap:
            self.stop = StopReason.PAGE_CAP

    def scrolled_without_progress(self) -> None:
        if self.stop is None:
            self._idle += 1
            if self._idle >= 3:
                self.stop = StopReason.STALLED

    @property
    def paused(self) -> bool:
        return self.stop in _PAUSES

    @property
    def page_count(self) -> int:
        return len(self._requested)

    @property
    def new_count(self) -> int:
        return self._new_count

    def pause(self, reason: StopReason) -> None:
        if reason not in _PAUSES:
            raise ValueError("无效的暂停原因。")
        if not self.paused:
            self.stop = reason

    def account_changed(self) -> None:
        self.pause(StopReason.ACCOUNT_CHANGED)

    def check_time(self, elapsed_seconds: float) -> None:
        if self.stop is None and elapsed_seconds >= self._max_seconds:
            self.stop = StopReason.TIMEOUT

    def outcome(self) -> str:
        if self.stop is StopReason.END:
            return "complete"
        if self.stop is StopReason.INCREMENTAL:
            return "incremental"
        return "partial"


def run_start(db: Database) -> tuple[frozenset[str], bool]:
    with db.connect() as conn:
        conn.execute("BEGIN")
        known = frozenset(row[0] for row in conn.execute("SELECT note_id FROM xhs_notes"))
        last = conn.execute("SELECT outcome FROM xhs_runs ORDER BY id DESC LIMIT 1").fetchone()
    return known, last is not None and last[0] == "complete"


def _bound_account(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT account_key FROM xhs_binding").fetchone()
    return row[0] if row is not None else None


def binding_matches(db: Database, account_key: str) -> bool:
    with db.connect() as conn:
        bound = _bound_account(conn)
    return bound is None or bound == account_key


def save_run(
    db: Database, account_key: str | None, run: XhsRun, started_at: str, finished_at: str,
    *, confirmed: bool = True,
) -> XhsChecklistUpdate:
    if run.stop is None:
        raise ValueError("清点尚未结束。")
    if (account_key is None or not confirmed) and (not run.paused or run.notes):
        raise ValueError("清点尚未确认。")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        bound = _bound_account(conn)
        if confirmed and bound is not None and bound != account_key:
            return XhsChecklistUpdate(UpdateKind.MISMATCH, [], 0)
        if confirmed and account_key is not None and bound is None:
            conn.execute(
                "INSERT INTO xhs_binding (id, account_key, bound_at) VALUES (1, ?, ?)",
                (account_key, finished_at),
            )

        notes = run.notes
        conn.executemany(
            """INSERT INTO xhs_notes (note_id, title, author, is_video, media_label, first_seen)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(note_id) DO NOTHING""",
            ((n.note_id, n.title, n.author, n.is_video, n.media_label, finished_at) for n in notes),
        )
        conn.executemany(
            """INSERT INTO xhs_tokens (note_id, token, fetched_at) VALUES (?, ?, ?)
               ON CONFLICT(note_id) DO UPDATE SET
               token = excluded.token, fetched_at = excluded.fetched_at""",
            ((n.note_id, n.xsec_token, finished_at) for n in notes if n.xsec_token),
        )
        # 本次仍见到这条收藏，不能因令牌为空把它判为已消失。
        conn.executemany(
            "UPDATE xhs_tokens SET fetched_at=? WHERE note_id=? AND token=''",
            ((finished_at, n.note_id) for n in notes if not n.xsec_token),
        )
        # 有条目没认出来时，仍算读到末尾，但不能用来证明某条收藏已经消失。
        skipped_end = run.stop is StopReason.END and run.skipped
        stop_reason = "end_skipped" if skipped_end else run.stop.value
        conn.execute(
            """INSERT INTO xhs_runs (started_at, finished_at, outcome, stop_reason, read_count)
               VALUES (?, ?, ?, ?, ?)""",
            (started_at, finished_at, run.outcome(), stop_reason, len(notes)),
        )
        if run.paused:
            write_pause(conn, XhsPause(run.stop, finished_at, account_key))
        return XhsChecklistUpdate(
            _UPDATE_KIND[run.stop], [to_checklist_item(note) for note in notes], len(notes)
        )


def clear_tokens(db: Database) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM xhs_tokens")


def note_record(db: Database, note_id: str) -> tuple[str, str, bool] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT title, author, is_video FROM xhs_notes WHERE note_id=?", (note_id,)
        ).fetchone()
    return (row[0], row[1], bool(row[2])) if row else None


def note_token(db: Database, note_id: str) -> tuple[str, str] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT token, fetched_at FROM xhs_tokens WHERE note_id=?", (note_id,)
        ).fetchone()
    return (row[0], row[1]) if row else None


def expire_tokens(db: Database, note_ids, *, not_after: str, now: str) -> None:
    cutoff = datetime.fromisoformat(not_after)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for key in note_ids:
            row = conn.execute(
                "SELECT fetched_at FROM xhs_tokens WHERE note_id=?", (key,)
            ).fetchone()
            if row is None or datetime.fromisoformat(row[0]) <= cutoff:
                conn.execute(
                    "INSERT OR REPLACE INTO xhs_tokens VALUES (?, '', ?)",
                    (key, now),
                )


def complete_run_since(db: Database, when: str) -> bool:
    cutoff = datetime.fromisoformat(when)
    with db.connect() as conn:
        runs = conn.execute(
            "SELECT started_at FROM xhs_runs "
            "WHERE outcome='complete' AND stop_reason IS NOT 'end_skipped'"
        )
        return any(datetime.fromisoformat(row[0]) > cutoff for row in runs)


def last_open(db: Database) -> float | None:
    with db.connect() as conn:
        row = conn.execute("SELECT value FROM xhs_meta WHERE key='last_open'").fetchone()
    return float(row[0]) if row else None


def set_last_open(db: Database, now: float) -> None:
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO xhs_meta VALUES ('last_open', ?)", (str(now),))
