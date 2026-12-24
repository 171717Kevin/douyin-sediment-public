import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from douyin_wiki import import_batch
from douyin_wiki.errors import VideoUnavailableError
from douyin_wiki.import_undo import ImportUndo, write_batch_report
from douyin_wiki.inbox import (
    ChecklistConflict,
    apply_import_status,
    checklist_rows,
    parse_selection,
    refresh_checklist,
    restore_imported_rows,
    row_remark,
    update_checklist,
)
from douyin_wiki.inbox_render import ChecklistItem, render_checklist
from tests.test_import_batch import IDS, note, service

FIXTURES = Path(__file__).parent / "fixtures/v0_3"


def test_douyin_v0_3(tmp_path):
    data = json.loads((FIXTURES / "inputs.json").read_text())
    first = [ChecklistItem(**item) for item in data["first"]]
    second = [ChecklistItem(**item) for item in data["second"]]
    rendered = render_checklist(first, datetime.fromisoformat(data["first_at"]))
    assert rendered.encode() == (FIXTURES / "douyin_checklist_first.md").read_bytes()

    path = tmp_path / "checklist.md"
    path.write_bytes((FIXTURES / "douyin_checklist_edited.md").read_bytes())
    edited = path.read_text()
    assert parse_selection(edited) == [first[0].work_id, first[2].work_id]
    rows = checklist_rows(edited)
    assert rows == dict(zip(
        [item.work_id for item in first],
        [line for line in edited.splitlines() if line.startswith("- [")],
        strict=True,
    ))
    assert row_remark(rows[first[0].work_id]) == "想看第二段"
    assert row_remark(rows[first[2].work_id]) == "备注在标记后"
    refresh_checklist(
        path, second, datetime.fromisoformat(data["second_at"]), lock_path=tmp_path / "lock"
    )
    assert path.read_bytes() == (FIXTURES / "douyin_checklist_after_refresh.md").read_bytes()


def test_xiaohongshu_checklist(tmp_path):
    from douyin_wiki.sediment_platforms import XIAOHONGSHU

    item = ChecklistItem("abcdef0123456789", "作品", "", "", "", checked=True, remark="备注")
    now = datetime.now()
    text = render_checklist([item], now, platform=XIAOHONGSHU)
    assert text.startswith("# 小红书待选清单\n")
    assert "> 勾选想沉淀的。小红书的处理在 v0.4.1 提供，现在可以先勾选。\n" in text
    assert text.endswith(f" ^xhs{item.work_id}\n")
    assert parse_selection(text, platform=XIAOHONGSHU) == [item.work_id]
    row = checklist_rows(text, platform=XIAOHONGSHU)[item.work_id]
    assert row_remark(row, platform=XIAOHONGSHU) == "备注"
    updated = apply_import_status(text, item.work_id, source="来源", platform=XIAOHONGSHU)
    assert "已入库 1" in updated
    assert restore_imported_rows(updated, {item.work_id: "来源"}, platform=XIAOHONGSHU) == text
    with pytest.raises(ChecklistConflict):
        parse_selection(f"- [x] ^xhs{IDS[0]}")
    with pytest.raises(ChecklistConflict):
        parse_selection(f"- [x] ^dy{IDS[0]}", platform=XIAOHONGSHU)
    path = tmp_path / XIAOHONGSHU.checklist
    for items in ([], [item]):
        refresh_checklist(path, items, now, lock_path=tmp_path / "lock", platform=XIAOHONGSHU)
    assert parse_selection(path.read_text(), platform=XIAOHONGSHU) == [item.work_id]


@pytest.mark.parametrize("invalid", ["A" * 16, "a" * 15, "a" * 33, "g" * 16])
def test_invalid_xiaohongshu_id(tmp_path, invalid):
    from douyin_wiki.sediment_platforms import XIAOHONGSHU

    with pytest.raises(ChecklistConflict):
        parse_selection(f"- [x] ^xhs{invalid}", platform=XIAOHONGSHU)
    with pytest.raises(ChecklistConflict):
        refresh_checklist(
            tmp_path / "list.md", [ChecklistItem(invalid, "", "", "", "")],
            datetime.now(), lock_path=tmp_path / "lock", platform=XIAOHONGSHU,
        )


def test_replaced_checklist_lock(tmp_path):
    batches, path = service(tmp_path, IDS[:1])
    before = path.read_bytes()
    lock = batches.checklist_lock
    update_checklist(path, lambda text: text, lock_path=lock)
    lock.unlink()
    target = tmp_path / "other" / "target"
    target.parent.mkdir()
    lock.symlink_to(target)
    with pytest.raises(ChecklistConflict, match="清单锁"):
        update_checklist(path, lambda text: text + "修改", lock_path=lock)
    assert not target.exists()
    assert path.read_bytes() == before


