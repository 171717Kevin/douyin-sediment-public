"""Preview and resume a confirmed import rollback using the batch ledger."""

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from errno import EEXIST, ENOTEMPTY
from pathlib import Path

from .import_batch import ImportBatches, ImportConflict, _digest, _publish_file
from .inbox import ChecklistConflict, restore_imported_rows, update_checklist
from .inbox_render import ImportResult, render_batch_report


class UndoConflict(ImportConflict):
    """The batch cannot be moved safely."""


@dataclass(frozen=True)
class UndoPreview:
    files: tuple[Path, ...]
    trash: Path
    confirmation: str


@dataclass(frozen=True)
class UndoResult:
    trash: Path
    already_undone: bool
    retained_attachment_dirs: tuple[Path, ...] = ()


def _move(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    os.link(source, target)
    source.unlink()


class ImportUndo:
    def __init__(self, batches: ImportBatches) -> None:
        self.batches = batches

    def _load(
        self, batch_id: str
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row], sqlite3.Row | None]:
        with self.batches.db.connect() as conn:
            self.batches._batch(conn, batch_id)
            rows = self.batches._rows(conn, batch_id)
            journal = conn.execute(
                "SELECT * FROM import_undo_runs WHERE batch_id=?", (batch_id,)
            ).fetchone()
            attachments = conn.execute(
                "SELECT * FROM import_attachments WHERE batch_id=? AND platform=? "
                "ORDER BY work_id,name",
                (batch_id, self.batches.platform.key),
            ).fetchall()
        if any(row["state"] in {"pending", "writing"} for row in rows):
            raise UndoConflict("批次仍有待处理条目")
        expected = "undone" if journal and journal["completed"] else "imported"
        imported = [row for row in rows if row["state"] == expected]
        if not imported:
            raise UndoConflict("本批没有可撤销的来源")
        return imported, attachments, journal

    def _prepare(self, batch_id: str, rows, attachments, journal):
        if not re.fullmatch(r"B-[0-9]{8}-[0-9]+", batch_id):
            raise UndoConflict("批次编号无效")
        trash_name = (
            journal["trash_name"]
            if journal
            else (f"撤销抖音批次 {batch_id} {datetime.now():%Y-%m-%d}")
        )
        trash = self.batches.vault / ".trash" / trash_name
        files = {self.batches.sources / row["source_name"]: row["digest"] for row in rows}
        imported_ids = {row["work_id"] for row in rows}
        attachment_dirs: set[Path] = set()
        for attachment in attachments:
            work_id = attachment["work_id"]
            if work_id not in imported_ids:
                continue
            name = Path(attachment["name"])
            if not re.fullmatch(r"[0-9]+", work_id) or len(name.parts) != 1 or name.name == "..":
                raise UndoConflict("附件记录路径无效")
            folder = self.batches.sources / "附件" / work_id
            attachment_dirs.add(folder)
            files[folder / name] = attachment["digest"]
        payload = repr((batch_id, trash_name, tuple(files.items())))
        confirmation = hashlib.sha256(payload.encode()).hexdigest()
        return UndoPreview(tuple(files), trash, confirmation), files, attachment_dirs

    def _preflight(self, preview: UndoPreview, files: dict[Path, str], resuming: bool) -> None:
        conflicts = []
        for source, digest in files.items():
            target = preview.trash / source.relative_to(self.batches.vault)
            self.batches.verify_path(source)
            self.batches.verify_path(target)
            source_matches = source.is_file() and _digest(source.read_bytes()) == digest
            target_matches = target.is_file() and _digest(target.read_bytes()) == digest
            if source_matches and not target.exists():
                continue
            if (
                resuming
                and target_matches
                and (not source.exists() or (source_matches and source.samefile(target)))
            ):
                continue
            conflicts.append(source.name)
        if conflicts:
            raise UndoConflict(
                "来源或附件已改动、移动、整合，或回收位置有冲突：" + "、".join(conflicts)
            )

    def _checklist_transform(self, rows):
        sources = {row["work_id"]: Path(row["source_name"]).stem for row in rows}

        def restore(text):
            try:
                return restore_imported_rows(text, sources, platform=self.batches.platform)
            except ChecklistConflict as exc:
                raise UndoConflict(str(exc)) from exc

        return restore

    def prepare_batch_undo(self, batch_id: str) -> UndoPreview:
        with self.batches._locked():
            rows, attachments, journal = self._load(batch_id)
            preview, files, _ = self._prepare(batch_id, rows, attachments, journal)
            if not journal or not journal["completed"]:
                self._preflight(preview, files, journal is not None)
                self.batches.verify_path(self.batches.checklist)
                self._checklist_transform(rows)(self.batches.checklist.read_text())
            return preview

    def _clean_attachment_dirs(self, folders: set[Path]) -> tuple[Path, ...]:
        retained = []
        for folder in sorted(folders):
            self.batches.verify_path(folder)
            try:
                os.rmdir(folder)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno not in {EEXIST, ENOTEMPTY}:
                    raise
                retained.append(folder)
        return tuple(retained)

    def _annotate_report(self, batch_id: str, trash: Path) -> None:
        report = self.batches.checklist.parent / f"抖音批次报告 {batch_id}.md"
        self.batches.verify_path(report)
        date = trash.name.rsplit(" ", 1)[-1]
        relative_trash = trash.relative_to(self.batches.vault).as_posix()
        marker = f"> **已撤销** · {date} · 回收目录 `{relative_trash}/`"

        def annotate(text: str) -> str:
            if marker in text.splitlines():
                return text
            separator = ""
            if text and not text.endswith(("\n\n", "\r\n\r\n")):
                separator = "\n" if text.endswith("\n") else "\n\n"
            return text + separator + marker + "\n"

        update_checklist(
            report, annotate, lock_path=self.batches.checklist_lock, existing_only=True
        )

    def undo_batch(self, batch_id: str, confirmation: str) -> Path:
        return self.undo_batch_result(batch_id, confirmation).trash

    def undo_batch_result(self, batch_id: str, confirmation: str) -> UndoResult:
        with self.batches._locked():
            rows, attachments, journal = self._load(batch_id)
            preview, files, attachment_dirs = self._prepare(batch_id, rows, attachments, journal)
            if not confirmation or confirmation != preview.confirmation:
                raise UndoConflict("请先查看并确认本批撤销范围")
            if journal and journal["confirmation"] != confirmation:
                raise UndoConflict("已确认的撤销范围发生变化")
            if journal and journal["completed"]:
                return UndoResult(preview.trash, already_undone=True)
            self._preflight(preview, files, journal is not None)
            self.batches.verify_path(self.batches.checklist)
            restore = self._checklist_transform(rows)
            restore(self.batches.checklist.read_text())
            if journal is None:
                with self.batches.db.connect() as conn:
                    conn.execute(
                        "INSERT INTO import_undo_runs VALUES (?, ?, ?, 0)",
                        (batch_id, confirmation, preview.trash.name),
                    )
            for source in preview.files:
                target = preview.trash / source.relative_to(self.batches.vault)
                if not source.exists():
                    continue
                if target.exists() and source.samefile(target):
                    source.unlink()
                else:
                    _move(source, target)
            retained = self._clean_attachment_dirs(attachment_dirs)
            self._annotate_report(batch_id, preview.trash)
            update_checklist(
                self.batches.checklist, restore, lock_path=self.batches.checklist_lock
            )
            with self.batches.db.connect() as conn:
                conn.execute(
                    "UPDATE import_items SET state='undone',synced=1 "
                    "WHERE batch_id=? AND platform=? AND state='imported'",
                    (batch_id, self.batches.platform.key),
                )
                conn.execute(
                    "UPDATE import_undo_runs SET completed=1 WHERE batch_id=?", (batch_id,)
                )
            return UndoResult(
                preview.trash, already_undone=False, retained_attachment_dirs=retained
            )


