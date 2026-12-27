import json

import pytest

from douyin_wiki.adapters import xiaohongshu_note as parser

ID = "a" * 24
OWNER = "b" * 24
IMAGE = "http://sns-web-i10.rednotecdn.com/a?sig=SYNTHETIC_SIG"
CARD = {
    "noteId": ID,
    "title": "标题",
    "desc": "  #PPT[话题]#\r\n\t原文\r尾  ",
    "user": {"nickname": "作者"},
    "type": "normal",
    "imageList": [
        {
            "urlDefault": IMAGE,
            "urlPre": "pre",
            "livePhoto": True,
            "infoList": [{"url": "other"}, {"imageScene": "WB_DFT", "url": "best"}, {"url": IMAGE}],
        }
    ],
}


def html(card=CARD, owner=OWNER, guest=False):
    state = {
        "user": {
            "_value": {
                "userInfo": {"_value": {"userId": {"_value": owner}, "guest": {"_value": guest}}}
            }
        },
        "note": {"_value": {"noteDetailMap": {"_value": {ID: {"note": card}}}}},
    }
    return f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"


def test_detail():
    assert parser.note_url(ID, "SYNTHETIC_TOKEN +") == (
        f"https://www.rednote.com/explore/{ID}?xsec_token=SYNTHETIC_TOKEN+%2B&xsec_source=pc_collect"
    )
    result = parser.read_note(html(), ID)
    assert result.owner == OWNER and result.problem is None
    note = result.note
    assert (note.title, note.author, note.body) == ("标题", "作者", "#PPT\n 原文\n尾")
    assert note.images[0][:2] == (IMAGE, "best")
    assert sorted(note.images[0][2:]) == ["other", "pre"]
    assert "SYNTHETIC_SIG" not in repr(result)
    assert parser.read_note(html(guest=True), ID).owner is None


def test_video():
    video = {
        "media": {
            "video": {"duration": 9},
            "stream": {
                "new": [{"masterUrl": "last"}, {"masterUrl": "big", "size": 5}],
                "other": [
                    {
                        "backupUrls": ["big", "backup"],
                        "masterUrl": "first",
                        "size": 2,
                        "duration": 2500,
                    }
                ],
            },
        }
    }
    card = CARD | {"type": "video", "video": video}
    note = parser.read_note(html(card), ID).note
    assert note.videos == ("first", "big", "backup", "last")
    assert note.duration_seconds == 3 and note.images[0][0] == IMAGE
    del video["media"]["stream"]["other"][0]["duration"]
    assert parser.read_note(html(card), ID).note.duration_seconds == 9


@pytest.mark.parametrize(
    "source",
    [
        "",
        "<script>window.__INITIAL_STATE__={invalid}</script>",
        '<script>window.__INITIAL_STATE__={"x":' + "[" * 2000 + "]" * 2000 + "}</script>",
        html(CARD | {"type": "other"}),
        html(CARD | {"imageList": [{}]}),
        html(CARD | {"type": "video"}),
        html().replace('"user":', '"other":', 1),
    ],
)
def test_unreadable(source):
    assert parser.read_note(source, ID).problem is parser.NoteProblem.UNREADABLE


@pytest.mark.parametrize("card", [{}, None, CARD | {"noteId": "c" * 24}])
def test_missing(card):
    assert parser.read_note(html(card), ID).problem is parser.NoteProblem.MISSING
