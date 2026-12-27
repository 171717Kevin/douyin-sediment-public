"""Render and merge a prepared Xiaohongshu inventory into the user's checklist."""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from pathlib import Path

from .inbox import _merge, update_checklist
from .inbox_render import ChecklistItem, _note, _status, _text
from .sediment_platforms import XIAOHONGSHU


class UpdateKind(Enum):
    LOGGED_OUT = auto()
    COMPLETE = auto()
    LIMIT = auto()
    STALLED = auto()
    TIMEOUT = auto()
    VERIFICATION = auto()
    RATE_LIMIT = auto()
    EXPIRED = auto()
    FAILED = auto()
    MISMATCH = auto()
    ACCOUNT_SWITCHED = auto()
    BROWSER_ERROR = auto()


class FailureReason(Enum):
    STRUCTURE = auto()
    OWNERSHIP = auto()


@dataclass(frozen=True)
class XhsChecklistUpdate:
    kind: UpdateKind
    items: list[ChecklistItem]
    read_count: int
    reason: FailureReason | None = None


_TITLE = f"# {XIAOHONGSHU.title}"
_WARNING = "> [!warning] ⏳ 还没读完\n> 已读 {n} 条，"
_RESUME = "\n> 对 Codex 说「继续刷新小红书清单」接着读。已勾选的不受影响。"
_PAUSE = (
    "\n> 已读到的 {n} 条已保存。请先在手机小红书 App 里确认账号状态，"
    "过一段时间后再对 Codex 说「继续刷新小红书清单」。工具不会自己重试。"
)
_REASONS = {
    FailureReason.STRUCTURE: "页面结构可能已变化",
    FailureReason.OWNERSHIP: "确认不了这是本人的收藏页",
}
_ALERTS = {
    UpdateKind.LIMIT: _WARNING + "本次读到上限后停下，后面的还没读。" + _RESUME,
    UpdateKind.STALLED: _WARNING + "页面连续几次没有加载出新内容，先停下了。" + _RESUME,
    UpdateKind.BROWSER_ERROR: _WARNING + "专用浏览器中途出错，先停下了。" + _RESUME,
    UpdateKind.TIMEOUT: _WARNING + "本次清点时间到了，先停下了。" + _RESUME,
    UpdateKind.VERIFICATION: "> [!danger] ⏸ 已暂停：小红书要求安全验证" + _PAUSE,
    UpdateKind.RATE_LIMIT: "> [!danger] ⏸ 已暂停：小红书限制了访问频率" + _PAUSE,
    UpdateKind.EXPIRED: (
        "> [!danger] ⏸ 已暂停：小红书登录已失效\n"
        "> 已读到的 {n} 条已保存。可能是同一账号在别的网页登录了。"
        "请重新扫码登录，然后对 Codex 说「继续刷新小红书清单」。"
    ),
    UpdateKind.ACCOUNT_SWITCHED: (
        "> [!danger] ⏸ 已暂停：清点中途换了小红书账号\n"
        "> 换号前读到的 {n} 条已保存，换号之后的内容没有写入。"
        "请换回原来的账号登录，然后对 Codex 说「继续刷新小红书清单」。目前不支持换绑。"
    ),
    UpdateKind.FAILED: (
        "> [!danger] ❌ 这次没有读成：{reason}\n"
        "> 清单保持上次的样子，没有删除或改动任何条目。工具不会自己重试。"
    ),
    UpdateKind.MISMATCH: (
        "> [!danger] 当前登录的不是之前绑定的账号\n"
        "> 清单没有改动。请换回原账号登录；目前不支持换绑。"
    ),
}


def _escape(value: str) -> str:
    return _text(value).replace("|", r"\|").replace("#", r"\#").replace("//", r"/\/")


def _render_line(item: ChecklistItem) -> str:
    checked = "x" if item.checked else " "
    new = "🆕 " if item.new else ""
    status = _status(item, _escape(item.detail))
    icon = "🖼" if item.image_post else "🎬"
    title = _escape(item.title[:40]) or "无标题"
    author = _escape(item.author) or "未知作者"
    media = _escape(item.media_label) or ("张数未知" if item.image_post else "时长未知")
    source = f" → {_note(item.source_title)}" if item.source_title else ""
    remark = f" // {item.remark}" if item.remark else ""
    return (
        f"- [{checked}] {new}{status}{icon} {title} · @{author} · {media} · "
        f"[▶](<{item.url}>){source}{remark} ^{XIAOHONGSHU.marker}{item.work_id}"
    )


