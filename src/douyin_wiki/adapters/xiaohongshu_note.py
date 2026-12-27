"""从主文档的初始状态读取单条笔记。"""

import math
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlencode

from .xiaohongshu_favorites import REDNOTE_HOST, _initial_state, _owner, _text, _unwrap


class NoteProblem(StrEnum):
    UNREADABLE = "unreadable"
    MISSING = "missing"


@dataclass(frozen=True)
class NoteDetail:
    note_id: str
    title: str = field(repr=False)
    author: str = field(repr=False)
    body: str = field(repr=False)
    is_video: bool
    images: tuple[tuple[str, ...], ...] = field(repr=False)
    videos: tuple[str, ...] = field(repr=False)
    duration_seconds: int | None


@dataclass(frozen=True)
class NoteRead:
    owner: str | None = field(repr=False)
    note: NoteDetail | None
    problem: NoteProblem | None


def note_url(note_id: str, token: str) -> str:
    query = urlencode({"xsec_token": token, "xsec_source": "pc_collect"})
    return f"https://{REDNOTE_HOST}/explore/{note_id}?{query}"


def _urls(values):
    return tuple(dict.fromkeys(url for url in values if _text(url).strip()))


def _images(card):
    for image in card.get("imageList") or []:
        info = image.get("infoList") or []
        ordered = sorted(info, key=lambda item: item.get("imageScene") != "WB_DFT")
        yield _urls(
            [image.get("urlDefault"), *(item.get("url") for item in ordered), image.get("urlPre")]
        )


def _positive(value):
    return type(value) in (float, int) and value > 0 and math.isfinite(value)


def _video(card):
    video = card.get("video") or {}
    media = video.get("media") or {}
    groups = media.get("stream") or {}
    streams = [item for group in groups.values() if isinstance(group, list) for item in group]
    streams.sort(key=lambda s: s["size"] if _positive(s.get("size")) else math.inf)
    urls = []
    seconds = None
    for stream in streams:
        urls.append(stream.get("masterUrl"))
        backups = stream.get("backupUrls")
        if isinstance(backups, list):
            urls.extend(backups)
        if seconds is None and _positive(stream.get("duration")):
            seconds = stream["duration"] / 1000
    for source in (media.get("video"), video.get("capa")):
        if seconds is None and source and _positive(source.get("duration")):
            seconds = source["duration"]
    return _urls(urls), int(seconds + 0.5) if seconds is not None else None


def read_note(html: str, note_id: str) -> NoteRead:
    owner = None
    try:
        state = _initial_state(html)
        owner = _owner(_unwrap(state["user"]))
        details = _unwrap(_unwrap(state["note"])["noteDetailMap"])
        if not isinstance(details, dict):
            raise ValueError
        if note_id not in details:
            return NoteRead(owner, None, NoteProblem.MISSING)
        card = _unwrap(_unwrap(details[note_id])["note"])
        if card is None or card == {} or card["noteId"] != note_id:
            return NoteRead(owner, None, NoteProblem.MISSING)
        if card["type"] not in ("normal", "video"):
            raise ValueError
        video = card["type"] == "video"
        images = tuple(_images(card))
        urls, duration = _video(card) if video else ((), None)
        if not (urls if video else any(images)):
            raise ValueError
        desc = _text(card.get("desc")).replace("[话题]#", "").replace("[话题]", "")
        note = NoteDetail(
            note_id,
            _text(card.get("title")),
            _text((card.get("user") or {}).get("nickname")),
            desc.replace("\t", " ").replace("\r\n", "\n").replace("\r", "\n").strip(),
            video,
            images,
            urls,
            duration,
        )
        return NoteRead(owner, note, None)
    except Exception:
        # HTML 解析器也可能因损坏标记或嵌套过深失败，不传递原文。
        return NoteRead(owner, None, NoteProblem.UNREADABLE)
