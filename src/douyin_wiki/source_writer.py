"""Render a frozen source note and save it through the durable import ledger."""

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from . import import_batch
from .favorites_models import FavoriteWork
from .import_batch import (
    ImportBatches,
    ImportConflict,
    _digest,
    _video_id,
    validate_attachment_name,
)
from .sediment_platforms import PLATFORMS

_TAG = re.compile(r"[#＃@＠][^\s#＃@＠]+")
_FILENAME_SYMBOL = re.compile(
    r'[/\\:#^\[\]|?*"<>\x00-\x1f\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]'
)
_LINK_CHARS = frozenset("#^[]|/\\\n\r")


@dataclass(frozen=True)
class SourceNote:
    work_id: str
    name: str
    markdown: str
    topics: tuple[str, ...]
    candidate_topic: str
    review_reason: str
    no_content: bool
    attachments: tuple[tuple[str, bytes], ...]
    removed: tuple[str, ...] = ()


class _Quoted(str):
    pass


class _SourceYaml(yaml.SafeDumper):
    pass


def _represent_string(dumper, value):
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"')


_SourceYaml.add_representer(_Quoted, _represent_string)


def _filename_part(value: str, fallback: str) -> str:
    cleaned = _FILENAME_SYMBOL.sub(" ", _TAG.sub("", value))
    return " ".join(cleaned.split())[:40].strip(" .") or fallback


def _inline(value: str) -> str:
    return " ".join(value.split())


def _timestamp(seconds: int) -> str:
    if type(seconds) is not int or seconds < 0:
        raise ValueError("时间必须为非负整数秒")
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _validate_topics(
    takeaways: tuple[str, ...], topics: tuple[str, ...], candidate_topic: str
) -> tuple[str, ...]:
    if len(takeaways) > 7:
        raise ValueError("来源笔记最多包含 7 条要点")
    topics = tuple(dict.fromkeys(topics))
    if any(not topic or _LINK_CHARS.intersection(topic) for topic in topics):
        raise ValueError("主题名称无效")
    if topics and candidate_topic:
        raise ValueError("已关联主题时应留空候选主题")
    if any(char in candidate_topic for char in "[]\r\n"):
        raise ValueError("候选主题应为纯文字")
    return topics


def _source_yaml(
    label: str,
    canonical: str,
    work_id: str,
    author: str,
    captured: datetime,
    duration: str,
    topics: tuple[str, ...],
    candidate_topic: str,
    review_reason: str,
) -> str:
    metadata = {
        "type": "source",
        "platform": label,
        "source": _Quoted(canonical),
        "video_id": _Quoted(work_id),
        "author": [_Quoted(author)],
        "captured": captured.date(),
        "duration": _Quoted(duration),
        "topics": [_Quoted(f"[[{topic}]]") for topic in topics],
        "candidate_topic": _Quoted(candidate_topic),
        "status": "待核对" if review_reason else "待归类",
    }
    return yaml.dump(metadata, Dumper=_SourceYaml, allow_unicode=True, sort_keys=False).rstrip()


