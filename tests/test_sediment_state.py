import hashlib
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from douyin_wiki import sediment_auth, sediment_mcp, sediment_state
from douyin_wiki.database import Database
from douyin_wiki.import_batch import ImportBatches
from douyin_wiki.import_undo import ImportUndo
from tests.test_import_batch import IDS, note

OLD = Path(__file__).parent / "fixtures/v0_3/import_schema.sql"
KEYED = (
    "import_items", "import_source_feedback", "import_source_removed",
    "import_attachments", "import_failures",
)
TABLES = (*KEYED, "import_batches", "import_pauses", "import_undo_runs")
RESTORED = "升级失败，已恢复到升级前的数据，Vault 没有改动。原因："
SUCCESS = "已把旧数据升级到 v0.4。升级前的备份在："


def snapshot(db):
    with db.connect() as conn:
        return {
            table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in TABLES
        }


def files(vault):
    return {p: p.read_bytes() if p.is_file() else None for p in vault.rglob("*")}


def schema(db):
    with db.connect() as conn:
        return dict(conn.execute("SELECT name,sql FROM sqlite_master ORDER BY name"))


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    ledger = sediment_auth.egress.HostLedger()
    monkeypatch.setattr(sediment_auth.egress, "ledger", ledger)
    monkeypatch.setattr(sediment_mcp, "egress_ledger", ledger)
    db = Database(tmp_path / "state/state.sqlite3")
    db.initialize()
    vault = tmp_path / "vault"
    checklist = vault / "00 收件箱/抖音待选清单.md"
    checklist.parent.mkdir(parents=True)
    lines = [
        f"- [x] 作品 {i} · [▶](<https://example.invalid/{i}>) // 备注 ^dy{i}"
        for i in IDS[:4]
    ]
    checklist.write_text("\n".join(lines) + "\n")
    first, second = [f"B-{datetime.now():%Y%m%d}-{n}" for n in range(2)]
    with db.connect() as conn:
        conn.executescript(OLD.read_text())
        conn.executemany("INSERT INTO import_batches VALUES (?,0)", [(first,), (second,)])
        conn.executemany(
            "INSERT INTO import_items(batch_id,work_id,position,original_row,state,synced) "
            "VALUES (?,?,?,?,?,?)",
            [(first, IDS[i], i, lines[i], state, 1)
             for i, state in enumerate(("failed", "undone", "unavailable", "imported"))]
            + [(second, IDS[i], i, lines[i], "pending", 0) for i in range(2)],
        )
        conn.execute("UPDATE import_items SET failure_no=2,failure_reason='失败' "
                     "WHERE state='failed'")
        conn.execute("UPDATE import_items SET source_name=?,digest=? WHERE state='imported'",
                     ("测试.md", hashlib.sha256(note(IDS[3]).encode()).hexdigest()))
        conn.execute("INSERT INTO import_source_feedback VALUES (?,?,0,'核对','主题','候选')",
                     (first, IDS[3]))
        conn.execute("INSERT INTO import_source_removed VALUES (?,?,1,'文本')", (first, IDS[3]))
        conn.execute("INSERT INTO import_attachments VALUES (?,?,'a.png','digest')",
                     (first, IDS[3]))
        conn.execute("INSERT INTO import_failures VALUES (?,2)", (IDS[0],))
        conn.execute("INSERT INTO import_undo_runs VALUES (?,'确认','撤销',1)", (first,))
        conn.execute("INSERT INTO import_pauses VALUES (?,'login')", (second,))
    return db, vault, second


def test_upstream_only(tmp_path):
    db = Database(tmp_path / "state.sqlite3")
    db.initialize()
    assert not any(name.startswith("import_") for name in schema(db))
    assert "sediment_meta" not in schema(db)


