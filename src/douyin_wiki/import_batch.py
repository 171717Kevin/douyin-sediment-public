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
    apply_import_status,
    checklist_rows,
    is_unavailable_row,
    parse_selection,
    update_checklist,
)
from .sediment_platforms import DOUYIN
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


def _video_id(content: bytes) -> str | None:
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
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]+", value) else None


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


class ImportBatches:
    def __init__(self, db: Database, vault: Path) -> None:
        self.db = db
        self.vault = vault
        if (db.path.parent.resolve() / db.path.name).is_relative_to(vault.resolve()):
            raise ValueError("导入状态库必须位于 Vault 外")
        self.sources = vault / "05 知识库/10-原始资料/抖音"
        self.platform = DOUYIN
        self.checklist = vault / self.platform.checklist
        self.checklist_lock = db.path.with_suffix(".inbox.lock")
        self.upgrade_notice = initialize_state(db)

    def _locked(self):
        return import_lock(self.db.path)

    def verify_path(self, path: Path) -> None:
        for part in (path, *path.parents):
            if part.is_symlink():
                raise ImportConflict("导入路径含符号链接")

    def _existing_sources(self) -> dict[str, str]:
        self.verify_path(self.sources)
        found = {}
        for path in self.sources.glob("*.md"):
            if path.is_symlink() or not path.is_file():
                continue
            work_id = _video_id(path.read_bytes())
            if work_id in found:
                raise ImportConflict(f"作品 {work_id} 有多个来源笔记")
            if work_id:
                found[work_id] = path.name
        return found

    def _rows(self, conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM import_items WHERE batch_id=? AND platform=? ORDER BY position",
            (batch_id, self.platform.key),
        ).fetchall()

    def _batch(self, conn: sqlite3.Connection, batch_id: str) -> ImportBatch:
        row = conn.execute("SELECT * FROM import_batches WHERE id=?", (batch_id,)).fetchone()
        if row is None:
            raise KeyError(batch_id)
        items = self._rows(conn, batch_id)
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
            CollectionPausedError.messages[paused["reason"]] if paused else None,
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
            for item in rows:
                if item["state"] in {"skipped", "imported"} and item["source_name"]:
                    text = apply_import_status(
                        text, item["work_id"], source=Path(item["source_name"]).stem,
                        platform=self.platform,
                    )
                elif item["state"] == "unavailable":
                    text = apply_import_status(
                        text, item["work_id"], unavailable=True, platform=self.platform
                    )
                elif item["state"] == "failed":
                    text = apply_import_status(
                        text, item["work_id"], failures=item["failure_no"], platform=self.platform
                    )
            return text

        update_checklist(self.checklist, transform, lock_path=self.checklist_lock)
        with self.db.connect() as conn:
            conn.executemany(
                "UPDATE import_items SET synced=1 WHERE batch_id=? AND platform=? AND work_id=?",
                [(row["batch_id"], self.platform.key, row["work_id"]) for row in rows],
            )

    def _recover(self) -> None:
        with self.db.connect() as conn:
            if conn.execute("SELECT 1 FROM import_undo_runs WHERE completed=0").fetchone():
                raise ImportConflict("有未完成的批次撤销，请先继续撤销")
            rows = conn.execute(
                "SELECT * FROM import_items WHERE platform=? AND state='writing'",
                (self.platform.key,),
            ).fetchall()
        for row in rows:
            path = self.sources / row["source_name"]
            self.verify_path(path)
            if not path.exists():
                moved = self._existing_sources().get(row["work_id"])
                if moved:
                    raise ImportConflict(f"作品 {row['work_id']} 的来源路径已改变")
                continue
            if not path.is_file():
                raise ImportConflict(f"来源路径不是文件：{path.name}")
            content = path.read_bytes()
            if _video_id(content) != row["work_id"] or _digest(content) != row["digest"]:
                raise ImportConflict(f"来源内容已改变：{path.name}")
            with self.db.connect() as conn:
                attachments = conn.execute(
                    "SELECT name,digest FROM import_attachments "
                    "WHERE batch_id=? AND platform=? AND work_id=?",
                    (row["batch_id"], self.platform.key, row["work_id"]),
                ).fetchall()
            for asset in attachments:
                validate_attachment_name(asset["name"])
                target = self.sources / "附件" / row["work_id"] / asset["name"]
                self.verify_path(target)
                if not target.is_file() or _digest(target.read_bytes()) != asset["digest"]:
                    raise ImportConflict(f"附件内容冲突：{asset['name']}")
            self._mark_imported(row["batch_id"], row["work_id"])

    def start_selected_batch(self) -> ImportBatch | None:
        with self._locked():
            self._recover()
            with self.db.connect() as conn:
                last = conn.execute(
                    "SELECT id FROM import_batches ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if last:
                    self._sync_rows(self._rows(conn, last["id"]))
                    active = self._batch(conn, last["id"])
                    if active.pending:
                        return active
                self.verify_path(self.checklist)
                try:
                    text = self.checklist.read_text()
                except FileNotFoundError:
                    return None
                rows = checklist_rows(text, platform=self.platform)
                selected = parse_selection(text, platform=self.platform)
                existing = self._existing_sources()
                recorded = conn.execute(
                    "SELECT work_id, source_name FROM import_items "
                    "WHERE platform=? AND state='imported'",
                    (self.platform.key,),
                ).fetchall()
                for row in recorded:
                    existing.setdefault(row["work_id"], row["source_name"])
                skipped = [work_id for work_id in selected if work_id in existing]
                pending = [
                    work_id
                    for work_id in selected
                    if work_id not in existing and not is_unavailable_row(rows[work_id])
                ]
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
            conn.execute("INSERT OR REPLACE INTO import_pauses VALUES (?, ?)", (batch_id, reason))

    def _record_unavailable(self, batch_id: str, work_id: str) -> None:
        with self._locked():
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE import_items SET state='unavailable',failure_reason=? "
                    "WHERE batch_id=? AND platform=? AND work_id=? AND state='pending'",
                    ("作品已删除、设为私密或不可访问", batch_id, self.platform.key, work_id),
                )
            with self.db.connect() as conn:
                self._sync_rows([self._item(conn, batch_id, work_id)])

    def record_prepare_error(self, batch_id: str, work_id: str, exc: PrepareError) -> None:
        """Pause, skip or fail one work when it cannot be downloaded or transcribed.

        Login, captcha and rate limits pause the whole batch without counting a failure;
        a removed or private work is marked unavailable; any other local tool error is an
        ordinary failure. The batch moves on in the last two cases.
        """
        if isinstance(exc, CollectionPausedError):
            self._pause_batch(batch_id, exc.reason)
        elif isinstance(exc, (BrowserAuthRequiredError, CookieRequiredError)):
            self._pause_batch(batch_id, "login")
        elif isinstance(exc, VideoUnavailableError):
            self._record_unavailable(batch_id, work_id)
        elif isinstance(exc, ExternalToolError):
            self.record_failure(batch_id, work_id, "本地采集或媒体处理失败")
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
        if Path(name).name != name or not name.endswith(".md") or any(c in name for c in "[]|\\"):
            raise ValueError("来源笔记文件名无效")
        content = markdown.encode("utf-8")
        if _video_id(content) != work_id:
            raise ValueError("来源笔记 video_id 与待导入作品不一致")
        digest = _digest(content)
        attachments = attachments or {}
        manifest = {}
        for attachment_name, image in attachments.items():
            validate_attachment_name(attachment_name)
            if not image:
                raise ValueError("图片附件为空")
            manifest[attachment_name] = _digest(image)
        folder = self.sources / "附件" / work_id
        with self._locked():
            self._recover()
            existing = None
            with self.db.connect() as conn:
                row = self._item(conn, batch_id, work_id)
                if row["state"] == "imported":
                    self._sync_rows([row])
                    return self.sources / row["source_name"]
                if row["state"] not in {"pending", "writing"}:
                    raise ImportConflict("当前条目不能写入来源笔记")
                if row["state"] == "writing":
                    name = row["source_name"]
                    if digest != row["digest"]:
                        raise ImportConflict("重新提交与已记录的写入内容不一致")
                    recorded = dict(
                        conn.execute(
                            "SELECT name,digest FROM import_attachments "
                            "WHERE batch_id=? AND platform=? AND work_id=?",
                            (batch_id, self.platform.key, work_id),
                        )
                    )
                    if manifest != recorded:
                        raise ImportConflict("重新提交与已记录的附件不一致")

                else:
                    existing = self._existing_sources().get(work_id)
                    if existing:
                        conn.execute(
                            """UPDATE import_items SET state='skipped',source_name=?
                               WHERE batch_id=? AND platform=? AND work_id=?""",
                            (existing, batch_id, self.platform.key, work_id),
                        )
                    else:
                        path = self.sources / name
                        self.verify_path(path)
                        if path.exists():
                            name = f"{path.stem}-{work_id}.md"
                        path = self.sources / name
                        self.verify_path(path)
                        if path.exists():
                            raise ImportConflict(f"来源文件名冲突：{name}")
                        for attachment_name in manifest:
                            target = folder / attachment_name
                            self.verify_path(target)
                            if target.exists():
                                raise ImportConflict(f"附件已存在：{attachment_name}")
                        conn.executemany(
                            "INSERT INTO import_attachments "
                            "(batch_id,platform,work_id,name,digest) "
                            "VALUES (?,?,?,?,?)",
                            [
                                (batch_id, self.platform.key, work_id, attachment_name, fingerprint)
                                for attachment_name, fingerprint in manifest.items()
                            ],
                        )
                        conn.execute(
                            """UPDATE import_items SET state='writing',source_name=?,digest=?
                               WHERE batch_id=? AND platform=? AND work_id=?""",
                            (name, digest, batch_id, self.platform.key, work_id),
                        )
                        conn.execute(
                            "INSERT INTO import_source_feedback "
                            "(batch_id,platform,work_id,no_content,"
                            "review_reason,topic,candidate_topic) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (batch_id, self.platform.key, work_id, no_content, review_reason,
                             topic, candidate_topic),
                        )
                        conn.executemany(
                            "INSERT INTO import_source_removed "
                            "(batch_id,platform,work_id,seq,text) "
                            "VALUES (?,?,?,?,?)",
                            [(batch_id, self.platform.key, work_id, seq, text)
                             for seq, text in enumerate(removed)],
                        )
            if existing is None:
                path = self.sources / name
                self.verify_path(path)
                for attachment_name, image in attachments.items():
                    target = folder / attachment_name
                    self.verify_path(target)
                    if target.exists():
                        if (
                            not target.is_file()
                            or _digest(target.read_bytes()) != manifest[attachment_name]
                        ):
                            raise ImportConflict(f"附件内容冲突：{attachment_name}")
                    else:
                        _publish_file(target, image)
                _publish_file(path, content)
                self._mark_imported(batch_id, work_id)
            else:
                path = self.sources / existing
            with self.db.connect() as conn:
                self._sync_rows([self._item(conn, batch_id, work_id)])
            return path