def render_source(
    *,
    work_id: str,
    title: str,
    author: str,
    url: str,
    captured: datetime,
    duration_seconds: int | None,
    summary: str,
    transcript: str,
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
    kind = "image_note" if "/note/" in url else "video"
    try:
        canonical = FavoriteWork(work_id=work_id, canonical_url=url, source_kind=kind).canonical_url
    except ValueError as exc:
        raise ValueError("来源链接必须对应同一抖音作品") from exc
    topics = _validate_topics(takeaways, topics, candidate_topic)
    if kind == "image_note":
        duration = ""
    elif duration_seconds is None:
        raise ValueError("视频缺少时长")
    else:
        duration = _timestamp(duration_seconds)
    author = _inline(author) or "未知作者"
    review_reason = _inline(review_reason)
    if kind == "video" and (no_content or not transcript.strip()):
        review_reason = review_reason or "无可核对的口播内容"
    excerpts_md = []
    for seconds, quote in excerpts:
        if not quote.strip() or (
            quote not in transcript and quote not in transcript.replace("\n\n", "")
        ):
            raise ValueError("原文片段必须逐字出现在逐字稿中")
        stamp = "" if kind == "image_note" else f"[{_timestamp(seconds)}] "
        excerpts_md.append(f"- {stamp}{_inline(quote)}")
    suffix = "（作者说法，未核实）" if sensitive_guidance else ""
    lines = [
        "---",
        _source_yaml(
            "抖音",
            canonical,
            work_id,
            author,
            captured,
            duration,
            topics,
            candidate_topic,
            review_reason,
        ),
        "---",
        "",
        f"# {_inline(title) or '无标题'}",
        "",
        "> [!info] 来源",
        f"> [打开原视频](<{canonical}>)",
        f"> 作者：{author}",
        "> 平台：抖音",
        f"> 采集时间：{captured:%Y-%m-%d %H:%M}",
    ]
    if duration:
        lines.append(f"> 时长：{duration}")
    assets = tuple((attachments or {}).items())
    for name, _ in assets:
        validate_attachment_name(name)
        lines.extend(["", f"![[附件/{work_id}/{name}]]"])
    lines.extend(
        [
            "",
            "## 一句话总结",
            "",
            _inline(summary) or "无可提炼内容",
            "",
            "## 要点",
            "",
            *([f"- {_inline(item)}" for item in takeaways] or ["无"]),
            "",
            "## 做法与工具",
            "",
            *([f"- {_inline(item)}{suffix}" for item in actions] or ["无"]),
            "",
            "## 原文摘录" if kind == "image_note" else "## 带时间戳的原文片段",
            "",
            *(excerpts_md or ["无"]),
            "",
            "## 完整逐字稿",
            "",
            transcript.rstrip() or "无",
            "",
            "## 我的备注",
            "",
        ]
    )
    name = f"{_filename_part(author, '未知作者')}-{_filename_part(title, '无标题')}.md"
    return SourceNote(
        work_id,
        name,
        "\n".join(lines),
        topics,
        candidate_topic,
        review_reason,
        no_content,
        assets,
        tuple(removed),
    )


def save_source(batches: ImportBatches, batch_id: str, source: SourceNote) -> Path:
    directory = batches.vault / "05 知识库/20-主题研究"
    if source.topics:
        batches.verify_path(directory)
        for topic in source.topics:
            if not topic or _LINK_CHARS.intersection(topic):
                raise ValueError("主题名称无效")
            path = directory / f"{topic}.md"
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"找不到可关联的主题页：{topic}")
    return batches.commit_source(
        batch_id,
        source.work_id,
        source.name,
        source.markdown,
        no_content=source.no_content,
        review_reason=source.review_reason,
        topic=source.topics[0] if source.topics else "",
        candidate_topic=source.candidate_topic,
        attachments=dict(source.attachments),
        removed=source.removed,
    )


def _name_taken(batches: ImportBatches, conn: sqlite3.Connection, name: str) -> bool:
    # 写到一半中断的笔记还没有文件，但恢复时会沿用记录里的名字。
    if conn.execute(
        "SELECT 1 FROM import_items WHERE state='writing' AND source_name=?", (name,)
    ).fetchone():
        return True
    for platform in PLATFORMS.values():
        path = batches.vault / platform.sources / name
        batches.verify_path(path)
        if path.exists():
            return True
    return False


def existing_sources(batches: ImportBatches) -> dict[str, str]:
    batches.verify_path(batches.sources)
    found = {}
    for path in batches.sources.glob("*.md"):
        if path.is_symlink() or not path.is_file():
            continue
        work_id = _video_id(path.read_bytes(), batches.platform)
        if work_id in found:
            raise ImportConflict(f"作品 {work_id} 有多个来源笔记")
        if work_id:
            found[work_id] = path.name
    return found


def recover_writes(batches: ImportBatches, rows: list[sqlite3.Row]) -> None:
    for row in rows:
        path = batches.sources / row["source_name"]
        batches.verify_path(path)
        if not path.exists():
            moved = existing_sources(batches).get(row["work_id"])
            if moved:
                raise ImportConflict(f"作品 {row['work_id']} 的来源路径已改变")
            continue
        if not path.is_file():
            raise ImportConflict(f"来源路径不是文件：{path.name}")
        content = path.read_bytes()
        if (
            _video_id(content, batches.platform) != row["work_id"]
            or _digest(content) != row["digest"]
        ):
            raise ImportConflict(f"来源内容已改变：{path.name}")
        with batches.db.connect() as conn:
            attachments = conn.execute(
                "SELECT name,digest FROM import_attachments "
                "WHERE batch_id=? AND platform=? AND work_id=?",
                (row["batch_id"], batches.platform.key, row["work_id"]),
            ).fetchall()
        for asset in attachments:
            validate_attachment_name(asset["name"])
            target = batches.sources / "附件" / row["work_id"] / asset["name"]
            batches.verify_path(target)
            if not target.is_file() or _digest(target.read_bytes()) != asset["digest"]:
                raise ImportConflict(f"附件内容冲突：{asset['name']}")
        batches._mark_imported(row["batch_id"], row["work_id"])


