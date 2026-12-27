import os
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from douyin_wiki import xhs_profile
from douyin_wiki.adapters import xiaohongshu_browser as browser

URL = "https://www.rednote.com/explore"
COLLECT = "/api/sns/web/v2/note/collect/page"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    events = []
    listeners = {}
    page = Mock()
    page.main_frame.page = page
    page.main_frame.url = URL
    page_listeners = {}
    page.on.side_effect = lambda key, handler: page_listeners.update({key: handler})
    page.evaluate = AsyncMock(
        return_value=dict(
            final_url=URL,
            initial_state=None,
            login_button_visible=True,
            active_tab=None,
            active_subtab=None,
            verification_visible=False,
            login_modal_visible=False,
        )
    )
    page.mouse.wheel = AsyncMock()
    context = Mock(pages=[])
    context.on.side_effect = lambda key, handler: listeners.update({key: handler})

    async def new_page():
        return page

    async def goto(url, **kwargs):
        assert {"request", "response", "framenavigated"} <= listeners.keys()
        page.main_frame.url = url
        events.append("goto")
        listeners["framenavigated"](page.main_frame)

    page.goto = goto
    context.new_page = new_page
    context.close = AsyncMock(side_effect=lambda: events.append("closed"))
    launch = AsyncMock(return_value=context)
    policy = replace(browser.XIAOHONGSHU_EGRESS, api_hosts=frozenset({"api.invalid"}))
    monkeypatch.setattr(browser, "XIAOHONGSHU_EGRESS", policy)

    flush = Mock()
    monkeypatch.setattr(policy.ledger, "flush", flush)
    network_exit = AsyncMock()
    driver_exit = AsyncMock()

    @asynccontextmanager
    async def network(selected):
        assert selected is policy
        try:
            yield "http://proxy.invalid"
        finally:
            await network_exit()
            selected.ledger.flush()
            events.append("released")

    @asynccontextmanager
    async def playwright():
        try:
            yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
        finally:
            await driver_exit()

    guard = AsyncMock(side_effect=lambda *_: events.append("guard"))
    monkeypatch.setattr(browser, "browser_network", network)
    monkeypatch.setattr(browser, "async_playwright", playwright)
    monkeypatch.setattr(browser, "install_browser_guard", guard)
    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", str(tmp_path / "protected"))
    (tmp_path / "protected").mkdir()
    config = SimpleNamespace(vault_path=tmp_path / "vault", browser_profile_dir=tmp_path / "dy")
    config.vault_path.mkdir()
    path = Path(os.environ["DOUYIN_SEDIMENT_XHS_PROFILE"])
    xhs_profile.prepare_profile(path)
    return SimpleNamespace(
        open=lambda: browser.open_browser(config, tmp_path / "state", headless=True),
        path=path,
        network_exit=network_exit,
        driver_exit=driver_exit,
        flush=flush,
        events=events,
        launch=launch,
        guard=guard,
        context=context,
        listeners=listeners,
        page=page,
    )


