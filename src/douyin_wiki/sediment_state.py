"""Start the sediment state database under the same lock as imports and undo."""

import fcntl
import logging
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import datetime
from enum import Enum, auto
from itertools import zip_longest
from pathlib import Path

from .database import STATE_SCHEMA_VERSION, Database

_CHILDREN = ("import_source_feedback", "import_source_removed", "import_attachments")
_REBUILD = ("import_items", *_CHILDREN, "import_failures")
_TABLES = (*_REBUILD, "import_batches", "import_pauses", "import_undo_runs")
_INDEX = "one_active_import_per_item"
_OLD_INDEX = "one_active_import_per_work"
_NOTICE = "upgrade-notice.txt"
_RESTORED = "升级失败，已恢复到升级前的数据，Vault 没有改动。原因："


class State(Enum):
    EMPTY = auto()
    UPSTREAM = auto()
    LEGACY = auto()
    CURRENT = auto()
    UNKNOWN = auto()


class UpgradeError(Exception):
    """Only fixed messages and the backup path may reach the user."""


class _Mismatch(Exception):
    """A completed check found a discrepancy."""


class _PostCheckError(Exception):
    """Leave the migration connection before restoring the backup."""


def _state_files(path: Path) -> tuple[Path, ...]:
    return path, Path(f"{path}-wal"), Path(f"{path}-shm")


def _reject_links(path: Path) -> None:
    if any(p.is_symlink() for p in (*_state_files(path), path.with_suffix(".import.lock"))):
        raise UpgradeError(_RESTORED + "无法打开或初始化状态库。")