def commit_source(
    batches: ImportBatches,
    batch_id: str,
    work_id: str,
    name: str,
    markdown: str,
    *,
    no_content: bool = False,
    review_reason: str = "",
    topic: str = "",
    candidate_topic: str = "",
    attachments: dict[str, bytes] | None = None,
    removed: tuple[str, ...] = (),
) -> Path:
    if Path(name).name != name or not name.endswith(".md") or any(c in name for c in "[]|\\"):
        raise ValueError("来源笔记文件名无效")
    content = markdown.encode("utf-8")
    if _video_id(content, batches.platform) != work_id:
        raise ValueError("来源笔记 video_id 与待导入作品不一致")
    digest = _digest(content)
    attachments = attachments or {}
    manifest = {}
    for attachment_name, image in attachments.items():
        validate_attachment_name(attachment_name)
        if not image:
            raise ValueError("图片附件为空")
        manifest[attachment_name] = _digest(image)
    folder = batches.sources / "附件" / work_id
    with batches._locked():
        batches._recover()
        existing = None
        with batches.db.connect() as conn:
            row = batches._item(conn, batch_id, work_id)
            if row["state"] == "imported":
                batches._sync_rows([row])
                return batches.sources / row["source_name"]
            if row["state"] not in {"pending", "writing"}:
                raise ImportConflict("当前条目不能写入来源笔记")
            if row["state"] == "writing":
                name = row["source_name"]
                if digest != row["digest"]:
                    raise ImportConflict("重新提交与已记录的写入内容不一致")
                recorded = dict(
                    conn.execute(
                        "SELECT name,digest FROM import_attachments "
                        "WHERE batch_id=? AND platform=? AND work_id=?",
                        (batch_id, batches.platform.key, work_id),
                    )
                )
                if manifest != recorded:
                    raise ImportConflict("重新提交与已记录的附件不一致")

            else:
                existing = existing_sources(batches).get(work_id)
                if existing:
                    conn.execute(
                        """UPDATE import_items SET state='skipped',source_name=?
                           WHERE batch_id=? AND platform=? AND work_id=?""",
                        (existing, batch_id, batches.platform.key, work_id),
                    )
                else:
                    if _name_taken(batches, conn, name):
                        # 文件名最长 255 字节，先给作品 ID 留出位置。
                        room = 255 - len(f"-{work_id}.md")
                        stem = Path(name).stem.encode()[:room].decode(errors="ignore")
                        name = f"{stem}-{work_id}.md"
                        if _name_taken(batches, conn, name):
                            raise ImportConflict(f"来源文件名冲突：{name}")
                    for attachment_name in manifest:
                        target = folder / attachment_name
                        batches.verify_path(target)
                        if target.exists():
                            raise ImportConflict(f"附件已存在：{attachment_name}")
                    conn.executemany(
                        "INSERT INTO import_attachments "
                        "(batch_id,platform,work_id,name,digest) "
                        "VALUES (?,?,?,?,?)",
                        [
                            (batch_id, batches.platform.key, work_id, attachment_name, fingerprint)
                            for attachment_name, fingerprint in manifest.items()
                        ],
                    )
                    conn.execute(
                        """UPDATE import_items SET state='writing',source_name=?,digest=?
                           WHERE batch_id=? AND platform=? AND work_id=?""",
                        (name, digest, batch_id, batches.platform.key, work_id),
                    )
                    conn.execute(
                        "INSERT INTO import_source_feedback "
                        "(batch_id,platform,work_id,no_content,"
                        "review_reason,topic,candidate_topic) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            batch_id,
                            batches.platform.key,
                            work_id,
                            no_content,
                            review_reason,
                            topic,
                            candidate_topic,
                        ),
                    )
                    conn.executemany(
                        "INSERT INTO import_source_removed "
                        "(batch_id,platform,work_id,seq,text) "
                        "VALUES (?,?,?,?,?)",
                        [
                            (batch_id, batches.platform.key, work_id, seq, text)
                            for seq, text in enumerate(removed)
                        ],
                    )
        if existing is None:
            path = batches.sources / name
            batches.verify_path(path)
            for attachment_name, image in attachments.items():
                target = folder / attachment_name
                batches.verify_path(target)
                if target.exists():
                    if (
                        not target.is_file()
                        or _digest(target.read_bytes()) != manifest[attachment_name]
                    ):
                        raise ImportConflict(f"附件内容冲突：{attachment_name}")
                else:
                    import_batch._publish_file(target, image)
            import_batch._publish_file(path, content)
            batches._mark_imported(batch_id, work_id)
        else:
            path = batches.sources / existing
        with batches.db.connect() as conn:
            batches._sync_rows([batches._item(conn, batch_id, work_id)])
        return path
