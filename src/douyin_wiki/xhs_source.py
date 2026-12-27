"""Render Xiaohongshu notes from local, untrusted text and verified attachments."""

import re
from dataclasses import dataclass
from datetime import datetime

from .import_batch import validate_attachment_name
from .sediment_platforms import XIAOHONGSHU
from .source_writer import (
    SourceNote,
    _filename_part,
    _inline,
    _source_yaml,
    _timestamp,
    _validate_topics,
)


@dataclass(frozen=True)
class ImagePage:
    index: int
    total: int
    text: str
    uncertain: bool = False
    removed: bool = False


def literal_markdown(text: str) -> str:
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", "", text)
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"([\\`*|\[\]<#$^])", r"\\\1", line.lstrip())
        # 夹在文字中间的下划线不会变成格式，保持原样方便搜索。
        line = re.sub(r"(?<![^\W_])_|_(?![^\W_])", r"\\_", line)
        if line.startswith(("---", ">")) or re.fullmatch(r"(?:-+|=)\s*", line):
            line = "\\" + line
        # 连续三个等号也不能留下可配对的高亮标记。
        line = re.sub(r"%{2,}|={2,}|~{2,}", lambda m: "".join("\\" + c for c in m[0]), line)
        lines.append(line)
    return "\n".join(lines)


def _excerpts(
    excerpts: list[tuple[int, str]],
    is_video: bool,
    transcript: str,
    pages: tuple[ImagePage, ...],
    body: str,
) -> list[str]:
    lines = []
    for seconds, quote in excerpts:
        if not quote.strip():
            raise ValueError("原文片段不能为空")
        if is_video and (quote in transcript or quote in transcript.replace("\n\n", "")):
            prefix = f"[{_timestamp(seconds)}] "
        elif not is_video and any(quote in page.text for page in pages):
            prefix = ""
        elif quote in body:
            prefix = "（正文）"
        else:
            raise ValueError("原文片段必须逐字出现在逐字稿、图片文字或正文中")
        lines.append(f"- {prefix}{literal_markdown(quote)}")
    return lines


def render_xhs_source(
    *,
    note_id: str,
    title: str,
    author: str,
    captured: datetime,
    duration_seconds: int | None,
    is_video: bool,
    summary: str,
    body: str,
    transcript: str = "",
    pages: tuple[ImagePage, ...] = (),
    excerpts: list[tuple[int, str]],
    takeaways: tuple[str, ...] = (),
    actions: tuple[str, ...] = (),
    topics: tuple[str, ...] = (),
    candidate_topic: str = "",
    review_reason: str = "",
    no_content: bool = False,
    sensitive_guidance: bool = False,
    attachments: dict[str, bytes] | None = None,
    removed: tuple[str, ...] = (),
) -> SourceNote:
    if not re.fullmatch(XIAOHONGSHU.id_pattern, note_id):
        raise ValueError("小红书笔记 ID 无效")
    topics = _validate_topics(takeaways, topics, candidate_topic)
    canonical = f"https://www.xiaohongshu.com/explore/{note_id}"
    duration = _timestamp(duration_seconds) if is_video and duration_seconds is not None else ""
    author = _inline(author) or "未知作者"
    body = body.replace("[话题]", "")
    review_reason = _inline(review_reason)
    if is_video and not transcript.strip():
        review_reason = review_reason or "无可核对的口播内容"
    if not is_video and not body.strip() and not any(
        page.text.strip() or page.removed for page in pages
    ):
        review_reason = review_reason or "图片没有识别出文字，也没有正文"
    metadata = _source_yaml(
        XIAOHONGSHU.label,
        canonical,
        note_id,
        # 属性里的双方括号会被 Obsidian 当成链接。
        author.replace("[[", "［［").replace("]]", "］］"),
        captured,
        duration,
        topics,
        candidate_topic,
        review_reason,
    )
    info = (
        f"> 作者：{literal_markdown(author)} / 平台：小红书 / 采集时间：{captured:%Y-%m-%d %H:%M}"
    )
    lines = [
        "---",
        metadata,
        "---",
        "",
        f"# {literal_markdown(_inline(title) or '无标题')}",
        "",
        "> [!info] 来源",
        f"> [打开原笔记](<{canonical}>)",
        info + (f" / 时长：{duration}" if duration else ""),
    ]
    assets = tuple((attachments or {}).items())
    for name, _ in assets:
        validate_attachment_name(name)
        lines.extend(["", f"![[附件/{note_id}/{name}]]"])
    suffix = "（作者说法，未核实）" if sensitive_guidance else ""
    quotes = _excerpts(excerpts, is_video, transcript, pages, body)
    lines.extend(
        [
            "",
            "## 一句话总结",
            "",
            literal_markdown(summary) or "无可提炼内容",
            "",
            "## 要点",
            "",
            *([f"- {literal_markdown(item)}" for item in takeaways] or ["无"]),
            "",
            "## 做法与工具",
            "",
            *([f"- {literal_markdown(item)}{suffix}" for item in actions] or ["无"]),
            "",
            "## 带时间戳的原文片段" if is_video else "## 原文摘录",
            "",
            *(quotes or ["无"]),
            "",
            "## 作者正文",
            "",
            literal_markdown(body) if body.strip() else "无",
        ]
    )
    if is_video:
        lines.extend(["", "## 完整逐字稿", "", literal_markdown(transcript) or "无"])
    else:
        lines.extend(["", "## 图片文字"])
        for page in pages:
            lines.extend(["", f"### 第 {page.index} 张 / 共 {page.total} 张", ""])
            if page.removed:
                lines.append("（只有界面文字或水印，已删除）")
            elif not page.text.strip():
                lines.append("（没有识别出文字，待复核）")
            else:
                if page.uncertain:
                    lines.append("（识别把握低，待复核）")
                lines.append(literal_markdown(page.text))
    lines.extend(["", "## 我的备注", ""])
    name = f"{_filename_part(author, '未知作者')}-{_filename_part(title, '无标题')}.md"
    return SourceNote(
        note_id,
        name,
        "\n".join(lines),
        topics,
        candidate_topic,
        review_reason,
        no_content,
        assets,
        tuple(removed),
    )
