"""Read and refresh the Obsidian checklist without regenerating existing rows."""

import fcntl
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from errno import ELOOP
from functools import cache
from pathlib import Path
from stat import S_ISREG

from .inbox_render import (
    ChecklistItem,
    inventory_group,
    render_checklist,
    render_checklist_line,
)
from .sediment_platforms import DOUYIN, Platform

_TASK = re.compile(r"^\s*- \[([ xX])\] ")
# Only headings the tool writes: "2026-11-24 清点" groups and legacy "2026-11" months.
_GROUP = re.compile(r"^## (\d{4}-\d{2}-\d{2} 清点|\d{4}-(?:0[1-9]|1[0-2]))（\d+ 条）$")
_LINK = re.compile(r"\[▶\]\((?:<[^>]*>|[^)]*)\)")
_REFRESH_RETRIES = 3


class ChecklistConflict(ValueError):
    """The checklist needs attention before it can be safely used."""


@cache
def _block(platform: Platform) -> re.Pattern[str]:
    return re.compile(rf"(?<=\s)\^{re.escape(platform.marker)}({platform.id_pattern})(?=\s|$)")


@cache
def _work_id(platform: Platform) -> re.Pattern[str]:
    return re.compile(platform.id_pattern)


def _rows(lines: list[str], platform: Platform) -> dict[int, tuple[str, bool]]:
    rows = {}
    seen = set()
    for index, line in enumerate(lines):
        task = _TASK.match(line)
        if not task:
            continue
        tail = _LINK.split(line, maxsplit=1)
        if len(tail) == 1 and " // " in line:
            tail = [line.split(" // ", 1)[0]]
        markers = list(_block(platform).finditer(tail[-1]))
        rest = tail[-1][markers[0].end() :].strip() if markers else ""
        if len(markers) != 1 or (rest and not rest.startswith("//")):
            raise ChecklistConflict(f"清单第 {index + 1} 行的作品 ID 标记无效")
        work_id = markers[0][1]
        if work_id in seen:
            raise ChecklistConflict(f"清单重复出现作品 ID {work_id}")
        seen.add(work_id)
        rows[index] = work_id, task[1].lower() == "x"
    return rows


def parse_selection(text: str, *, platform: Platform = DOUYIN) -> list[str]:
    """Return checked work IDs in checklist order, rejecting ambiguous rows."""
    return [work_id for work_id, checked in _rows(text.splitlines(), platform).values() if checked]


def _summary(
    updated_at: datetime, total: int, added: int, checked: int, imported: int,
    *, read_count: int | None = None,
) -> str:
    read = f" · 本次读到 {read_count} 条" if read_count is not None else ""
    return (
        f"> 更新于 {updated_at:%Y-%m-%d %H:%M} · 共 {total} 条{read}"
        f" · 本次新增 {added} · 已勾选 {checked} · 已入库 {imported}"
    )


def _merge(
    text: str, items: list[ChecklistItem], updated_at: datetime, platform: Platform,
    *,
    render_line: Callable[[ChecklistItem], str] | None = None,
    render_header: Callable[[list[str], str, int], list[str]] | None = None,
    read_count: int | None = None,
) -> str:
    lines = text.splitlines()
    rows = _rows(lines, platform)
    existing = {work_id for work_id, _ in rows.values()}
    new = {}
    for item in items:
        if not _work_id(platform).fullmatch(item.work_id):
            raise ChecklistConflict("收藏数据中有无效的作品 ID")
        if item.work_id not in existing:
            new.setdefault(item.work_id, replace(item, new=True))
    if render_header is None and not rows and (
        not text or lines == [f"# {platform.title}", "", "暂无收藏"]
    ):
        return render_checklist(list(new.values()), updated_at, platform=platform)

    prefix = []
    groups: dict[str, list[str]] = {}
    section = prefix
    for index, line in enumerate(lines):
        group = _GROUP.fullmatch(line)
        if group:
            if group[1] in groups:
                raise ChecklistConflict(f"清单重复出现分组 {group[1]}")
            section = groups[group[1]] = []
            continue
        if index in rows:
            if section is prefix or any(row.startswith("## ") for row in section):
                raise ChecklistConflict(f"清单第 {index + 1} 行不在清点分组下")
            line = re.sub(r"^(\s*- \[[ xX]\] )🆕 ", r"\1", line, count=1)
        section.append(line)

    if new:
        today = inventory_group(updated_at)
        if today not in groups:
            groups = {today: [], **groups}
    for item in new.values():
        section = groups[today]
        insert_at = next(
            (i for i, line in enumerate(section) if line.startswith("## ")), len(section)
        )
        while insert_at and not section[insert_at - 1]:
            insert_at -= 1
        rendered = (
            render_line(item) if render_line else render_checklist_line(item, platform=platform)
        )
        section.insert(insert_at, rendered)

    checked_count = sum(checked for _, checked in rows.values())
    checked_count += sum(item.checked for item in new.values())
    imported_count = sum(is_imported_row(lines[i], platform) for i in rows)
    imported_count += sum(item.status == "imported" for item in new.values())
    total = len(rows) + len(new)
    summary = _summary(
        updated_at, total, len(new), checked_count, imported_count, read_count=read_count
    )
    if render_header:
        prefix = render_header(prefix, summary, total)
    else:
        for index, line in enumerate(prefix):
            if line.startswith("> 更新于 "):
                prefix[index] = summary
                break
    output = prefix
    for name, section in groups.items():
        if (
            read_count == 0 and not total and name.endswith(" 清点")
            and not any(line.strip() for line in section)
        ):
            continue
        while output and not output[-1]:
            output.pop()
        count = sum(bool(_TASK.match(line)) for line in section)
        output.extend(["", f"## {name}（{count} 条）", *section])
    return "\n".join(output).rstrip("\n") + "\n"


