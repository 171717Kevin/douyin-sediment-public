import os
from datetime import datetime

import pytest

from douyin_wiki import import_undo, sediment_mcp
from tests.test_import_batch import IDS, note, service


def imported(tmp_path, *, attachments=None):
    batches, checklist = service(tmp_path, IDS[:2])
    batch = batches.start_selected_batch()
    first = batches.commit_source(
        batch.id, IDS[0], "第一篇.md", note(IDS[0]), attachments=attachments
    )
    second = batches.commit_source(batch.id, IDS[1], "第二篇.md", note(IDS[1]))
    return batches, checklist, batch, first, second


def test_confirmed_undo_restores_checklist_and_keeps_latest_remarks(tmp_path):
    batches, checklist, batch, first, second = imported(tmp_path)
    before = checklist.read_text().replace("// 备注", "// 新备注")
    checklist.write_text(before)
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    assert len(preview.files) == 2
    with pytest.raises(import_undo.UndoConflict):
        undo.undo_batch(batch.id, "")
    assert first.exists() and second.exists()
    trash = undo.undo_batch(batch.id, preview.confirmation)
    assert (trash / first.relative_to(batches.vault)).read_text() == note(IDS[0])
    assert not second.exists()
    assert "已入库" not in checklist.read_text()
    assert checklist.read_text().count("- [x]") == 2
    assert checklist.read_text().count("// 新备注") == 2
    assert batches.start_selected_batch().work_ids == IDS[:2]


@pytest.mark.parametrize("change", ["edited", "moved", "integrated"])
def test_conflict_after_preview_preserves_other_sources(tmp_path, change):
    batches, _, batch, first, second = imported(tmp_path)
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    if change == "moved":
        first.rename(first.with_name("改名.md"))
    else:
        first.write_text(note(IDS[0]) + ("用户编辑" if change == "edited" else "已整合"))
    with pytest.raises(import_undo.UndoConflict, match="第一篇"):
        undo.undo_batch(batch.id, preview.confirmation)
    assert second.exists()
    assert not (batches.vault / ".trash").exists()


def test_undo_resumes_after_one_move(tmp_path, monkeypatch):
    batches, checklist, batch, first, second = imported(
        tmp_path, attachments={"cover.png": b"cover"}
    )
    folder = batches.sources / "附件" / IDS[0]
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    move = import_undo._move
    with monkeypatch.context() as patch:

        def interrupt(source, target):
            if source == second:
                raise InterruptedError
            move(source, target)

        patch.setattr(import_undo, "_move", interrupt)
        with pytest.raises(InterruptedError):
            undo.undo_batch(batch.id, preview.confirmation)
    assert not first.exists() and second.exists()
    assert "已入库" in checklist.read_text()
    trash = import_undo.ImportUndo(batches).undo_batch(batch.id, preview.confirmation)
    assert (trash / second.relative_to(batches.vault)).exists()
    assert not second.exists()
    assert (trash / folder.relative_to(batches.vault) / "cover.png").read_bytes() == b"cover"
    assert not folder.exists()


def test_undo_removes_only_empty_attachment_folders_recorded_for_batch(tmp_path):
    batches, _, batch, *_ = imported(
        tmp_path, attachments={"cover.png": b"cover", "image.png": b"image"}
    )
    attachments = batches.sources / "附件"
    unrelated = attachments / IDS[1]
    unrelated.mkdir()
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)

    undo.undo_batch(batch.id, preview.confirmation)

    assert not (attachments / IDS[0]).exists()
    assert attachments.is_dir() and batches.sources.is_dir()
    assert unrelated.is_dir()


def test_undo_reports_attachment_folder_with_user_file(tmp_path, monkeypatch):
    batches, checklist, batch, *_ = imported(tmp_path, attachments={"cover.png": b"cover"})
    runtime = sediment_mcp.Runtime(batches.vault, batches.db.path.parent)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: runtime)
    folder = batches.sources / "附件" / IDS[0]
    user_file = folder / "我的图片.png"
    user_file.write_bytes(b"user image")
    preview = sediment_mcp.prepare_batch_undo(batch.id)

    result = sediment_mcp.undo_batch(batch.id, preview["confirmation"])

    assert folder.is_dir() and user_file.read_bytes() == b"user image"
    assert not (folder / "cover.png").exists()
    assert "已入库" not in checklist.read_text()
    assert result["retained_attachment_dirs"] == [str(folder)]