def test_symlink_lock_leaves_missing_parent_absent(tmp_path):
    path = tmp_path / "missing" / "list.md"
    lock = tmp_path / "state.inbox.lock"
    target = tmp_path / "other" / "target"
    target.parent.mkdir()
    lock.symlink_to(target)
    with pytest.raises(ChecklistConflict, match="清单锁"):
        update_checklist(path, lambda text: text + "修改", lock_path=lock)
    assert not path.parent.exists()
    assert not target.exists()


def _foreign_rows(conn):
    return {
        table: [tuple(row) for row in conn.execute(
            f"SELECT * FROM {table} WHERE platform='xiaohongshu' ORDER BY rowid"
        )]
        for table in (
            "import_items", "import_failures", "import_attachments",
            "import_source_feedback", "import_source_removed",
        )
    }


def test_same_work_across_platforms(tmp_path):
    work_id = IDS[0]
    batches, path = service(tmp_path, [work_id])
    first = batches.start_selected_batch()
    with batches.db.connect() as conn:
        conn.execute("INSERT INTO import_failures VALUES ('xiaohongshu',?,7)", (work_id,))
        conn.execute(
            "INSERT INTO import_items "
            "(batch_id,platform,work_id,position,original_row,state,source_name) "
            "VALUES (?,'xiaohongshu',?,0,'其他作品','imported','其他.md')",
            (first.id, work_id),
        )
        before = _foreign_rows(conn)
    batches.record_failure(first.id, work_id, "超时")
    assert "失败 1 次" in path.read_text()
    with batches.db.connect() as conn:
        assert _foreign_rows(conn) == before
        assert dict(conn.execute("SELECT platform,count FROM import_failures")) == {
            "douyin": 1, "xiaohongshu": 7,
        }
    retry = batches.start_selected_batch()
    assert retry.pending == [work_id]
    batches.commit_source(retry.id, work_id, "来源.md", note(work_id))
    with batches.db.connect() as conn:
        assert _foreign_rows(conn) == before
        assert not conn.execute("SELECT * FROM import_failures WHERE platform='douyin'").fetchall()


def test_same_batch_report_and_undo(tmp_path):
    work_id = IDS[0]
    batches, _ = service(tmp_path, [work_id])
    batch = batches.start_selected_batch()
    source = batches.commit_source(
        batch.id, work_id, "来源.md", note(work_id), attachments={"cover.png": b"cover"},
        review_reason="抖音反馈", removed=("抖音段落",),
    )
    folder = batches.sources / "附件" / work_id
    other = folder / "other.png"
    other.write_bytes(b"other")
    with batches.db.connect() as conn:
        args = (batch.id, work_id)
        conn.execute(
            "INSERT INTO import_items "
            "(batch_id,platform,work_id,position,original_row,state,source_name) "
            "VALUES (?,'xiaohongshu',?,0,'其他作品','imported','其他.md')", args,
        )
        conn.execute(
            "INSERT INTO import_attachments VALUES (?,'xiaohongshu',?,'other.png','other')", args
        )
        conn.execute(
            "INSERT INTO import_source_feedback VALUES (?,'xiaohongshu',?,0,'其他反馈','','')",
            args,
        )
        conn.execute(
            "INSERT INTO import_source_removed VALUES (?,'xiaohongshu',?,0,'其他段落')", args
        )
        before = _foreign_rows(conn)
    report = write_batch_report(batches, batch.id, datetime.now(), "1s")
    assert "抖音反馈" in report.read_text()
    assert "抖音段落" in report.read_text()
    assert "其他" not in report.read_text()
    undo = ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    assert set(preview.files) == {source, folder / "cover.png"}
    trash = undo.undo_batch(batch.id, preview.confirmation)
    for file in preview.files:
        assert not file.exists()
        assert (trash / file.relative_to(batches.vault)).is_file()
    assert other.read_bytes() == b"other"
    with batches.db.connect() as conn:
        assert _foreign_rows(conn) == before
        row = conn.execute("SELECT state FROM import_items WHERE platform='douyin'").fetchone()
        assert row[0] == "undone"


