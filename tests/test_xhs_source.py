from datetime import datetime

import pytest
import yaml

from douyin_wiki import source_writer

ID = "a" * 24


def render(**kwargs):
    from douyin_wiki.xhs_source import render_xhs_source

    args = dict(
        note_id=ID,
        title="标题",
        author="作者",
        captured=datetime(2026, 1, 1),
        duration_seconds=None,
        is_video=False,
        summary="总结",
        body="",
        excerpts=[],
    )
    return render_xhs_source(**(args | kwargs))


def test_video():
    source = render(
        is_video=True, transcript="甲\n\n乙", body="甲乙丙", excerpts=[(62, "甲乙"), (0, "丙")]
    )
    assert isinstance(source, source_writer.SourceNote)
    md = source.markdown
    assert f'video_id: "{ID}"' in md
    meta = yaml.safe_load(md.split("---")[1])
    assert meta["source"] == f"https://www.xiaohongshu.com/explore/{ID}"
    assert meta["status"] == "待归类" and meta["duration"] == "" and "时长" not in md
    assert "- [01:02] 甲乙\n- （正文）丙" in md
    assert "## 图片文字" not in md
    assert render(is_video=True).review_reason == "无可核对的口播内容"
    assert "时长：01:02" in render(is_video=True, duration_seconds=62).markdown


def test_pages():
    from douyin_wiki.xhs_source import ImagePage

    pages = (ImagePage(1, 2, "甲#", True), ImagePage(2, 2, "", False))
    md = render(pages=pages, excerpts=[(0, "甲#")], duration_seconds=12).markdown
    assert "时长" not in md and "逐字稿" not in md
    assert r"- 甲\#" in md and "### 第 1 张 / 共 2 张" in md
    assert "（识别把握低，待复核）\n甲\\#" in md
    assert "（没有识别出文字，待复核）" in md
    assert render().review_reason == "图片没有识别出文字，也没有正文"
    assert not render(body="正文").review_reason
    with pytest.raises(ValueError):
        render(pages=pages, excerpts=[(0, "改写")])


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(note_id=ID + "\n"),
        dict(topics=("主题",), candidate_topic="候选"),
        dict(takeaways=("要点",) * 8),
        dict(candidate_topic="[[主题]]"),
        dict(topics=("#",)),
    ],
)
def test_invalid(kwargs):
    with pytest.raises(ValueError):
        render(**kwargs)


def test_literal():
    from douyin_wiki.xhs_source import literal_markdown

    raw = "  ## 我的备注\n---\n===\n >\n![](http://example.invalid) ![[图]] [[页]] <iframe> #标签"
    raw += "\n- [ ] 任务\n```\n%% == ~~ ^块\n|表|\n\x00* $ \\"
    escaped = literal_markdown(raw)
    assert escaped == (
        r"""\#\# 我的备注
\---
\=\=\=
\>
!\[\](http://example.invalid) !\[\[图\]\] \[\[页\]\] \<iframe> \#标签
- \[ \] 任务
\`\`\`
\%\% \=\= \~\~ \^块
\|表\|
\* \$ """
        + "\\\\"
    )
    md = render(
        title="#标题",
        author="#作者",
        summary="#总结",
        body=raw,
        takeaways=("#要点",),
        actions=("#行动",),
    ).markdown
    assert md.count("## 我的备注") == 1 and escaped in md
    for word in ["标题", "作者", "总结", "要点", "行动"]:
        assert "\\#" + word in md


@pytest.mark.parametrize("line", ["-", "--", "-- "])
def test_dashes_do_not_turn_previous_line_into_heading(line):
    from douyin_wiki.xhs_source import literal_markdown

    assert literal_markdown(f"甲\n{line}") == f"甲\n\\{line}"


@pytest.mark.parametrize(
    "raw,safe",
    [("甲\n=", "甲\n\\="), ("___", r"\_\_\_"), ("__b__", r"\_\_b\_\_"), ("|-|", r"\|-\|")],
)
def test_structure_marks_stay_literal(raw, safe):
    from douyin_wiki.xhs_source import literal_markdown

    assert literal_markdown(raw) == safe


def test_author_property_is_not_a_link():
    md = render(author="[[页面]]").markdown
    assert yaml.safe_load(md.split("---")[1])["author"] == ["［［页面］］"]