_SUMMARY = re.compile(
    r"> 更新于 \d{4}-\d{2}-\d{2} \d{2}:\d{2} · 共 \d+ 条(?: · 本次读到 \d+ 条)?"
    r" · 本次新增 \d+ · 已勾选 \d+ · 已入库 \d+"
)
_REASON_PATTERN = "(?:" + "|".join(map(re.escape, _REASONS.values())) + ")"
_OLD_ALERTS = [
    _ALERTS[kind].replace("目前不支持换绑", "v0.4.0 不支持换绑")
    for kind in (UpdateKind.ACCOUNT_SWITCHED, UpdateKind.MISMATCH)
]
_ALERT_PATTERNS = [
    [
        re.compile(
            re.escape(line)
            .replace(r"\{n\}", "[0-9]+")
            .replace(r"\{reason\}", _REASON_PATTERN)
        )
        for line in template.splitlines()
    ]
    for template in (*_ALERTS.values(), *_OLD_ALERTS)
]


def _split_header(
    lines: list[str], *, preserve_spacing: bool = False
) -> tuple[str, list[str], list[str]]:
    """Keep original line endings when only the alert is being updated."""
    index = 0
    title = _TITLE
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index < len(lines) and lines[index].startswith("# "):
        title = lines[index]
        index += 1
    if preserve_spacing:
        title = "".join(lines[:index])
    kept = []
    while index < len(lines) and not lines[index].startswith("## "):
        for patterns in _ALERT_PATTERNS:
            if index + len(patterns) <= len(lines) and all(
                pattern.fullmatch(lines[index + offset].rstrip("\r\n"))
                for offset, pattern in enumerate(patterns)
            ):
                index += len(patterns)
                break
        else:
            kept.append(lines[index])
            index += 1
    return title, kept, lines[index:]


def _replace_alert(text: str, alert: str, *, preserve_spacing: bool = False) -> str:
    title, kept, body = _split_header(
        text.splitlines(keepends=True), preserve_spacing=preserve_spacing
    )
    newline = "\r\n" if title.endswith("\r\n") else "\n"
    if title and not title.endswith("\n"):
        title += newline
    rest = "".join(kept + body)
    if not preserve_spacing and rest and not rest.startswith(("\r", "\n")):
        rest = newline + rest
    return title + alert.replace("\n", newline) + newline + rest


def _refresh(text: str, update: XhsChecklistUpdate, updated_at: datetime) -> str:
    reason = ""
    if update.kind is UpdateKind.FAILED:
        if update.reason is None:
            raise ValueError("缺少读取失败原因")
        reason = _REASONS[update.reason]
    alert = _ALERTS.get(update.kind, "").format(n=update.read_count, reason=reason)
    if update.kind in (UpdateKind.FAILED, UpdateKind.MISMATCH):
        return _replace_alert(text, alert)

    complete = update.kind is UpdateKind.COMPLETE

    def header(prefix: list[str], summary: str, total: int) -> list[str]:
        title, kept, body = _split_header(prefix)
        hint = f"> {XIAOHONGSHU.hint}"
        old = {f"> {line}" for line in XIAOHONGSHU.old_hints}
        user = []
        for line in kept:
            if _SUMMARY.fullmatch(line) or line in old or line in (hint, "暂无收藏"):
                continue
            if line or user:
                user.append(line)
        while user and not user[-1]:
            user.pop()
        lines = [title]
        if alert:
            lines.extend([alert, ""])
        if complete and not total:
            lines.extend(["", "暂无收藏"])
        else:
            lines.extend([summary, hint])
        if user:
            lines.extend(["", *user])
        if body:
            lines.extend(["", *body])
        return lines

    return _merge(
        text, update.items, updated_at, XIAOHONGSHU,
        render_line=_render_line, render_header=header,
        read_count=0 if complete and update.read_count == 0 else None,
    )


def write_xhs_checklist(
    path: Path, update: XhsChecklistUpdate, updated_at: datetime, *, lock_path: Path,
    alert_only: bool = False,
) -> None:
    if update.kind is UpdateKind.LOGGED_OUT:
        return
    if alert_only:
        # No list yet: return before touching the list lock, whose folder may not exist.
        if not path.exists():
            return
        alert = _ALERTS[update.kind].format(n=update.read_count)
        update_checklist(
            path, lambda text: _replace_alert(text, alert, preserve_spacing=True),
            lock_path=lock_path, existing_only=True,
        )
        return
    update_checklist(path, lambda text: _refresh(text, update, updated_at), lock_path=lock_path)