@pytest.mark.parametrize("initial", ["missing", "empty", "upstream"])
def test_initialize_and_reopen(tmp_path, initial):
    db = Database(tmp_path / "state.sqlite3")
    if initial == "upstream":
        db.initialize()
    if initial == "empty":
        db.path.touch()
    for _ in range(2):
        ImportBatches(db, tmp_path / "vault")
        assert set(TABLES) <= schema(db).keys()
        with db.connect() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
            assert dict(conn.execute("SELECT * FROM sediment_meta")) == {"schema": "2"}
            for table in KEYED:
                info = {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}
                assert tuple(info["platform"][2:5]) == ("TEXT", 1, None)
    assert not list(tmp_path.glob("backup-*"))


@pytest.mark.parametrize("sql", [
    "ALTER TABLE import_failures ADD COLUMN platform TEXT",
    "DROP TABLE import_attachments",
    "PRAGMA user_version=17",
    "CREATE TABLE sediment_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);"
    "INSERT INTO sediment_meta VALUES ('schema','unknown')",
])
def test_refuse(legacy, monkeypatch, sql):
    db, vault, _ = legacy
    with db.connect() as conn:
        conn.executescript(sql)
    before = schema(db), files(vault)
    app = sediment_mcp.Runtime(vault, db.path.parent)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: app)
    assert sediment_mcp.start_selected_batch()["status"] == "upgrade_failed"
    assert before == (schema(db), files(vault))
    assert not list(db.path.parent.glob("backup-*"))


def check_upgrade(db, before):
    expected = {t: [dict(r, platform="douyin") for r in rows] if t in KEYED else rows
                for t, rows in before.items()}
    assert snapshot(db) == expected
    with db.connect() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert dict(conn.execute("SELECT * FROM sediment_meta")) == {"schema": "2"}
    assert "one_active_import_per_work" not in schema(db)
    assert "WHERE state IN ('pending', 'writing', 'imported')" in schema(db)[
        "one_active_import_per_item"
    ]
    backup, = db.path.parent.glob("backup-v0.3-*.sqlite3")
    assert backup.stat().st_mode & 0o777 == 0o600
    assert snapshot(Database(backup)) == before
    return backup


def test_upgrade_resume_undo(legacy):
    db, vault, batch = legacy
    before = snapshot(db)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: ImportBatches(db, vault), range(2)))
    batches = ImportBatches(db, vault)
    check_upgrade(db, before)
    batches.resume_batch(batch)
    for i in IDS[:2]:
        batches.commit_source(batch, i, f"{i}.md", note(i))
    undo = ImportUndo(batches)
    trash = undo.undo_batch(batch, undo.prepare_batch_undo(batch).confirmation)
    assert len(list(trash.rglob("*.md"))) == 2


def test_active_index(legacy):
    db, vault, batch = legacy
    ImportBatches(db, vault)
    with db.connect() as conn:
        sql = ("INSERT INTO import_items(batch_id,platform,work_id,position,original_row) "
               "VALUES (?,'douyin',?,0,'')")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            conn.execute(sql, (batch, IDS[3]))
        conn.execute("DELETE FROM import_items WHERE batch_id=?", (batch,))
        for i in IDS[:2]:
            conn.execute(sql, (batch, i))


def test_wal(legacy):
    db, vault, _ = legacy
    with db.connect() as other:
        other.execute("PRAGMA wal_autocheckpoint=0")
        other.execute("INSERT INTO import_failures VALUES (?,3)", (IDS[4],))
        other.commit()
        assert db.path.with_suffix(".sqlite3-wal").stat().st_size
        before = snapshot(db)
        ImportBatches(db, vault)
        check_upgrade(db, before)