def test_undo_checks_attachment_folder_for_symlink_again_before_cleanup(tmp_path, monkeypatch):
    batches, _, batch, *_ = imported(tmp_path, attachments={"cover.png": b"cover"})
    folder = batches.sources / "附件" / IDS[0]
    target_folder = batches.vault / "05 知识库/30-概念"
    target_folder.mkdir()
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    move = import_undo._move

    def replace_folder_after_move(source, target):
        move(source, target)
        if source.parent == folder:
            folder.rmdir()
            folder.symlink_to(target_folder, target_is_directory=True)

    monkeypatch.setattr(import_undo, "_move", replace_folder_after_move)
    with pytest.raises(import_undo.ImportConflict, match="符号链接"):
        undo.undo_batch(batch.id, preview.confirmation)
    assert folder.is_symlink() and target_folder.is_dir()


def test_rejects_existing_trash_file(tmp_path):
    batches, _, batch, first, second = imported(tmp_path)
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    collision = preview.trash / second.relative_to(batches.vault)
    collision.parent.mkdir(parents=True)
    collision.write_text("既有文件")
    with pytest.raises(import_undo.UndoConflict):
        undo.undo_batch(batch.id, preview.confirmation)
    assert first.exists() and collision.read_text() == "既有文件"


def test_report_has_actual_sources_and_failures(tmp_path):
    batches, _, batch, first, _ = imported(tmp_path)
    report = import_undo.write_batch_report(
        batches, batch.id, datetime(2026, 11, 14, 21, 40), "1 分钟"
    )
    assert report.parent == batches.checklist.parent
    assert "成功 2" in report.read_text()
    assert f"[[{first.stem}]]" in report.read_text()


def test_undo_appends_one_report_annotation_preserving_original_bytes(tmp_path):
    batches, _, batch, *_ = imported(tmp_path)
    report = import_undo.write_batch_report(batches, batch.id, datetime.now(), "1 秒")
    original = report.read_bytes().replace(b"\n", b"\r\n") + "我的备注".encode()
    report.write_bytes(original)
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    trash_path = preview.trash.relative_to(batches.vault)
    date = trash_path.name.rsplit(" ", 1)[-1]
    marker = f"> **已撤销** · {date} · 回收目录 `{trash_path.as_posix()}/`\n"

    undo.undo_batch(batch.id, preview.confirmation)
    assert report.read_bytes() == original + b"\n\n" + marker.encode()
    undo.undo_batch(batch.id, preview.confirmation)
    assert report.read_bytes() == original + b"\n\n" + marker.encode()


@pytest.mark.parametrize("delete_after_preview", [False, True])
def test_undo_skips_missing_report(tmp_path, delete_after_preview):
    batches, checklist, batch, first, _ = imported(tmp_path)
    report = checklist.parent / f"抖音批次报告 {batch.id}.md"
    if delete_after_preview:
        import_undo.write_batch_report(batches, batch.id, datetime.now(), "1 秒")
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    if delete_after_preview:
        report.unlink()

    trash = undo.undo_batch(batch.id, preview.confirmation)

    assert not report.exists()
    assert (trash / first.relative_to(batches.vault)).is_file()


@pytest.mark.parametrize("remove_report", [False, True])
def test_undo_preserves_external_report_change_during_atomic_write(
    tmp_path, monkeypatch, remove_report
):
    batches, _, batch, *_ = imported(tmp_path)
    report = import_undo.write_batch_report(batches, batch.id, datetime.now(), "1 秒")
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    fsync = os.fsync

    def change_report_while_staging(descriptor):
        fsync(descriptor)
        if report.exists() and list(report.parent.glob(f".{report.name}.*")):
            if remove_report:
                report.unlink()
            elif report.read_text() != "用户的新内容\n":
                report.write_text("用户的新内容\n")

    monkeypatch.setattr(os, "fsync", change_report_while_staging)
    undo.undo_batch(batch.id, preview.confirmation)

    if remove_report:
        assert not report.exists()
    else:
        assert report.read_text().startswith("用户的新内容\n\n> **已撤销**")


