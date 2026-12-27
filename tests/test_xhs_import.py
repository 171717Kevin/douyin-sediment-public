from datetime import datetime

import pytest

from douyin_wiki import import_batch
from douyin_wiki.database import Database
from douyin_wiki.errors import ExternalToolError, VideoUnavailableError
from douyin_wiki.import_batch import ImportBatches, ImportConflict
from douyin_wiki.import_undo import ImportUndo, write_batch_report
from douyin_wiki.inbox import apply_import_status, restore_imported_rows
from douyin_wiki.sediment_platforms import DOUYIN, XIAOHONGSHU

ID = "1" * 24
OTHER = "a" * 24
ROW = f"- [x] 🆕 🎬 标题 · [▶](<https://example.invalid/>) // 备注 ^xhs{ID}\n"


def service(tmp_path, platform=XIAOHONGSHU):
    return ImportBatches(Database(tmp_path / "state/db.sqlite3"), tmp_path / "vault", platform)


def start(batches, text=ROW):
    batches.checklist.parent.mkdir(parents=True, exist_ok=True)
    batches.checklist.write_text(text)
    return batches.start_selected_batch().id


def commit(batches, batch, work=ID):
    return batches.commit_source(
        batch, work, "来源.md", f'---\nvideo_id: "{work}"\n---\n', attachments={"图.webp": b"x"}
    )


@pytest.mark.parametrize(
    "platform,reason",
    [
        (platform, reason)
        for platform, reasons in [
            (DOUYIN, "login captcha rate_limit"),
            (
                XIAOHONGSHU,
                "login captcha rate_limit account link_expired page_changed "
                "unavailable_streak busy browser unknown",
            ),
        ]
        for reason in reasons.split()
    ],
)
def test_pause(tmp_path, platform, reason):
    b = service(tmp_path, platform)
    batch = start(b, ROW.replace("^xhs", "^" + platform.marker))
    b._pause_batch(batch, reason)
    reopened = service(tmp_path, platform)
    saved = reopened.get_import_batch(batch)
    assert saved.pause_reason == reason
    assert saved.pause_message == (
        "处理已暂停，勾选都保留。请把这句话发给负责开发的 AI 排查。"
        if reason == "unknown"
        else platform.pause_messages[reason]
    )
    assert reopened.start_selected_batch() == saved
    reopened.resume_batch(batch)
    assert reopened.get_import_batch(batch).pause_reason is None
    reopened.record_failure(batch, ID, "失败")
    assert "[x]" in b.checklist.read_text() and "失败 1 次" in b.checklist.read_text()


def test_isolation_and_undo(tmp_path):
    dy, x = service(tmp_path, DOUYIN), service(tmp_path)
    a = start(dy, ROW.replace("^xhs", "^dy"))
    b = start(x)
    assert a != b and dy.start_selected_batch().id == a
    assert import_batch.batch_platform(x.db, b) == XIAOHONGSHU
    with pytest.raises(KeyError):
        import_batch.batch_platform(x.db, "missing")
    for call in [dy.get_import_batch, dy.resume_batch, lambda i: dy._pause_batch(i, "login")]:
        with pytest.raises(KeyError, match=b):
            call(b)
    previous = commit(dy, a)
    before = dy.checklist.read_bytes()
    assert "✅ 已入库 · 🎬 标题" in before.decode()
    file = commit(x, b)
    assert file.name == f"来源-{ID}.md"
    assert "🆕 🎬 ✅ 已入库 · 标题" in x.checklist.read_text()
    report = write_batch_report(x, b, datetime.now(), "1s")
    assert report.name == f"小红书批次报告 {b}.md"
    assert report.read_text().startswith("# 小红书批次报告") and "🎬" not in report.read_text()
    undo = ImportUndo(x)
    preview = undo.prepare_batch_undo(b)
    trash = undo.undo_batch(b, preview.confirmation)
    assert trash.name.startswith(f"撤销小红书批次 {b} ")
    assert all((trash / p.relative_to(x.vault)).exists() for p in preview.files)
    assert "已撤销" in report.read_text()
    assert x.checklist.read_text() == ROW
    assert commit(x, x.start_selected_batch().id) == file
    assert previous.exists() and dy.checklist.read_bytes() == before


def test_recover(tmp_path, monkeypatch):
    x = service(tmp_path)
    batch = start(x, ROW.replace(ID, OTHER))

    def stop(*args):
        raise InterruptedError

    monkeypatch.setattr(x, "_mark_imported", stop)
    with pytest.raises(InterruptedError):
        commit(x, batch, OTHER)
    assert service(tmp_path).get_import_batch(batch).pending == []
    assert "已入库" in x.checklist.read_text()