@pytest.mark.parametrize("recover", [True, False], ids=["recover", "retry"])
def test_writing_attachments_are_scoped(tmp_path, monkeypatch, recover):
    work_id = IDS[0]
    batches, path = service(tmp_path, [work_id])
    batch = batches.start_selected_batch()
    source = batches.sources / "来源.md"
    folder = batches.sources / "附件" / work_id
    publish = import_batch._publish_file

    def interrupt(target, content):
        if target != source or recover:
            publish(target, content)
        if target == source:
            raise InterruptedError

    def commit():
        return batches.commit_source(
            batch.id, work_id, source.name, note(work_id), attachments={"cover.png": b"cover"}
        )

    with monkeypatch.context() as patch:
        patch.setattr(import_batch, "_publish_file", interrupt)
        with pytest.raises(InterruptedError):
            commit()
    assert source.exists() == recover
    other = folder / "other.png"
    other.write_bytes(b"other")
    with batches.db.connect() as conn:
        assert conn.execute(
            "SELECT state FROM import_items WHERE platform='douyin'"
        ).fetchone()[0] == "writing"
        conn.execute(
            "INSERT INTO import_items "
            "(batch_id,platform,work_id,position,original_row,state,source_name) "
            "VALUES (?,'xiaohongshu',?,0,'其他作品','writing','其他.md')",
            (batch.id, work_id),
        )
        conn.execute(
            "INSERT INTO import_attachments VALUES (?,'xiaohongshu',?,'other.png',?)",
            (batch.id, work_id, import_batch._digest(other.read_bytes())),
        )
        before = _foreign_rows(conn)
    verify_path = batches.verify_path

    def verify_douyin_only(target):
        assert target != other
        verify_path(target)

    monkeypatch.setattr(batches, "verify_path", verify_douyin_only)
    if recover:
        assert batches.get_import_batch(batch.id).pending == []
    else:
        assert commit() == source
    assert source.read_text() == note(work_id)
    assert "✅ 已入库" in path.read_text()
    assert (folder / "cover.png").read_bytes() == b"cover"
    assert other.read_bytes() == b"other"
    with batches.db.connect() as conn:
        assert _foreign_rows(conn) == before
        assert conn.execute(
            "SELECT state FROM import_items WHERE platform='douyin'"
        ).fetchone()[0] == "imported"


@pytest.mark.parametrize("state", ["unavailable", "skipped", "imported"])
def test_same_batch_pending_isolation(tmp_path, state):
    work_id = IDS[0]
    batches, _ = service(tmp_path, [work_id])
    batch = batches.start_selected_batch()
    with batches.db.connect() as conn:
        conn.execute(
            "INSERT INTO import_items (batch_id,platform,work_id,position,original_row) "
            "VALUES (?,'xiaohongshu',?,0,'其他作品')", (batch.id, work_id),
        )
        before = _foreign_rows(conn)
    if state == "unavailable":
        batches.record_prepare_error(batch.id, work_id, VideoUnavailableError("作品不可用"))
    else:
        if state == "skipped":
            batches.sources.mkdir(parents=True)
            (batches.sources / "已有.md").write_text(note(work_id))
        batches.commit_source(batch.id, work_id, "来源.md", note(work_id))
    with batches.db.connect() as conn:
        assert _foreign_rows(conn) == before
        assert conn.execute(
            "SELECT state FROM import_items WHERE platform='douyin' AND batch_id=? AND work_id=?",
            (batch.id, work_id),
        ).fetchone()[0] == state


def test_foreign_only_item_not_found(tmp_path):
    batches, _ = service(tmp_path, IDS[:1])
    batch = batches.start_selected_batch()
    with batches.db.connect() as conn:
        conn.execute(
            "INSERT INTO import_items (batch_id,platform,work_id,position,original_row) "
            "VALUES (?,'xiaohongshu',?,1,'其他作品')", (batch.id, IDS[1]),
        )
    with pytest.raises(KeyError):
        batches.original_row(batch.id, IDS[1])


def test_batch_passes_platform_to_checklist_and_undo(tmp_path):
    batches, path = service(tmp_path, IDS[:3])
    batches.platform = replace(batches.platform, marker="test")
    path.write_text(path.read_text().replace("^dy", "^test"))
    batch = batches.start_selected_batch()
    assert batch.pending == IDS[:3]
    batches.record_failure(batch.id, IDS[0], "超时")
    batches.record_prepare_error(batch.id, IDS[1], VideoUnavailableError("作品不可用"))
    batches.commit_source(batch.id, IDS[2], "来源.md", note(IDS[2]))
    text = path.read_text()
    assert "失败 1 次" in text and "不可用" in text and "已入库" in text
    undo = ImportUndo(batches)
    preview = undo.prepare_batch_undo(batch.id)
    undo.undo_batch(batch.id, preview.confirmation)
    assert "已入库" not in path.read_text()
    assert parse_selection(path.read_text(), platform=batches.platform) == IDS[:3]
