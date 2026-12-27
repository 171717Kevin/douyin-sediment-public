"""匿名下载小红书笔记的临时媒体。"""

import asyncio
import logging
import os
import random
from pathlib import Path

import httpx

from ..errors import ExternalToolError
from .egress import XIAOHONGSHU_EGRESS, media_response

_LOG = logging.getLogger(__name__)
IMAGE_BYTES = 30 * 1024**2
TOTAL_BYTES = 200 * 1024**2
VIDEO_BYTES = 2 * 1024**3
_EXTENSIONS = {"image/webp": "webp", "image/jpeg": "jpg", "image/png": "png", "image/avif": "avif"}


class _TooLarge(ExternalToolError):
    pass


class _Refused(ExternalToolError):
    """服务器拒绝访问，换备用地址等于继续试探。"""


class _Download:
    def __init__(self, directory, sleep):
        self.directory = directory
        self.sleep = sleep
        self.started = False
        self.total = 0

    async def fetch(self, urls, index=None):
        for url in urls:
            if self.started:
                await self.sleep(random.uniform(0.5, 1.5))
            self.started = True
            if url.startswith("http://"):
                url = "https://" + url[7:]
            try:
                return await self._attempt(url, index)
            except (_TooLarge, _Refused):
                raise
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, ExternalToolError):
                _LOG.warning("小红书媒体候选下载失败")
                continue
        raise ExternalToolError("小红书媒体下载失败")

    async def _attempt(self, url, index):
        created = None
        try:
            async with media_response(url, XIAOHONGSHU_EGRESS, headers={}) as response:
                if response.status_code in (401, 403, 406):
                    raise _Refused("媒体服务器拒绝访问", details={"refused": True})
                if response.status_code != 200:
                    raise ExternalToolError("媒体响应状态异常")
                mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                if index is None:
                    if not (mime.startswith("video/") or mime == "application/octet-stream"):
                        raise ExternalToolError("视频类型异常")
                    path = self.directory / "视频.mp4"
                    limit = VIDEO_BYTES
                else:
                    if mime not in _EXTENSIONS:
                        raise ExternalToolError("图片类型异常")
                    path = self.directory / f"图{index:02d}.{_EXTENSIONS[mime]}"
                    limit = min(IMAGE_BYTES, TOTAL_BYTES - self.total)
                size = 0
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                created = path
                with os.fdopen(fd, "wb") as handle:
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > limit:
                            raise _TooLarge("小红书媒体超过大小限制")
                        handle.write(chunk)
                if not size:
                    raise ExternalToolError("媒体内容为空")
            self.total += size
            return path
        except BaseException:
            if created is not None:
                created.unlink(missing_ok=True)
            raise


async def download_images(images, directory: Path, *, sleep=asyncio.sleep) -> list[Path]:
    if len(images) > 50:
        raise ExternalToolError("小红书图片数量超过限制")
    batch = _Download(directory, sleep)
    paths = []
    try:
        for index, urls in enumerate(images, 1):
            paths.append(await batch.fetch(urls, index))
        return paths
    except BaseException:
        for path in paths:
            path.unlink(missing_ok=True)
        raise


async def download_video(urls, directory: Path, *, sleep=asyncio.sleep) -> Path:
    return await _Download(directory, sleep).fetch(urls)