def test_undo_resumes_after_report_annotation_was_written(tmp_path, monkeypatch):
    batches, checklist, batch, *_ = imported(tmp_path, attachments={"cover.png": b"cover"})
    folder = batches.sources / "附件" / IDS[0]
    report = import_undo.write_batch_report(batches, batch.id, datetime.now(), "1 秒")
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    update = import_undo.update_checklist

    def interrupt(path, *args, **kwargs):
        if path == checklist:
            raise InterruptedError
        return update(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(import_undo, "update_checklist", interrupt)
        with pytest.raises(InterruptedError):
            undo.undo_batch(batch.id, preview.confirmation)
    assert not folder.exists()
    annotated = report.read_text()
    assert annotated.count("**已撤销**") == 1

    import_undo.ImportUndo(batches).undo_batch(batch.id, preview.confirmation)

    assert report.read_text() == annotated
    assert "已入库" not in checklist.read_text()


def test_completed_undo_leaves_vault_unchanged(tmp_path):
    batches, _, batch, *_ = imported(tmp_path, attachments={"cover.png": b"cover"})
    report = import_undo.write_batch_report(batches, batch.id, datetime.now(), "1 秒")
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    undo.undo_batch(batch.id, preview.confirmation)
    # Model a completed batch from before the fix that still has an empty folder and old report.
    folder = batches.sources / "附件" / IDS[0]
    folder.mkdir(exist_ok=True)
    report.write_text("旧报告\n")

    def snapshot():
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in batches.vault.rglob("*")
        }

    before = snapshot()
    assert undo.undo_batch(batch.id, preview.confirmation) == preview.trash
    assert snapshot() == before


@pytest.mark.parametrize("changed", [False, True])
def test_batch_owned_attachment_moves_only_if_unchanged(tmp_path, changed):
    batches, _, batch, first, _ = imported(tmp_path)
    folder = batches.sources / "附件" / IDS[0]
    folder.mkdir(parents=True)
    cover = folder / "cover.png"
    cover.write_bytes(b"preview")
    sibling = folder / "user.png"
    sibling.write_bytes(b"user")
    with batches.db.connect() as conn:
        conn.execute(
            "INSERT INTO import_attachments (batch_id,platform,work_id,name,digest) "
            "VALUES (?,'douyin',?,?,?)",
            (batch.id, IDS[0], cover.name, import_undo._digest(cover.read_bytes())),
        )
    undo = import_undo.ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    assert cover in preview.files and sibling not in preview.files
    if changed:
        cover.write_bytes(b"edited")
        with pytest.raises(import_undo.UndoConflict, match="cover.png"):
            undo.undo_batch(batch.id, preview.confirmation)
        assert first.exists()
    else:
        trash = undo.undo_batch(batch.id, preview.confirmation)
        assert (trash / cover.relative_to(batches.vault)).read_bytes() == b"preview"
        assert not cover.exists()
    assert sibling.read_bytes() == b"user"


def test_report_keeps_review_feedback_and_skips_overwriting_user_edits(tmp_path):
    batches, _ = service(tmp_path, IDS[:2])
    batch = batches.start_selected_batch()
    batches.commit_source(
        batch.id, IDS[0], "音乐.md", note(IDS[0]), no_content=True, review_reason="没有口播"
    )
    batches.record_failure(batch.id, IDS[1], "转写超时")
    finished = datetime(2026, 11, 14, 21, 40)
    report = import_undo.write_batch_report(batches, batch.id, finished, "1 分钟")
    content = report.read_text()
    assert "无可提炼内容 1" in content and "没有口播" in content and "转写超时" in content
    report.write_text(content + "我的备注")
    import_undo.write_batch_report(batches, batch.id, finished, "2 分钟")
    assert report.read_text() == content + "我的备注"


def test_report_preserves_file_created_while_it_is_staging(tmp_path, monkeypatch):
    batches, checklist, batch, *_ = imported(tmp_path)
    report = checklist.parent / f"抖音批次报告 {batch.id}.md"
    fsync = os.fsync

    def create_report_while_staging(descriptor):
        fsync(descriptor)
        if not report.exists():
            report.touch()

    monkeypatch.setattr(os, "fsync", create_report_while_staging)

    assert import_undo.write_batch_report(batches, batch.id, datetime.now(), "1 秒") == report
    assert report.read_bytes() == b""
