"""Durable import batches for works selected in the Obsidian checklist."""

import hashlib
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from .database import Database
from .errors import (
    BrowserAuthRequiredError,
    CollectionPausedError,
    CookieRequiredError,
    ExternalToolError,
    VideoUnavailableError,
)
from .inbox import (
    checklist_rows,
    is_unavailable_row,
    parse_selection,
    sync_import_rows,
    update_checklist,
)
from .sediment_platforms import DOUYIN, PLATFORMS, XIAOHONGSHU, Platform
from .sediment_state import import_lock, initialize_state

IMPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS import_batches (
    id TEXT PRIMARY KEY,
    remaining INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS import_items (
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    platform TEXT NOT NULL CHECK (platform IN ('douyin','xiaohongshu')),
    work_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    original_row TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    source_name TEXT,
    digest TEXT,
    failure_no INTEGER,
    failure_reason TEXT,
    synced INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, platform, work_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_import_per_item
    ON import_items(platform, work_id) WHERE state IN ('pending', 'writing', 'imported');
CREATE TABLE IF NOT EXISTS import_pauses (
    batch_id TEXT PRIMARY KEY REFERENCES import_batches(id),
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS import_undo_runs (
    batch_id TEXT PRIMARY KEY REFERENCES import_batches(id),
    confirmation TEXT NOT NULL,
    trash_name TEXT NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS import_source_feedback (
    batch_id TEXT NOT NULL,
    platform TEXT NOT NULL CHECK (platform IN ('douyin','xiaohongshu')),
    work_id TEXT NOT NULL,
    no_content INTEGER NOT NULL,
    review_reason TEXT NOT NULL,
    topic TEXT NOT NULL,
    candidate_topic TEXT NOT NULL,
    PRIMARY KEY (batch_id, platform, work_id),
    FOREIGN KEY (batch_id, platform, work_id) REFERENCES import_items(batch_id, platform, work_id)
);
CREATE TABLE IF NOT EXISTS import_source_removed (
    batch_id TEXT NOT NULL,
    platform TEXT NOT NULL CHECK (platform IN ('douyin','xiaohongshu')),
    work_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (batch_id, platform, work_id, seq),
    FOREIGN KEY (batch_id, platform, work_id) REFERENCES import_items(batch_id, platform, work_id)
);
CREATE TABLE IF NOT EXISTS import_attachments (
    batch_id TEXT NOT NULL,
    platform TEXT NOT NULL CHECK (platform IN ('douyin','xiaohongshu')),
    work_id TEXT NOT NULL,
    name TEXT NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY (batch_id, platform, work_id, name),
    FOREIGN KEY (batch_id, platform, work_id) REFERENCES import_items(batch_id, platform, work_id)
);
CREATE TABLE IF NOT EXISTS import_failures (
    platform TEXT NOT NULL CHECK (platform IN ('douyin','xiaohongshu')),
    work_id TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (platform, work_id)
);
CREATE TABLE IF NOT EXISTS sediment_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# Errors that ``record_prepare_error`` turns into a pause, an unavailable mark or a failure.
PREPARE_ERRORS = (
    CollectionPausedError,
    BrowserAuthRequiredError,
    CookieRequiredError,
    VideoUnavailableError,
    ExternalToolError,
)
PrepareError = (
    CollectionPausedError
    | BrowserAuthRequiredError
    | CookieRequiredError
    | VideoUnavailableError
    | ExternalToolError
)


class ImportConflict(ValueError):
    """A source or checklist changed and requires review."""


@dataclass(frozen=True)
class ImportBatch:
    id: str
    work_ids: list[str]
    pending: list[str]
    skipped: list[str]
    remaining: int
    pause_reason: str | None = None
    pause_message: str | None = None


def _video_id(content: bytes, platform: Platform = DOUYIN) -> str | None:
    match = re.match(rb"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", content, re.S)
    if not match:
        return None
    try:
        metadata = yaml.safe_load(match[1])
    except yaml.YAMLError:
        return None
    value = metadata.get("video_id") if isinstance(metadata, dict) else None
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return value if isinstance(value, str) and re.fullmatch(platform.id_pattern, value) else None


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def validate_attachment_name(name: str) -> None:
    if (
        Path(name).name != name
        or any(char in name for char in '/\\:#^[]|?*"<>')
        or any(ord(char) < 32 for char in name)
        or Path(name).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".avif"}
    ):
        raise ValueError("附件文件名或图片格式无效")


def _publish_file(path: Path, content: bytes, *, keep_existing: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".import-")
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, path)
    except FileExistsError as exc:
        if keep_existing and path.is_file() and not path.is_symlink():
            return
        raise ImportConflict(f"文件名冲突：{path.name}") from exc
    finally:
        Path(temporary).unlink()


def batch_platform(db: Database, batch_id: str) -> Platform:
    if not db.path.exists():
        raise KeyError(batch_id)
    with db.connect() as conn:
        if not conn.execute("PRAGMA table_info(import_items)").fetchone():
            raise KeyError(batch_id)
        row = conn.execute(
            "SELECT platform FROM import_items WHERE batch_id=? LIMIT 1", (batch_id,)
        ).fetchone()
    if row is None:
        raise KeyError(batch_id)
    return PLATFORMS[row[0]]


class ImportBatches:
    def __init__(self, db: Database, vault: Path, platform: Platform = DOUYIN) -> None:
        self.db = db
        self.vault = vault
        if (db.path.parent.resolve() / db.path.name).is_relative_to(vault.resolve()):
            raise ValueError("导入状态库必须位于 Vault 外")
        self.sources = vault / platform.sources
        self.platform = platform
        self.checklist = vault / self.platform.checklist
        self.checklist_lock = db.path.with_suffix(".inbox.lock")
        self.upgrade_notice = initialize_state(db)
        if platform.key == XIAOHONGSHU.key:
            directory = db.path.parent / platform.key
            self.verify_path(directory)
            directory.mkdir(mode=0o700, exist_ok=True)
            self.checklist_lock = directory / "inbox.lock"

    def _locked(self):
        self.verify_path(self.checklist_lock.parent)
        return import_lock(self.db.path)

    def verify_path(self, path: Path) -> None:
        for part in (path, *path.parents):
            if part.is_symlink():
                raise ImportConflict("导入路径含符号链接")

    def _rows(self, conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM import_items WHERE batch_id=? AND platform=? ORDER BY position",
            (batch_id, self.platform.key),
        ).fetchall()

    def _batch(self, conn: sqlite3.Connection, batch_id: str) -> ImportBatch:
        row = conn.execute("SELECT * FROM import_batches WHERE id=?", (batch_id,)).fetchone()
        items = self._rows(conn, batch_id)
        if row is None or not items:
            raise KeyError(batch_id)
        paused = conn.execute(
            "SELECT reason FROM import_pauses WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return ImportBatch(
            batch_id,
            [item["work_id"] for item in items if item["state"] != "skipped"],
            [item["work_id"] for item in items if item["state"] in {"pending", "writing"}],
            [item["work_id"] for item in items if item["state"] == "skipped"],
            row["remaining"],
            paused["reason"] if paused else None,
            self.platform.pause_messages.get(
                paused["reason"], "处理已暂停，勾选都保留。请把这句话发给负责开发的 AI 排查。"
            ) if paused else None,
        )

    def _sync_rows(self, rows: list[sqlite3.Row]) -> None:
        rows = [
            row
            for row in rows
            if not row["synced"]
            and row["state"] in {"skipped", "imported", "failed", "unavailable"}
        ]
        if not rows:
            return
        self.verify_path(self.checklist)
        if not self.checklist.is_file():
            raise ImportConflict("待选清单不存在")

        def transform(text: str) -> str:
            return sync_import_rows(text, rows, self.platform)

        update_checklist(self.checklist, transform, lock_path=self.checklist_lock)
        with self.db.connect() as conn:
            conn.executemany(
                "UPDATE import_items SET synced=1 WHERE batch_id=? AND platform=? AND work_id=?",
                [(row["batch_id"], self.platform.key, row["work_id"]) for row in rows],
            )

    def _recover(self) -> None:
        from .source_writer import recover_writes

        with self.db.connect() as conn:
            if conn.execute(
                "SELECT 1 FROM import_undo_runs JOIN import_items USING(batch_id) "
                "WHERE completed=0 AND platform=?", (self.platform.key,),
            ).fetchone():
                raise ImportConflict("有未完成的批次撤销，请先继续撤销")
            rows = conn.execute(
                "SELECT * FROM import_items WHERE platform=? AND state='writing'",
                (self.platform.key,),
            ).fetchall()
        recover_writes(self, rows)

    def _selection(self, conn: sqlite3.Connection):
        from .source_writer import existing_sources

        self.verify_path(self.checklist)
        try:
            text = self.checklist.read_text()
        except FileNotFoundError:
            return None
        rows = checklist_rows(text, platform=self.platform)
        selected = parse_selection(text, platform=self.platform)
        existing = existing_sources(self)
        for item in conn.execute(
            "SELECT work_id, source_name FROM import_items WHERE platform=? AND state='imported'",
            (self.platform.key,),
        ):
            existing.setdefault(item["work_id"], item["source_name"])
        pending = [
            key for key in selected if key not in existing
            and not is_unavailable_row(rows[key], self.platform)
        ]
        return rows, selected, existing, pending

    def pending_selection(self) -> list[str]:
        with self.db.connect() as conn:
            selection = self._selection(conn)
            if selection is None:
                return []
            _, _, _, pending = selection
            active = conn.execute(
                "SELECT work_id FROM import_items WHERE platform=? "
                "AND state IN ('pending','writing') ORDER BY position", (self.platform.key,),
            )
            return list(dict.fromkeys(pending + [row[0] for row in active]))

    def start_selected_batch(self) -> ImportBatch | None:
        with self._locked():
            self._recover()
            with self.db.connect() as conn:
                last = conn.execute(
                    "SELECT id FROM import_batches WHERE EXISTS "
                    "(SELECT 1 FROM import_items WHERE batch_id=id AND platform=?) "
                    "ORDER BY rowid DESC LIMIT 1", (self.platform.key,),
                ).fetchone()
                if last:
                    self._sync_rows(self._rows(conn, last["id"]))
                    active = self._batch(conn, last["id"])
                    if active.pending:
                        return active
                selection = self._selection(conn)
                if selection is None:
                    return None
                rows, selected, existing, pending = selection
                skipped = [work_id for work_id in selected if work_id in existing]
                if not pending and not skipped:
                    return None
                if not pending and last and active.skipped == skipped and not active.work_ids:
                    return active
                prefix = datetime.now().strftime("B-%Y%m%d-")
                count = conn.execute(
                    "SELECT count(*) FROM import_batches WHERE id LIKE ?", (prefix + "%",)
                ).fetchone()[0]
                batch_id = f"{prefix}{count + 1}"
                conn.execute(
                    "INSERT INTO import_batches VALUES (?, ?)",
                    (batch_id, max(0, len(pending) - 20)),
                )
                actual = set(pending[:20])
                conn.executemany(
                    """INSERT INTO import_items
                       (batch_id,platform,work_id,position,original_row,state,source_name)
                       VALUES (?,?,?,?,?,?,?)""",
                    [
                        (
                            batch_id,
                            self.platform.key,
                            work_id,
                            index,
                            rows[work_id],
                            "skipped" if work_id in existing else "pending",
                            existing.get(work_id),
                        )
                        for index, work_id in enumerate(selected)
                        if work_id in actual or work_id in existing
                    ],
                )
                result = self._batch(conn, batch_id)
            with self.db.connect() as conn:
                self._sync_rows(self._rows(conn, batch_id))
            return result

    def get_import_batch(self, batch_id: str) -> ImportBatch:
        with self._locked():
            with self.db.connect() as conn:
                self._batch(conn, batch_id)
            self._recover()
            with self.db.connect() as conn:
                batch = self._batch(conn, batch_id)
                self._sync_rows(self._rows(conn, batch_id))
                return batch

    def resume_batch(self, batch_id: str) -> None:
        with self._locked(), self.db.connect() as conn:
            self._batch(conn, batch_id)
            conn.execute("DELETE FROM import_pauses WHERE batch_id=?", (batch_id,))

    def _pause_batch(self, batch_id: str, reason: str) -> None:
        with self._locked(), self.db.connect() as conn:
            self._batch(conn, batch_id)
            conn.execute("INSERT OR REPLACE INTO import_pauses VALUES (?, ?)", (batch_id, reason))

    def _record_unavailable(self, batch_id: str, work_id: str, reason: str) -> None:
        with self._locked():
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE import_items SET state='unavailable',failure_reason=? "
                    "WHERE batch_id=? AND platform=? AND work_id=? AND state='pending'",
                    (reason, batch_id, self.platform.key, work_id),
                )
            with self.db.connect() as conn:
                self._sync_rows([self._item(conn, batch_id, work_id)])

    def record_prepare_error(self, batch_id: str, work_id: str, exc: PrepareError) -> None:
        """Pause the batch or record one unavailable or failed work."""
        if isinstance(exc, CollectionPausedError):
            self._pause_batch(batch_id, exc.reason)
        elif isinstance(exc, (BrowserAuthRequiredError, CookieRequiredError)):
            self._pause_batch(batch_id, "login")
        elif isinstance(exc, VideoUnavailableError):
            self._record_unavailable(
                batch_id, work_id, exc.details.get("user_reason", "作品已删除、设为私密或不可访问")
            )
        elif isinstance(exc, ExternalToolError):
            self.record_failure(
                batch_id, work_id, exc.details.get("user_reason", "本地采集或媒体处理失败")
            )
        else:
            raise TypeError(f"不是导入准备阶段的已知错误：{type(exc).__name__}")

    def original_row(self, batch_id: str, work_id: str) -> str:
        """The checklist row as it was when the batch started."""
        with self.db.connect() as conn:
            return self._item(conn, batch_id, work_id)["original_row"]

    def _item(self, conn: sqlite3.Connection, batch_id: str, work_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM import_items WHERE batch_id=? AND platform=? AND work_id=?",
            (batch_id, self.platform.key, work_id),
        ).fetchone()
        if row is None:
            self._batch(conn, batch_id)
            raise KeyError((batch_id, work_id))
        return row

    def record_failure(self, batch_id: str, work_id: str, reason: str) -> None:
        with self._locked():
            with self.db.connect() as conn:
                row = self._item(conn, batch_id, work_id)
                if row["state"] == "pending":
                    failures = conn.execute(
                        """INSERT INTO import_failures(platform,work_id,count) VALUES (?,?,1)
                           ON CONFLICT(platform,work_id) DO UPDATE SET count=count+1
                           RETURNING count""",
                        (self.platform.key, work_id),
                    ).fetchone()[0]
                    conn.execute(
                        """UPDATE import_items SET state='failed',failure_no=?,failure_reason=?
                           WHERE batch_id=? AND platform=? AND work_id=?""",
                        (failures, reason, batch_id, self.platform.key, work_id),
                    )
                elif row["state"] != "failed":
                    raise ImportConflict("当前条目不能记为普通失败")
            with self.db.connect() as conn:
                self._sync_rows([self._item(conn, batch_id, work_id)])

    def _mark_imported(self, batch_id: str, work_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE import_items SET state='imported' "
                "WHERE batch_id=? AND platform=? AND work_id=?",
                (batch_id, self.platform.key, work_id),
            )
            conn.execute(
                "DELETE FROM import_failures WHERE platform=? AND work_id=?",
                (self.platform.key, work_id),
            )

    def commit_source(
        self,
        batch_id: str,
        work_id: str,
        name: str,
        markdown: str,
        *,
        no_content: bool = False,
        review_reason: str = "",
        topic: str = "",
        candidate_topic: str = "",
        attachments: dict[str, bytes] | None = None,
        removed: tuple[str, ...] = (),
    ) -> Path:
        from .source_writer import commit_source

        return commit_source(
            self, batch_id, work_id, name, markdown, no_content=no_content,
            review_reason=review_reason, topic=topic, candidate_topic=candidate_topic,
            attachments=attachments, removed=removed,
        )