# Checkbox, then the markers and status that render_checklist_line puts before the title.
_ROW_PREFIX = re.compile(
    r"^\s*- \[[ xX]\] (?:🆕 )?(?:🖼 )?"
    r"(?:✅ 已入库 · |⚠️ 不可用(?:（[^）]*）)? ?· |❌ [^·]*· )?"
)


def write_batch_report(
    batches: ImportBatches, batch_id: str, finished_at: datetime, machine_duration: str
) -> Path | None:
    """Write the report once every work has ended; ``None`` while the batch is paused."""
    with batches._locked():
        with batches.db.connect() as conn:
            # Checked under the batch lock, which pausing also takes, so no pause slips in.
            if batches._batch(conn, batch_id).pause_reason:
                return None
            rows = batches._rows(conn, batch_id)
            feedback = {
                row["work_id"]: row
                for row in conn.execute(
                    "SELECT * FROM import_source_feedback WHERE batch_id=? AND platform=?",
                    (batch_id, batches.platform.key),
                )
            }
            removed: dict[str, list[str]] = {}
            for item in conn.execute(
                "SELECT work_id,text FROM import_source_removed WHERE batch_id=? "
                "AND platform=? ORDER BY work_id,seq",
                (batch_id, batches.platform.key),
            ):
                removed.setdefault(item["work_id"], []).append(item["text"])
        if any(row["state"] in {"pending", "writing"} for row in rows):
            raise ImportConflict("批次尚未结束")
        results = []
        for row in rows:
            title = _ROW_PREFIX.sub("", row["original_row"])
            title = title.split(" · ", 1)[0] or row["work_id"]
            if row["state"] in {"imported", "undone"}:
                details = feedback.get(row["work_id"])
                result = ImportResult(
                    title,
                    "no_content" if details and details["no_content"] else "success",
                    source_title=Path(row["source_name"]).stem,
                    review_reason=details["review_reason"] if details else "",
                    topic=details["topic"] if details else "",
                    candidate_topic=details["candidate_topic"] if details else "",
                    removed=tuple(removed.get(row["work_id"], ())),
                )
            elif row["state"] == "skipped":
                result = ImportResult(title, "skipped", "已入库")
            elif row["state"] == "unavailable":
                result = ImportResult(title, "unavailable", row["failure_reason"])
            else:
                result = ImportResult(title, "failed", row["failure_reason"] or "处理失败")
            results.append(result)
        report = batches.checklist.parent / f"抖音批次报告 {batch_id}.md"
        batches.verify_path(report)
        if not report.is_file():
            content = render_batch_report(batch_id, finished_at, machine_duration, results)
            _publish_file(report, content.encode("utf-8"), keep_existing=True)
        return report