@pytest.mark.parametrize("fault", [
    "backup", "bad_backup", "copy", "mismatch", "commit", "interrupt", "post", "restore",
])
def test_failure(legacy, monkeypatch, fault):
    db, vault, batch = legacy
    before = snapshot(db), schema(db), files(vault)
    connect = sqlite3.connect
    events = []

    class Fault(sqlite3.Connection):
        def execute(self, sql, *args):
            statement = " ".join(sql.lower().split())
            if statement.startswith("insert into new_import_source_feedback"):
                events.append("copy")
                if fault == "copy":
                    raise sqlite3.OperationalError("SYNTHETIC")
                if fault == "interrupt":
                    raise KeyboardInterrupt
                if fault == "mismatch":
                    super().execute("UPDATE new_import_items SET position=99")
            if statement == "commit" and fault == "commit":
                events.append("commit")
                raise sqlite3.OperationalError("SYNTHETIC")
            if statement == "pragma integrity_check":
                events.append("check")
                if events.count("check") == 2 and fault in ("post", "restore"):
                    raise sqlite3.OperationalError("SYNTHETIC")
                if events.count("check") == 3 and fault == "restore":
                    raise sqlite3.OperationalError("SYNTHETIC")
            return super().execute(sql, *args)

        def backup(self, *args, **kwargs):
            events.append("backup")
            if fault == "backup":
                raise OSError("SYNTHETIC")
            super().backup(*args, **kwargs)
            if fault == "bad_backup":
                args[0].execute("DELETE FROM import_pauses")
                args[0].commit()

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Fault, **kw))
        app = sediment_mcp.Runtime(vault, db.path.parent)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: app)
    result = sediment_mcp.get_import_batch(batch)
    assert result["status"] == "upgrade_failed"
    assert sediment_mcp.start_selected_batch() == result
    assert "SYNTHETIC" not in result["message"]
    assert before == (snapshot(db), schema(db), files(vault))
    assert "backup" in events
    if fault in ("backup", "bad_backup"):
        assert "copy" not in events
        assert {p.name for p in db.path.parent.iterdir()} == {"state.sqlite3", "state.import.lock"}
    if fault in ("copy", "interrupt", "mismatch"):
        assert "copy" in events
    if fault == "commit":
        assert "commit" in events
    if fault in ("post", "restore"):
        assert events.count("backup") == 2
    if fault == "restore":
        backup, = db.path.parent.glob("backup-*.sqlite3")
        assert result["message"] == (
            "升级失败，自动恢复没有成功，Vault 没有改动。请不要继续使用，升级前的备份在："
            f"{backup}"
        )
        assert "已恢复" not in result["message"]
    else:
        assert result["message"].startswith(RESTORED)


async def test_mcp(legacy, monkeypatch, capsys):
    db, vault, batch = legacy
    before = snapshot(db)
    sediment_mcp.Runtime(vault, db.path.parent)
    notice, = db.path.parent.glob("upgrade-notice.*")
    assert notice.stat().st_mode & 0o777 == 0o600
    app = sediment_mcp.Runtime(vault, db.path.parent)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: app)
    backup = check_upgrade(db, before)
    first = await sediment_mcp.get_import_context(batch)
    assert first["upgrade_notice"] == SUCCESS + str(backup)
    assert first["upgrade_next_step"] == "先把 upgrade_notice 原样转告用户，再转告其他内容。"
    later = sediment_mcp.get_import_batch(batch)
    assert "upgrade_notice" not in later and "upgrade_next_step" not in later
    assert not notice.exists()
    assert not capsys.readouterr().out


@pytest.mark.parametrize("invalid", [True, False, "symlink"])
def test_auth(legacy, monkeypatch, capsys, invalid):
    db, vault, _ = legacy
    protected = vault.parent / "protected"
    protected.mkdir()
    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", str(protected))
    monkeypatch.delenv("DOUYIN_SEDIMENT_ALLOWED_TARGET", raising=False)
    monkeypatch.setenv("DOUYIN_SEDIMENT_STATE", str(db.path.parent))
    monkeypatch.setenv("DOUYIN_WIKI_CONFIG", str(vault.parent / "config"))
    config = SimpleNamespace(vault_path=vault, browser_profile_dir=None, media=None)
    monkeypatch.setattr(sediment_auth, "load_config", lambda: config)
    calls = []

    class Browser:
        def __init__(self, *args):
            calls.append(True)

        async def logout(self):
            pass

    monkeypatch.setattr(sediment_auth, "PlaywrightImageNoteDownloader", Browser)
    before = files(vault)
    if invalid == "symlink":
        target = protected / db.path.name
        db.path.rename(target)
        target.chmod(0o644)
        db.path.symlink_to(target)
        original = files(protected), target.stat().st_mode
        assert sediment_auth.main(["logout"]) != 0
        assert not calls
        assert RESTORED in capsys.readouterr().out
        assert original == (files(protected), target.stat().st_mode)
    elif invalid:
        with db.connect() as conn:
            conn.execute("PRAGMA user_version=17")
        assert sediment_auth.main(["logout"]) != 0
        assert not calls
        assert RESTORED in capsys.readouterr().out
    else:
        assert sediment_auth.main(["logout"]) == 0
        backup, = db.path.parent.glob("backup-*.sqlite3")
        assert SUCCESS + str(backup) in capsys.readouterr().out
    assert files(vault) == before