@contextmanager
def import_lock(path: Path):
    _reject_links(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.with_suffix(".import.lock")
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
    with os.fdopen(os.open(lock, flags, 0o600), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _reject_links(path)
        os.fchmod(handle.fileno(), 0o600)
        yield


def _definitions() -> dict[str, str]:
    from .import_batch import IMPORT_SCHEMA

    definitions = {}
    for sql in IMPORT_SCHEMA.split(";"):
        if sql.strip():
            sql = sql.strip().replace("IF NOT EXISTS ", "")
            name = _INDEX if sql.startswith("CREATE UNIQUE INDEX ") else sql.split()[2]
            definitions[name] = sql
    return definitions


def _normalize(sql: str) -> str:
    # SQLite quotes the renamed tables in sqlite_schema.
    return "".join(sql.replace('"', "").split())


def _legacy_definition(table: str, sql: str) -> str:
    if table == "import_failures":
        return "CREATE TABLE import_failures(work_id TEXT PRIMARY KEY,count INTEGER NOT NULL)"
    return "\n".join(
        line.replace("platform, ", "").replace(_INDEX, _OLD_INDEX)
        for line in sql.splitlines() if not line.strip().startswith("platform TEXT ")
    )


def _detect(conn: sqlite3.Connection) -> State:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    objects = {}
    table_names = set()
    for kind, name, table, sql in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema"):
        if kind == "view":
            return State.UNKNOWN
        if kind == "table":
            table_names.add(name)
        if table in _TABLES and kind in ("trigger", "index"):
            if kind == "trigger":
                return State.UNKNOWN
            if sql is None and name == f"sqlite_autoindex_{table}_1":
                continue
            if table != "import_items" or name not in (_INDEX, _OLD_INDEX):
                return State.UNKNOWN
        if kind != "trigger":
            objects[name] = sql
    if version == 0 and not objects:
        return State.EMPTY
    if version != STATE_SCHEMA_VERSION:
        return State.UNKNOWN
    tables = {name for name in objects if name.lower().startswith("import_")}
    if any(name.lower() == "sediment_meta" and name != "sediment_meta" for name in objects):
        return State.UNKNOWN
    meta = "sediment_meta" in objects
    if not tables and not meta and not {_INDEX, _OLD_INDEX}.intersection(objects):
        if {"jobs", "job_events", "entries", "chunks"} <= table_names:
            return State.UPSTREAM
        return State.UNKNOWN
    if tables != set(_TABLES):
        return State.UNKNOWN
    definitions = _definitions()
    if not meta:
        if _INDEX in objects:
            return State.UNKNOWN
        for name in (*_TABLES, _INDEX):
            actual = objects.get(_OLD_INDEX if name == _INDEX else name, "")
            if _normalize(actual) != _normalize(_legacy_definition(name, definitions[name])):
                return State.UNKNOWN
        return State.LEGACY
    if _OLD_INDEX in objects or any(
        _normalize(objects.get(name, "")) != _normalize(sql)
        for name, sql in definitions.items()
    ):
        return State.UNKNOWN
    row = conn.execute("SELECT value FROM sediment_meta WHERE key='schema'").fetchone()
    return State.CURRENT if row and row[0] == "2" else State.UNKNOWN


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in _TABLES}


def _integrity(conn: sqlite3.Connection) -> None:
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise _Mismatch


def _foreign_keys(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise _Mismatch


def _backup(conn: sqlite3.Connection, backup: Database) -> dict[str, int]:
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise sqlite3.OperationalError
    counts = _counts(conn)
    with tempfile.NamedTemporaryFile(dir=backup.path.parent) as staged:
        with Database(Path(staged.name)).connect() as target:
            conn.backup(target)
            _integrity(target)
            if _counts(target) != counts:
                raise sqlite3.DatabaseError
        os.link(staged.name, backup.path)
    return counts


def _columns(conn: sqlite3.Connection, table: str) -> str:
    return ",".join(row[1] for row in conn.execute(f"PRAGMA table_info({table})"))


def _rebuild(conn: sqlite3.Connection) -> None:
    from .import_batch import PLATFORM

    definitions = _definitions()
    for name in _REBUILD:
        conn.execute(definitions[name].replace(name, f"new_{name}", 1))
    for name in _REBUILD:
        columns = _columns(conn, name)
        conn.execute(
            f"INSERT INTO new_{name} (platform,{columns}) "
            f"SELECT ?,{columns} FROM {name} ORDER BY rowid", (PLATFORM,)
        )
    for name in (*_CHILDREN, "import_items", "import_failures"):
        conn.execute(f"DROP TABLE {name}")
    for name in _REBUILD:
        conn.execute(f"ALTER TABLE new_{name} RENAME TO {name}")
    conn.execute(definitions[_INDEX])
    conn.execute(definitions["sediment_meta"])
    conn.execute("INSERT INTO sediment_meta VALUES ('schema','2')")


def _verify(
    conn: sqlite3.Connection, backup: Database, counts: dict[str, int], state: State
) -> None:
    from .import_batch import PLATFORM

    _foreign_keys(conn)
    if _counts(conn) != counts or _detect(conn) != state:
        raise _Mismatch
    with backup.connect() as old:
        for name in _TABLES:
            columns = _columns(old, name)
            before = old.execute(f"SELECT * FROM {name} ORDER BY rowid")
            extra = ",platform" if state == State.CURRENT and name in _REBUILD else ""
            after = conn.execute(f"SELECT {columns}{extra} FROM {name} ORDER BY rowid")
            for original, migrated in zip_longest(before, after):
                if original is None or migrated is None:
                    raise _Mismatch
                expected = tuple(original) + ((PLATFORM,) if extra else ())
                if expected != tuple(migrated):
                    raise _Mismatch


def _restore(db: Database, backup: Database, counts: dict[str, int]) -> None:
    # All startup connections have closed. Require exclusive access for the write-back.
    with backup.connect() as source, db.connect() as target:
        target.execute("PRAGMA locking_mode=EXCLUSIVE")
        target.execute("BEGIN EXCLUSIVE")
        target.execute("COMMIT")
        source.backup(target)
    with db.connect() as conn:
        _integrity(conn)
        _verify(conn, backup, counts, State.LEGACY)


def _commit_state(db: Database, backup: Database, counts: dict[str, int]) -> State:
    # Reopening must never create a missing database.
    uri = db.path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn:
        state = _detect(conn)
        if state not in (State.CURRENT, State.LEGACY):
            return State.UNKNOWN
        try:
            _integrity(conn)
            _verify(conn, backup, counts, state)
        except _Mismatch as exc:
            if state == State.CURRENT:
                raise _PostCheckError from exc
            return State.UNKNOWN
        return state


def _migrate(db: Database) -> str:
    filename = f"backup-v0.3-{datetime.now():%Y%m%d-%H%M%S}.sqlite3"
    backup = Database(db.path.parent.absolute() / filename)
    success = f"已把旧数据升级到 v0.4。升级前的备份在：{backup.path}"
    unconfirmed = (
        "升级失败，自动恢复没有成功，Vault 没有改动。请不要继续使用，"
        f"升级前的备份在：{backup.path}"
    )
    reason = "无法创建或验证升级前的备份。"
    commit_started = False
    try:
        with db.connect() as conn:
            counts = _backup(conn, backup)
            reason = "无法迁移导入记录。"
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            _rebuild(conn)
            reason = "升级前后的导入记录或表结构不一致。"
            _verify(conn, backup, counts, State.CURRENT)
            reason = "无法提交升级。"
            commit_started = True
            conn.execute("COMMIT")
            try:
                conn.execute("PRAGMA foreign_keys=ON")
                _integrity(conn)
                _foreign_keys(conn)
            except (Exception, KeyboardInterrupt) as exc:
                raise _PostCheckError from exc
        return success
    except _PostCheckError:
        reason = "升级后的完整性检查未通过。"
    except (Exception, KeyboardInterrupt) as exc:
        if not commit_started:
            raise UpgradeError(_RESTORED + reason) from exc
        try:
            state = _commit_state(db, backup, counts)
        except _PostCheckError:
            reason = "升级后的完整性检查未通过。"
        except (Exception, KeyboardInterrupt) as check_error:
            raise UpgradeError(unconfirmed) from check_error
        else:
            if state == State.CURRENT:
                return success
            if state == State.LEGACY:
                raise UpgradeError(_RESTORED + reason) from None
            raise UpgradeError(unconfirmed) from None

    try:
        _restore(db, backup, counts)
    except (Exception, KeyboardInterrupt) as exc:
        raise UpgradeError(unconfirmed) from exc
    raise UpgradeError(_RESTORED + reason)


def take_notice(path: Path) -> str | None:
    notice = path.with_name(_NOTICE)
    try:
        if not notice.exists() and not notice.is_symlink():
            return None
        with import_lock(path):
            fd = os.open(notice, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, encoding="utf-8") as handle:
                message = handle.read()
            notice.unlink()
            return message
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, UpgradeError) as exc:
        logging.getLogger(__name__).warning("%s", type(exc).__name__)
        return None


def initialize_state(db: Database, *, terminal: bool = False) -> str | None:
    from .import_batch import IMPORT_SCHEMA

    try:
        with import_lock(db.path):
            if not db.path.exists():
                db.path.touch(mode=0o600, exist_ok=False)
            for path in _state_files(db.path):
                if path.exists():
                    path.chmod(0o600)
            with db.connect() as conn:
                state = _detect(conn)
            if state == State.UNKNOWN:
                raise UpgradeError(_RESTORED + "状态库版本或表结构不受支持。")
            if state == State.LEGACY:
                message = _migrate(db)
                if terminal:
                    return message
                # If only the notice file fails, the committed upgrade still succeeded.
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w", dir=db.path.parent, delete=False
                    ) as handle:
                        handle.write(message)
                    Path(handle.name).replace(db.path.with_name(_NOTICE))
                except OSError:
                    return message
                return None
            db.initialize()
            with db.connect() as conn:
                conn.executescript("BEGIN IMMEDIATE;\n" + IMPORT_SCHEMA)
                if state != State.CURRENT:
                    conn.execute("INSERT INTO sediment_meta VALUES ('schema','2')")
            return None
    except UpgradeError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise UpgradeError(_RESTORED + "无法打开或初始化状态库。") from exc
