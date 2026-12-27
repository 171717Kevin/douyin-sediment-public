from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from douyin_wiki.adapters import xiaohongshu_media as media
from douyin_wiki.errors import CollectionPausedError, ExternalToolError

URL = "http://sns-web-i1.rednotecdn.com/a?sig=SYNTHETIC_SIG"


@pytest.fixture
def calls(monkeypatch):
    seen = []

    @asynccontextmanager
    async def response(url, policy, *, headers):
        assert url.startswith("https://") and not headers and policy.key == "xiaohongshu"
        seen.append(url)
        kind = url.split("#")[-1]
        if kind == "pause":
            raise CollectionPausedError("captcha")
        if kind == "error":
            raise httpx.ReadError(url)
        yield httpx.Response(
            206 if kind == "partial" else 200,
            content=b"data",
            headers={
                "content-type": "image/png" if kind == "partial" else kind,
                "content-length": "1",
            },
        )

    monkeypatch.setattr(media, "media_response", response)
    return seen


async def test_images(calls, tmp_path):
    sleep = AsyncMock()
    paths = await media.download_images(
        [
            [URL + "#image/gif", URL + "#partial", URL + "#image/jpeg"],
            [URL + "#error", URL + "#image/webp"],
        ],
        tmp_path,
        sleep=sleep,
    )
    assert [p.name for p in paths] == ["图01.jpg", "图02.webp"]
    assert all(p.read_bytes() == b"data" and p.stat().st_mode & 0o777 == 0o600 for p in paths)
    assert len(calls) == 5 and sleep.await_count == 4
    assert all(0.5 <= call.args[0] <= 1.5 for call in sleep.await_args_list)


async def test_video(calls, tmp_path, caplog):
    with pytest.raises(CollectionPausedError):
        await media.download_video([URL + "#pause", URL + "#video/mp4"], tmp_path)
    assert len(calls) == 1
    with pytest.raises(ExternalToolError) as exc:
        await media.download_video([URL + "#error"], tmp_path)
    assert "SYNTHETIC" not in repr(exc.value) + caplog.text
    path = await media.download_video([URL + "#application/octet-stream"], tmp_path)
    assert path.read_bytes() == b"data"


@pytest.mark.parametrize("limit", ["IMAGE_BYTES", "TOTAL_BYTES", "VIDEO_BYTES", "count"])
async def test_limits(calls, monkeypatch, tmp_path, limit):
    urls = [URL + "#image/png"]
    if limit != "count":
        monkeypatch.setattr(media, limit, 6 if limit == "TOTAL_BYTES" else 3)
    with pytest.raises(ExternalToolError):
        if limit == "VIDEO_BYTES":
            await media.download_video([URL + "#video/mp4"], tmp_path)
        else:
            await media.download_images(
                [urls] * (51 if limit == "count" else 2), tmp_path, sleep=AsyncMock()
            )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("status", [401, 403, 406])
async def test_refused_media_does_not_try_other_addresses(monkeypatch, tmp_path, status):
    seen = []

    @asynccontextmanager
    async def response(url, policy, *, headers):
        seen.append(url)
        yield httpx.Response(status)

    monkeypatch.setattr(media, "media_response", response)
    with pytest.raises(ExternalToolError) as exc:
        await media.download_images([[URL, URL + "2"], [URL + "3"]], tmp_path, sleep=AsyncMock())
    assert len(seen) == 1 and exc.value.details["refused"] is True