async def test_each_tool_reports_failure(legacy, monkeypatch, capsys):
    db, vault, batch = legacy
    with db.connect() as conn:
        conn.execute("DROP INDEX one_active_import_per_work")
    before = files(vault)
    app = sediment_mcp.Runtime(vault, db.path.parent)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: app)
    monkeypatch.setattr(app, "inventory", lambda: pytest.fail("禁止联网"))
    expected = {"status": "upgrade_failed", "message": RESTORED + "状态库版本或表结构不受支持。"}
    assert await sediment_mcp.refresh_favorites() == expected
    assert sediment_mcp.start_selected_batch() == expected
    assert sediment_mcp.get_import_batch(batch) == expected
    assert await sediment_mcp.get_import_context(batch) == expected
    assert await sediment_mcp.resume_import_batch(batch) == expected
    assert sediment_mcp.submit_import_source(batch, IDS[0], "文本") == expected
    assert sediment_mcp.prepare_batch_undo(batch) == expected
    assert sediment_mcp.undo_batch(batch, "") == expected
    assert not capsys.readouterr().out
    assert files(vault) == before


def test_existing_backup_is_never_replaced(legacy, monkeypatch):
    from douyin_wiki import sediment_state

    db, vault, _ = legacy
    now = datetime.now()
    monkeypatch.setattr(sediment_state, "datetime", SimpleNamespace(now=lambda: now))
    backup = db.path.with_name(f"backup-v0.3-{now:%Y%m%d-%H%M%S}.sqlite3")
    backup.write_bytes(b"synthetic")
    before = snapshot(db), schema(db), files(vault)
    with pytest.raises(sediment_state.UpgradeError, match=RESTORED):
        ImportBatches(db, vault)
    assert backup.read_bytes() == b"synthetic"
    assert before == (snapshot(db), schema(db), files(vault))


@pytest.mark.parametrize("error", [sqlite3.OperationalError, KeyboardInterrupt])
def test_commit_applied_before_exception(legacy, monkeypatch, error):
    db, vault, batch = legacy
    before = snapshot(db)
    connect = sqlite3.connect
    committed = []

    class Fault(sqlite3.Connection):
        def execute(self, sql, *args):
            cursor = super().execute(sql, *args)
            if sql.strip().upper() == "COMMIT" and not committed:
                committed.append(True)
                raise error
            return cursor

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Fault, **kw))
        app = sediment_mcp.Runtime(vault, db.path.parent)
    assert committed
    backup = check_upgrade(db, before)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: app)
    assert sediment_mcp.get_import_batch(batch)["upgrade_notice"] == SUCCESS + str(backup)