def test_pending_and_errors(tmp_path):
    x = service(tmp_path)
    assert x.pending_selection() == []
    batch = start(x)
    text = ROW.replace(ID, OTHER) + ROW.replace("[x]", "[ ]")
    x.checklist.write_text(text)
    assert x.pending_selection() == [OTHER, ID]
    assert x.checklist.read_text() == text
    x.record_prepare_error(
        batch, ID, VideoUnavailableError("隐藏", details={"user_reason": "失效"})
    )
    assert "失效" in write_batch_report(x, batch, datetime.now(), "1s").read_text()
    x.checklist.write_text(x.checklist.read_text().replace("[ ]", "[x]"))
    assert x.pending_selection() == [OTHER]
    for _ in range(2):
        batch = x.start_selected_batch().id
        exc = ExternalToolError("隐藏", details={"user_reason": "原因"})
        x.record_prepare_error(batch, OTHER, exc)
        assert "原因" in write_batch_report(x, batch, datetime.now(), "1s").read_text()
    assert "- [ ] 🆕 🎬 ❌ 失败 2 次" in x.checklist.read_text()
    assert x.pending_selection() == []


@pytest.mark.parametrize("icon", ["🎬", "🖼"])
def test_status_first(icon):
    original = ROW.replace("🎬", icon)
    text = original.replace(icon, "❌ 失败 1 次 · " + icon)
    updated = apply_import_status(text, ID, source="来源", platform=XIAOHONGSHU)
    assert updated == apply_import_status(original, ID, source="来源", platform=XIAOHONGSHU)
    assert restore_imported_rows(updated, {ID: "来源"}, platform=XIAOHONGSHU) == original


def test_lock(tmp_path):
    x = service(tmp_path)
    folder = x.db.path.parent / "xiaohongshu"
    assert x.checklist_lock == folder / "inbox.lock"
    assert folder.stat().st_mode & 0o777 == 0o700
    folder.rmdir()
    folder.symlink_to(tmp_path)
    with pytest.raises(ImportConflict):
        service(tmp_path)


def test_unfinished_undo_is_local(tmp_path):
    x, dy = service(tmp_path), service(tmp_path, DOUYIN)
    batch = start(x)
    commit(x, batch)
    with x.db.connect() as conn:
        conn.execute("INSERT INTO import_undo_runs VALUES (?, '确认', '回收', 0)", (batch,))
    with pytest.raises(ImportConflict, match="未完成"):
        x.start_selected_batch()
    assert start(dy, ROW.replace("^xhs", "^dy")) != batch


def test_read_only_and_title(tmp_path):
    x = service(tmp_path)
    x.checklist.parent.mkdir(parents=True)
    x.checklist.write_text(ROW + ROW.replace(ID, OTHER).replace("🎬", "⚠️ 不可用 · 🎬"))
    before = x.checklist.read_bytes()
    assert x.pending_selection() == [ID]
    assert x.checklist.read_bytes() == before
    with x.db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM import_batches").fetchone()
    batch = x.start_selected_batch()
    assert x.pending_selection() == [ID]
    x.record_failure(batch.id, ID, "原因")
    report = write_batch_report(x, batch.id, datetime.now(), "1s").read_text()
    assert "标题：失败" in report and "🎬" not in report


def test_missing_database(tmp_path):
    with pytest.raises(KeyError):
        import_batch.batch_platform(Database(tmp_path / "fresh.sqlite3"), "missing")


@pytest.mark.parametrize("platform,mark", [(DOUYIN, "dy"), (XIAOHONGSHU, "xhs")])
def test_title_that_looks_like_failure_is_kept(platform, mark):
    work = "7" * 19 if mark == "dy" else ID
    row = f"- [x] 🆕 ❌ 误区 · @作者 · [▶](<https://example.invalid/>) ^{mark}{work}\n"
    text = apply_import_status(row, work, failures=1, platform=platform)
    text = apply_import_status(text, work, source="来源", platform=platform)
    assert "❌ 误区 · @作者" in text and "失败" not in text


def test_name_reserved_by_unfinished_write_of_other_platform(tmp_path, monkeypatch):
    x, dy = service(tmp_path), service(tmp_path, DOUYIN)
    batch = start(x)
    with monkeypatch.context() as patch:
        patch.setattr(import_batch, "_publish_file", lambda *args: (_ for _ in ()).throw(OSError()))
        with pytest.raises(OSError):
            commit(x, batch)
    other = "7" * 19
    dy_batch = start(dy, ROW.replace(f"^xhs{ID}", f"^dy{other}"))
    dy_path = commit(dy, dy_batch, other)
    assert dy_path.name == f"来源-{other}.md"
    assert commit(x, batch).name == "来源.md"


def test_long_name_with_id_fits_file_system(tmp_path):
    x = service(tmp_path)
    name = "作" * 40 + "-" + "题" * 40 + ".md"
    for platform in (DOUYIN, XIAOHONGSHU):
        folder = tmp_path / "vault" / platform.sources
        folder.mkdir(parents=True, exist_ok=True)
    (tmp_path / "vault" / DOUYIN.sources / name).write_text("已有")
    batch = start(x)
    path = x.commit_source(batch, ID, name, f'---\nvideo_id: "{ID}"\n---\n')
    assert path.name.endswith(f"题-{ID}.md") and len(path.name.encode()) <= 255
