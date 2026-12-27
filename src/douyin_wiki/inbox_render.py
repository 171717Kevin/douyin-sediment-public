"""Render the Obsidian favorites list and import report from prepared data."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .sediment_platforms import DOUYIN, Platform

ChecklistStatus = Literal["pending", "imported", "unavailable", "failed"]
ImportOutcome = Literal["success", "no_content", "failed", "unavailable", "skipped"]
_OUTCOME_LABELS = {
    "success": "成功",
    "no_content": "无可提炼内容",
    "failed": "失败",
    "unavailable": "不可用",
    "skipped": "跳过",
}


@dataclass(frozen=True)
class ChecklistItem:
    work_id: str
    title: str
    author: str
    url: str
    media_label: str
    checked: bool = False
    new: bool = False
    image_post: bool = False
    status: ChecklistStatus = "pending"
    detail: str = ""
    source_title: str = ""
    remark: str = ""


@dataclass(frozen=True)
class ImportResult:
    title: str
    outcome: ImportOutcome
    detail: str = ""
    source_title: str = ""
    review_reason: str = ""
    topic: str = ""
    candidate_topic: str = ""
    removed: tuple[str, ...] = ()


def _text(value: str) -> str:
    """Keep display text on one line and literal in Markdown."""
    value = " ".join(value.split())
    for character in "\\`*_[]<>^":
        value = value.replace(character, "\\" + character)
    return value


def _note(title: str) -> str:
    return f"[[{title}]]"


def _status(item: ChecklistItem, detail: str) -> str:
    return {
        "pending": "",
        "imported": "✅ 已入库 · ",
        "unavailable": f"⚠️ 不可用（{detail}）· " if item.detail else "⚠️ 不可用 · ",
        "failed": f"❌ {detail} · ",
    }[item.status]


def render_checklist_line(item: ChecklistItem, *, platform: Platform = DOUYIN) -> str:
    status = _status(item, _text(item.detail))
    markers = ("🆕 " if item.new else "") + ("🖼 " if item.image_post else "")
    title = _text(item.title[:40])
    author = _text(item.author or "未知作者")
    media = _text(item.media_label)
    fields = f"{markers}{status}{title} · @{author} · {media}"
    link = f"[▶](<{item.url}>)"
    source = f" → {_note(item.source_title)}" if item.source_title else ""
    remark = f" // {item.remark}" if item.remark else ""
    checked = "x" if item.checked else " "
    return f"- [{checked}] {fields} · {link}{source}{remark} ^{platform.marker}{item.work_id}"


def render_checklist(
    items: list[ChecklistItem], updated_at: datetime, *, platform: Platform = DOUYIN
) -> str:
    lines = [f"# {platform.title}"]
    if not items:
        return "\n".join([*lines, "", "暂无收藏", ""])
    lines.extend([
        f"> 更新于 {updated_at:%Y-%m-%d %H:%M} · 共 {len(items)} 条"
        f" · 本次新增 {sum(item.new for item in items)}"
        f" · 已勾选 {sum(item.checked for item in items)}"
        f" · 已入库 {sum(item.status == 'imported' for item in items)}",
        f"> {platform.hint}",
    ])
    lines.extend(["", f"## {inventory_group(updated_at)}（{len(items)} 条）"])
    lines.extend(render_checklist_line(item, platform=platform) for item in items)
    return "\n".join([*lines, ""])


def inventory_group(updated_at: datetime) -> str:
    """Name the checklist group for works first seen in this inventory."""
    return f"{updated_at:%Y-%m-%d} 清点"


def _source_detail(result: ImportResult) -> str:
    if result.outcome == "no_content":
        return "无可提炼内容"
    if result.topic:
        return f"已关联 {_note(result.topic)}，待归类"
    if result.candidate_topic:
        return f"候选主题：{_text(result.candidate_topic)}"
    return "待核对" if result.review_reason else "待归类"


def render_batch_report(
    batch_id: str, finished_at: datetime, machine_duration: str, results: list[ImportResult],
    platform: Platform = DOUYIN,
) -> str:
    totals = [
        f"{label} {sum(result.outcome == outcome for result in results)}"
        for outcome, label in _OUTCOME_LABELS.items()
        if outcome in {"success", "no_content", "failed"}
        or any(result.outcome == outcome for result in results)
    ]
    lines = [
        f"# {platform.label}批次报告 {batch_id}",
        f"> {finished_at:%m-%d %H:%M} · 共 {len(results)} 条："
        + " · ".join(totals)
        + f" · 机器耗时 {_text(machine_duration)}",
        f"> 不满意？在 Codex 里说「撤销批次 {batch_id}」",
    ]
    reviews = [result for result in results if result.source_title and result.review_reason]
    if reviews:
        lines.extend(["", "## 👀 建议优先抽查"])
        lines.extend(
            f"- [ ] {_note(result.source_title)}：{_text(result.review_reason)}"
            for result in reviews
        )
    needs_action = [result for result in results if result.outcome in {"unavailable", "failed"}]
    if needs_action:
        lines.extend(["", "## ⚠️ 需要你处理"])
        lines.extend(
            f"- {_text(result.title)}：{_OUTCOME_LABELS[result.outcome]}（{_text(result.detail)}）"
            for result in needs_action
        )
    skipped = [result for result in results if result.outcome == "skipped"]
    if skipped:
        lines.extend(["", "## 已跳过"])
        lines.extend(f"- {_text(result.title)}：{_text(result.detail)}" for result in skipped)
    trimmed = [result for result in results if result.source_title and result.removed]
    if trimmed:
        lines.extend(["", "## 校对删除的段落"])
        for result in trimmed:
            quoted = "；".join(f"「{_text(text)}」" for text in result.removed)
            lines.append(f"- {_note(result.source_title)}：{quoted}")
    sources = [result for result in results if result.source_title and result.outcome != "skipped"]
    lines.extend(["", f"## 来源笔记（{len(sources)}）"])
    lines.extend(f"- {_note(result.source_title)} → {_source_detail(result)}" for result in sources)
    lines.extend(["", "> 抽查后，可在 Vault 里对 AI 说「整合待归类来源」。", ""])
    return "\n".join(lines)