@pytest.mark.parametrize("partial", [False, True])
def test_reject_unrelated_or_incomplete_upstream(tmp_path, partial):
    from douyin_wiki.sediment_state import UpgradeError

    db = Database(tmp_path / "state.sqlite3")
    if partial:
        db.initialize()
    with db.connect() as conn:
        if partial:
            conn.execute("DROP TABLE job_events")
        conn.executescript("PRAGMA user_version=16; CREATE TABLE unrelated(x);"
                           "INSERT INTO unrelated VALUES (123);")
        before = list(conn.iterdump())
    with pytest.raises(UpgradeError, match=RESTORED):
        ImportBatches(db, tmp_path / "vault")
    with db.connect() as conn:
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("sql", [
    "CREATE INDEX extra ON import_items(position)",
    "CREATE TRIGGER extra AFTER DELETE ON import_items BEGIN SELECT 1; END",
    "CREATE VIEW extra AS SELECT * FROM import_items",
])
def test_reject_unexpected_objects(legacy, sql):
    from douyin_wiki.sediment_state import UpgradeError

    db, vault, _ = legacy
    with db.connect() as conn:
        conn.execute(sql)
    before = schema(db), snapshot(db), files(vault)
    with pytest.raises(UpgradeError, match=RESTORED):
        ImportBatches(db, vault)
    assert before == (schema(db), snapshot(db), files(vault))
    assert not list(db.path.parent.glob("backup-*"))


@pytest.mark.parametrize("name", [
    "state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm", "state.import.lock",
])
def test_reject_link_before_touching_target(legacy, name):
    db, vault, _ = legacy
    link = db.path.with_name(name)
    target = vault.parent / name
    if link == db.path:
        link.rename(target)
    else:
        target.touch()
    target.chmod(0o644)
    link.symlink_to(target)
    before = target.read_bytes(), target.stat().st_mode, files(vault)
    app = sediment_mcp.Runtime(vault, db.path.parent)
    assert before == (target.read_bytes(), target.stat().st_mode, files(vault))
    assert app.upgrade_error.startswith(RESTORED)
    assert not list(target.parent.glob("backup-*"))


@pytest.mark.parametrize("damage", ["value", "foreign_key"])
def test_restore_changed_value(legacy, monkeypatch, damage):
    db, vault, _ = legacy
    connect = sqlite3.connect
    checks = []
    injected = []
    violations = []

    class Fault(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.lower() == "pragma integrity_check":
                checks.append(True)
                if len(checks) == 2:
                    raise sqlite3.OperationalError
                if len(checks) == 3:
                    if damage == "value":
                        super().execute("UPDATE import_failures SET count=count+1")
                    else:
                        super().execute("PRAGMA foreign_keys=OFF")
                        super().execute(
                            "INSERT INTO job_events(job_id,status,created_at) "
                            "VALUES ('missing','pending','synthetic')"
                        )
                    self.commit()
                    if damage == "foreign_key":
                        injected.append(True)
                        violations.extend(super().execute("PRAGMA foreign_key_check"))
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Fault, **kw))
    app = sediment_mcp.Runtime(vault, db.path.parent)
    assert len(checks) == 3
    if damage == "foreign_key":
        assert injected == [True]
        assert violations and violations[0][0] == "job_events"
    assert "自动恢复没有成功" in app.upgrade_error
    assert "已恢复" not in app.upgrade_error


@pytest.mark.parametrize("fault", ["read_text", "unlink", "decode", "lock"])
def test_notice_failure_preserves_tool_result(legacy, monkeypatch, caplog, fault):
    db, vault, batch = legacy
    app = sediment_mcp.Runtime(vault, db.path.parent)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: app)
    notice, = db.path.parent.glob("upgrade-notice.*")
    original = notice.read_bytes()
    with monkeypatch.context() as patch:
        if fault == "decode":
            notice.write_bytes(b"\xff")
        elif fault == "lock":
            def reject_lock(*args):
                raise sediment_state.UpgradeError("SYNTHETIC")

            patch.setattr(sediment_state, "import_lock", reject_lock)
        else:
            def fail(*args, **kwargs):
                raise PermissionError("SYNTHETIC")

            patch.setattr(Path, fault, fail)
            if fault == "read_text":
                original_open = os.open

                def fail_notice(path, *args, **kwargs):
                    if Path(path) == notice:
                        fail()
                    return original_open(path, *args, **kwargs)

                patch.setattr(os, "open", fail_notice)
        result = sediment_mcp.get_import_batch(batch)
        assert result["id"] == batch and "upgrade_notice" not in result
        assert notice.exists()
        expected = {"decode": "UnicodeDecodeError", "lock": "UpgradeError"}
        assert expected.get(fault, "PermissionError") in caplog.text
        assert "SYNTHETIC" not in caplog.text
    notice.write_bytes(original)
    assert sediment_mcp.get_import_batch(batch)["upgrade_notice"] == original.decode()


