import asyncio
import gc
import logging

import pytest
from playwright.async_api import async_playwright as real_driver

from douyin_wiki import xhs_profile
from douyin_wiki.adapters import xiaohongshu_browser as browser
from tests.test_xhs_browser import setup  # noqa: F401  复用同一套假浏览器夹具


def test_real_driver_start_failure_keeps_error_and_logs(setup, monkeypatch, caplog, capfd):  # noqa: F811
    async def refuse(*args, **kwargs):
        raise OSError("SYNTHETIC_TOKEN")

    monkeypatch.setattr(browser, "async_playwright", real_driver)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(OSError):
        setup.open()
    gc.collect()
    setup.network_exit.assert_awaited_once()
    setup.launch.assert_not_called()
    output = capfd.readouterr()
    assert "SYNTHETIC_TOKEN" not in caplog.text + output.out + output.err
    with xhs_profile.profile_lock(setup.path, blocking=False):
        pass