def _read_snapshot(path: Path) -> tuple[int, int, bytes] | None:
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            return info.st_ino, info.st_mtime_ns, handle.read()
    except FileNotFoundError:
        return None


def refresh_checklist(
    path: Path, items: list[ChecklistItem], updated_at: datetime, *, lock_path: Path,
    platform: Platform = DOUYIN,
) -> None:
    """Merge fresh inventory under a tool lock and recheck before replacement."""
    update_checklist(
        path, lambda text: _merge(text, items, updated_at, platform), lock_path=lock_path
    )


def update_checklist(
    path: Path, transform: Callable[[str], str], *, lock_path: Path, existing_only: bool = False
) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno == ELOOP:
            raise ChecklistConflict("清单锁文件不能是软链接") from exc
        raise
    with os.fdopen(fd, "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not existing_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(_REFRESH_RETRIES):
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                pass
            else:
                if not S_ISREG(mode):
                    raise ChecklistConflict("清单路径必须指向普通文件")
            snapshot = _read_snapshot(path)
            if existing_only and snapshot is None:
                return
            original = snapshot[2] if snapshot else b""
            updated = transform(original.decode("utf-8")).encode("utf-8")
            if original == updated:
                return
            descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
            try:
                with os.fdopen(descriptor, "wb") as staged:
                    staged.write(updated)
                    staged.flush()
                    os.fsync(staged.fileno())
                if snapshot == _read_snapshot(path) and not path.is_symlink():
                    os.replace(name, path)
                    return
            finally:
                Path(name).unlink(missing_ok=True)
    raise ChecklistConflict("清单在更新期间持续变化，请稍后重新更新")


def checklist_rows(text: str, *, platform: Platform = DOUYIN) -> dict[str, str]:
    """Read the exact original row for each work ID."""
    lines = text.splitlines()
    return {work_id: lines[index] for index, (work_id, _) in _rows(lines, platform).items()}


def row_remark(row: str, *, platform: Platform = DOUYIN) -> str:
    """The user's ``// 备注`` on one checklist row, without the ID marker.

    Only text after the ``[▶](...)`` link counts, so a ``//`` inside the title is not a remark.
    """
    parts = _LINK.split(row, maxsplit=1)
    tail = parts[1] if len(parts) == 2 else row
    match = re.search(r"(?:^|\s)//(.*)$", tail)
    if match is None:
        return ""
    return _block(platform).sub("", match[1]).strip()


@cache
def _prefix(platform: Platform) -> re.Pattern[str]:
    icon = r"(?:🖼|🎬) " if platform.key == "xiaohongshu" else "🖼 "
    status = r"✅ 已入库 · |⚠️ 不可用(?:（[^）]*）)? ?· |❌ 失败 [0-9]+ 次[^·]*· "
    # 清点可能把状态写在图标前，导入统一写在图标后。
    after = rf"(?(icon)|(?P<after>{icon})?)" if platform.key == "xiaohongshu" else ""
    return re.compile(
        rf"^(?P<new>🆕 )?(?P<icon>{icon})?(?:(?P<status>{status}){after})?"
    )


def _parts(body: str, platform: Platform) -> tuple[str, str, str]:
    match = _prefix(platform).match(body)
    assert match is not None
    icon = match["icon"] or match.groupdict().get("after") or ""
    return (match["new"] or "") + icon, match["status"] or "", body[match.end():]


def row_title(row: str, platform: Platform) -> str:
    return _parts(_TASK.sub("", row, count=1), platform)[2].split(" · ", 1)[0]


def is_imported_row(row: str, platform: Platform = DOUYIN) -> bool:
    return _parts(_TASK.sub("", row, count=1), platform)[1].startswith("✅ ")


def is_unavailable_row(row: str, platform: Platform = DOUYIN) -> bool:
    return _parts(_TASK.sub("", row, count=1), platform)[1].startswith("⚠️ ")


def apply_import_status(
    text: str, work_id: str, *, source: str = "", failures: int = 0, unavailable: bool = False,
    platform: Platform = DOUYIN,
) -> str:
    """Apply a status to the latest row while retaining the user's text."""
    lines = text.splitlines(keepends=True)
    for index, (row_id, _) in _rows(text.splitlines(), platform).items():
        if row_id != work_id:
            continue
        line = lines[index]
        if unavailable and is_unavailable_row(line, platform):
            break
        if source and is_imported_row(line, platform):
            break
        if source and ("[[" + source + "]]") not in line:
            link = _LINK.search(line)
            marker = _block(platform).search(line)
            if link or marker:
                end = link.end() if link else marker.start() - 1
                line = line[:end] + f" → [[{source}]]" + line[end:]
        check = _TASK.match(line)
        assert check is not None
        body = line[check.end() :]
        markers, _, body = _parts(body, platform)
        prefix = check[0]
        if failures >= 2:
            prefix = re.sub(r"\[[xX]\]", "[ ]", prefix)
        status = "✅ 已入库 · " if source else f"❌ 失败 {failures} 次 · "
        if unavailable:
            status = "⚠️ 不可用 · "
        lines[index] = prefix + markers + status + body
        break
    return _update_status_counts("".join(lines), platform)


def _update_status_counts(output: str, platform: Platform) -> str:
    rows = checklist_rows(output, platform=platform)
    imported = sum(is_imported_row(row, platform) for row in rows.values())
    checked = len(parse_selection(output, platform=platform))
    return re.sub(
        r"^(> 更新于 .*? · 已勾选 )\d+ · 已入库 \d+",
        rf"\g<1>{checked} · 已入库 {imported}",
        output,
        count=1,
        flags=re.M,
    )


def restore_imported_rows(
    text: str, sources: dict[str, str], *, platform: Platform = DOUYIN
) -> str:
    """Remove the import annotations without restoring a stale row snapshot."""
    lines = text.splitlines(keepends=True)
    seen = set()
    for index, (work_id, _) in _rows(text.splitlines(), platform).items():
        if work_id not in sources:
            continue
        seen.add(work_id)
        line = lines[index]
        task = _TASK.match(line)
        assert task is not None
        body = line[task.end() :]
        link = _LINK.search(body)
        marker = _block(platform).search(body)
        annotation = f" → [[{sources[work_id]}]]"
        if is_imported_row(line, platform):
            position = link.end() if link else body.find(annotation)
            if position < 0 or not body.startswith(annotation, position):
                raise ChecklistConflict(f"作品 {work_id} 的清单链接已经改变")
            body = body[:position] + body[position + len(annotation) :]
            body = body.replace("✅ 已入库 · ", "", 1)
        elif not marker:
            raise ChecklistConflict(f"找不到作品 {work_id} 的清单标记")
        lines[index] = task[0][: task.start(1)] + "x] " + body
    if seen != sources.keys():
        raise ChecklistConflict("撤销所需的清单条目已被移除")
    return _update_status_counts("".join(lines), platform)


def sync_import_rows(text: str, rows: list[sqlite3.Row], platform: Platform) -> str:
    for item in rows:
        if item["state"] in {"skipped", "imported"} and item["source_name"]:
            text = apply_import_status(
                text, item["work_id"], source=Path(item["source_name"]).stem,
                platform=platform,
            )
        elif item["state"] == "unavailable":
            text = apply_import_status(
                text, item["work_id"], unavailable=True, platform=platform
            )
        elif item["state"] == "failed":
            text = apply_import_status(
                text, item["work_id"], failures=item["failure_no"], platform=platform
            )
    return text