def test_commit_interrupted_with_changed_data_restores_backup(legacy, monkeypatch):
    db, vault, _ = legacy
    before = snapshot(db), schema(db), files(vault)
    connect = sqlite3.connect
    backups = []
    interrupted = []

    class Fault(sqlite3.Connection):
        def execute(self, sql, *args):
            result = super().execute(sql, *args)
            if sql.upper() == "COMMIT" and not interrupted:
                interrupted.append(True)
                super().execute("UPDATE import_failures SET count=count+1")
                self.commit()
                raise KeyboardInterrupt
            return result

        def backup(self, *args, **kwargs):
            backups.append(True)
            super().backup(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Fault, **kw))
        app = sediment_mcp.Runtime(vault, db.path.parent)
    assert len(backups) == 2
    assert app.upgrade_error.startswith(RESTORED)
    assert before == (snapshot(db), schema(db), files(vault))


@pytest.mark.parametrize("fault", ["reopen", "interrupt", "check_error"])
def test_uncertain_commit_never_restores(legacy, monkeypatch, fault):
    db, vault, _ = legacy
    before = snapshot(db), schema(db), files(vault)
    connect = sqlite3.connect
    attempted = []
    failed_check = []
    restores = []

    class Fault(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.upper() == "COMMIT":
                attempted.append(True)
                if fault != "reopen":
                    super().execute(sql, *args)
                raise sqlite3.OperationalError
            if attempted and sql.lower() == "pragma integrity_check":
                failed_check.append(True)
                if fault == "interrupt":
                    raise KeyboardInterrupt
                raise sqlite3.OperationalError
            return super().execute(sql, *args)

    def open_db(*args, **kwargs):
        if attempted and fault == "reopen":
            failed_check.append(True)
            raise sqlite3.OperationalError
        return connect(*args, factory=Fault, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", open_db)
        patch.setattr(sediment_state, "_restore", lambda *args: restores.append(args))
        app = sediment_mcp.Runtime(vault, db.path.parent)
    assert attempted and failed_check
    assert not restores
    backup, = db.path.parent.glob("backup-*.sqlite3")
    assert app.upgrade_error == (
        "升级失败，自动恢复没有成功，Vault 没有改动。请不要继续使用，升级前的备份在："
        f"{backup}"
    )
    assert "已恢复" not in app.upgrade_error
    assert files(vault) == before[2]
    if fault == "reopen":
        assert (snapshot(db), schema(db)) == before[:2]
    else:
        check_upgrade(db, before[0])


@pytest.mark.parametrize("name", ["state.inbox.lock", "upgrade-notice.txt"])
def test_mcp_never_follows_link(legacy, monkeypatch, caplog, name):
    db, vault, batch = legacy
    link = db.path.with_name(name)
    target = vault / "private.txt"
    target.write_text("SYNTHETIC_SECRET")
    target.chmod(0o644)
    before = files(vault), target.stat().st_mode
    if name == "upgrade-notice.txt":
        app = sediment_mcp.Runtime(vault, db.path.parent)
        link.unlink()
        link.symlink_to(target)
    else:
        link.symlink_to(target)
        app = sediment_mcp.Runtime(vault, db.path.parent)
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: app)
    result = sediment_mcp.get_import_batch(batch)
    assert before == (files(vault), target.stat().st_mode)
    assert "SYNTHETIC_SECRET" not in str(result) + caplog.text
    assert link.is_symlink()
    if name == "upgrade-notice.txt":
        assert result["id"] == batch and "upgrade_notice" not in result
        assert "OSError" in caplog.text
    else:
        assert result["status"] == "upgrade_failed"
