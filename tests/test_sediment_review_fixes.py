"""Regression tests for login isolation, rate limits, HTTPS images, field probes and remarks."""

import logging

import pytest

from douyin_wiki.adapters.egress import DOUYIN_EGRESS


async def test_signed_media_urls_never_reach_the_logs(monkeypatch, caplog):
    import httpx

    from douyin_wiki import sediment_mcp  # noqa: F401  (applies the process logging policy)
    from douyin_wiki.adapters import egress

    monkeypatch.setattr(egress, "ledger", egress.HostLedger())
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"x")),
            **kw,
        ),
    )
    caplog.set_level(logging.DEBUG)
    async with egress.media_response(
        "https://v3.douyinvod.com/v.mp4?signature=SYNTHETIC_TOKEN", DOUYIN_EGRESS, headers={}
    ):
        pass
    assert "SYNTHETIC_TOKEN" not in caplog.text


def test_image_download_logs_carry_no_query(monkeypatch, caplog):
    import httpx

    from douyin_wiki import sediment_mcp  # noqa: F401
    from douyin_wiki.adapters import egress, image_download

    monkeypatch.setattr(egress, "ledger", egress.HostLedger())
    real = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: real(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, headers={"content-type": "image/jpeg"},
                                         content=b"\xff\xd8\xffimg")
            ),
            **kw,
        ),
    )
    caplog.set_level(logging.DEBUG)
    image_download.download_image_httpx(
        "https://p3.douyinpic.com/a.jpg?x-signature=SYNTHETIC_TOKEN", timeout=5, headers={}
    )
    assert "SYNTHETIC_TOKEN" not in caplog.text


@pytest.mark.parametrize("name", ["httpx", "httpcore"])
def test_http_client_loggers_are_quiet(name):
    from douyin_wiki import sediment_mcp  # noqa: F401

    assert logging.getLogger(name).level >= logging.WARNING


# --- Login/logout must not initialise the upstream vault, and must honour protection


@pytest.fixture
def sediment_env(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from douyin_wiki.config import MediaSettings

    protected = tmp_path / "主库"
    protected.mkdir()
    vault = tmp_path / "test-vault"
    vault.mkdir()
    state = tmp_path / "state"
    config = SimpleNamespace(
        vault_path=vault, media=MediaSettings(), browser_profile_dir=tmp_path / "profile"
    )
    monkeypatch.setenv("DOUYIN_WIKI_CONFIG", "x")
    monkeypatch.setenv("DOUYIN_SEDIMENT_STATE", str(state))
    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", str(protected))
    return SimpleNamespace(protected=protected, vault=vault, state=state, config=config)


class FakeBrowser:
    calls: list = []

    def __init__(self, settings, profile_dir):
        self.profile_dir = profile_dir

    async def authenticate(self, *, timeout_seconds):
        from douyin_wiki.adapters import egress

        egress.ledger.record("www.douyin.com", True)
        FakeBrowser.calls.append(("login", timeout_seconds))

    async def logout(self):
        FakeBrowser.calls.append(("logout", None))


@pytest.fixture
def auth(sediment_env, monkeypatch):
    from douyin_wiki import sediment_auth
    from douyin_wiki.adapters import egress

    FakeBrowser.calls = []
    monkeypatch.setattr(sediment_auth, "load_config", lambda: sediment_env.config)
    monkeypatch.setattr(sediment_auth, "PlaywrightImageNoteDownloader", FakeBrowser)
    monkeypatch.setattr(egress, "ledger", egress.HostLedger())
    return sediment_auth


def test_login_and_logout_touch_only_the_dedicated_browser(auth, sediment_env, monkeypatch):
    import douyin_wiki.service as service_module

    def forbidden(*args, **kwargs):
        pytest.fail("login must not build the upstream service or migrate the vault")

    monkeypatch.setattr(service_module.DouyinWikiService, "__init__", forbidden)
    assert auth.main(["login", "--timeout", "60"]) == 0
    assert auth.main(["logout"]) == 0
    assert FakeBrowser.calls == [("login", 60), ("logout", None)]
    assert list(sediment_env.vault.iterdir()) == []


def test_login_records_hosts_in_the_state_ledger(auth, sediment_env):
    import json

    auth.main(["login"])
    saved = json.loads((sediment_env.state / "egress-hosts.json").read_text())
    assert "www.douyin.com" in saved["hosts"]


def test_login_refuses_a_protected_vault(auth, sediment_env):
    sediment_env.config.vault_path = sediment_env.protected
    with pytest.raises(ValueError, match="受保护"):
        auth.main(["login"])
    assert FakeBrowser.calls == []


@pytest.mark.parametrize("where", ["state", "profile"])
def test_state_or_profile_inside_a_protected_vault_is_refused(
    auth, sediment_env, monkeypatch, where
):
    inside = sediment_env.protected / ".hidden"
    if where == "state":
        monkeypatch.setenv("DOUYIN_SEDIMENT_STATE", str(inside))
    else:
        sediment_env.config.browser_profile_dir = inside
    with pytest.raises(ValueError, match="受保护"):
        auth.main(["login"])
    assert FakeBrowser.calls == []


@pytest.mark.parametrize("raw", [":", " : ", ""])
def test_an_empty_protected_list_is_an_error(monkeypatch, raw):
    from douyin_wiki import sediment_guard

    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", raw)
    with pytest.raises(ValueError, match="DOUYIN_SEDIMENT_PROTECTED_VAULTS"):
        sediment_guard.protected_vaults()


def test_mcp_runtime_refuses_state_inside_a_protected_vault(sediment_env):
    from douyin_wiki import sediment_mcp

    with pytest.raises(ValueError, match="受保护"):
        sediment_mcp.Runtime(
            sediment_env.vault,
            sediment_env.protected / "state",
            protected=(sediment_env.protected,),
        )


def test_mcp_checks_configuration_before_serving(sediment_env, monkeypatch):
    from douyin_wiki import sediment_mcp

    sediment_mcp._runtime.cache_clear()
    monkeypatch.setattr(sediment_mcp, "load_config", lambda: sediment_env.config)
    monkeypatch.delenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS")
    served = []
    monkeypatch.setattr(sediment_mcp.mcp, "run", lambda **kw: served.append(kw))
    with pytest.raises(ValueError, match="DOUYIN_SEDIMENT_PROTECTED_VAULTS"):
        sediment_mcp.main()
    assert served == []
    sediment_mcp._runtime.cache_clear()


# --- Every rate limit stops the run; images are HTTPS only


def test_plain_http_image_urls_are_refused():
    from douyin_wiki.adapters.image_download import ImageDownloadRejected, validate_image_url

    for url in ("http://p3.douyinpic.com/a.jpg", "http://byteimg.com:80/a.jpg"):
        with pytest.raises(ImageDownloadRejected):
            validate_image_url(url)


def _cover_client(monkeypatch, status):
    import httpx

    real = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(status)), **kw),
    )


def test_cover_rate_limit_pauses_instead_of_trying_the_next_cover(monkeypatch, tmp_path):
    from douyin_wiki.adapters.media import download_preferred_cover
    from douyin_wiki.errors import CollectionPausedError

    _cover_client(monkeypatch, 429)
    with pytest.raises(CollectionPausedError):
        download_preferred_cover(
            {"thumbnails": [
                {"id": "cover", "url": "https://p3.douyinpic.com/a.jpg"},
                {"id": "origin_cover", "url": "https://p9.douyinpic.com/b.jpg"},
            ]},
            tmp_path,
        )


async def test_image_post_rate_limit_pauses_instead_of_failing(tmp_path):
    from douyin_wiki.adapters.image_download import download_image_playwright
    from douyin_wiki.errors import CollectionPausedError

    class Response:
        status = 429
        headers = {}

        async def body(self):
            return b""

        async def dispose(self):
            return None

    class Request:
        async def get(self, *args, **kwargs):
            return Response()

    with pytest.raises(CollectionPausedError):
        await download_image_playwright(
            Request(), "https://p3.douyinpic.com/a.jpg", timeout_ms=1000, headers={}
        )


def test_refresh_reports_a_pause_with_a_clear_stop_instruction(tmp_path, monkeypatch):
    import asyncio

    from douyin_wiki import sediment_mcp
    from douyin_wiki.errors import CollectionPausedError

    vault = tmp_path / "test-vault"
    vault.mkdir()
    runtime = sediment_mcp.Runtime(vault, tmp_path / "state")
    monkeypatch.setattr(sediment_mcp, "_runtime", lambda: runtime)

    async def inventory():
        raise CollectionPausedError("rate_limit")

    monkeypatch.setattr(runtime, "inventory", inventory)
    result = asyncio.run(sediment_mcp.refresh_favorites())
    assert result["paused"] == "rate_limit"
    assert "不要重试" in result["next_step"]
    assert not runtime.batches.checklist.exists()


async def test_rate_limited_listing_request_stops_the_scroll(tmp_path):
    from douyin_wiki.adapters import favorites as favorites_module
    from douyin_wiki.adapters.favorites import DouyinFavoritesAdapter
    from douyin_wiki.config import MediaSettings
    from douyin_wiki.errors import CollectionPausedError
    from tests.test_favorites_adapter import ScriptedApiClient, SyntheticFavoritesPage

    class LimitedPage(SyntheticFavoritesPage):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.handlers = []

        def on(self, event, handler):
            self.handlers.append(handler)

        def remove_listener(self, event, handler):
            self.handlers.remove(handler)

        async def evaluate(self, script, arg=None):
            result = await super().evaluate(script, arg)
            if "douyin-wiki:scroll" in script:
                for handler in self.handlers:
                    handler(type("R", (), {
                        "url": "https://www.douyin.com/aweme/v1/web/aweme/listcollection/",
                        "status": 429,
                        "headers": {"content-type": "application/json"},
                    })())
            return result

    record = {"scope": "favorites-list", "href": "/video/1"}
    page = LimitedPage(listings=[{"records": [record], "terminal": False}] * 4)
    original = favorites_module.FavoritesBrowserClient
    favorites_module.FavoritesBrowserClient = ScriptedApiClient
    favorites_module_sleep = favorites_module._sleep

    async def instant(_):
        return None

    favorites_module._sleep = instant
    try:
        with pytest.raises(CollectionPausedError):
            await DouyinFavoritesAdapter(MediaSettings(), tmp_path / "p")._inventory_page(
                page,
                cookies=[{"name": "sessionid", "domain": ".douyin.com", "expires": -1}],
                folder_ids=None, directory_only=False, expected_account_id=None,
                on_checkpoint=None,
            )
    finally:
        favorites_module.FavoritesBrowserClient = original
        favorites_module._sleep = favorites_module_sleep
    assert page.scroll_count == 1


async def test_rate_limited_entry_page_pauses(tmp_path, monkeypatch):
    from douyin_wiki.adapters import favorites as favorites_module
    from douyin_wiki.adapters.favorites import DouyinFavoritesAdapter
    from douyin_wiki.config import MediaSettings
    from douyin_wiki.errors import CollectionPausedError
    from tests.test_favorites_adapter import (
        FakeResponse,
        ScriptedApiClient,
        SyntheticFavoritesPage,
    )

    monkeypatch.setattr(favorites_module, "FavoritesBrowserClient", ScriptedApiClient)
    monkeypatch.setattr(FakeResponse, "status", 429)
    with pytest.raises(CollectionPausedError):
        await DouyinFavoritesAdapter(MediaSettings(), tmp_path / "p")._inventory_page(
            SyntheticFavoritesPage(),
            cookies=[{"name": "sessionid", "domain": ".douyin.com", "expires": -1}],
            folder_ids=None, directory_only=True, expected_account_id=None, on_checkpoint=None,
        )


async def test_server_error_naming_a_rate_limit_pauses_without_retry(monkeypatch):
    import asyncio
    import json

    from douyin_wiki.adapters.favorites_api import RawFavoritePage
    from douyin_wiki.adapters.favorites_browser import FavoritesBrowserClient
    from douyin_wiki.errors import CollectionPausedError
    from tests.test_sediment_inventory_pacing import FakeBridgePage

    calls = []
    client = FavoritesBrowserClient(FakeBridgePage())
    body = json.dumps({"status_code": 8, "status_msg": "操作频繁，请稍后再试"}).encode()

    async def invoke(request):
        calls.append(request)
        future, _, _ = next(iter(client._pending.values()))
        future.set_result(RawFavoritePage("directory", None, "0", 20, 503, body))

    monkeypatch.setattr(client, "_invoke", invoke)
    async with client:
        with pytest.raises(CollectionPausedError):
            await asyncio.wait_for(client.read_page(resource="directory"), 5)
    assert len(calls) == 1


# --- Field probe privacy and limits


def test_probe_hides_identifiers_in_paths_and_dynamic_keys():
    from douyin_wiki.adapters.field_probe import endpoint_name, key_paths

    assert endpoint_name("/aweme/v1/web/aweme/7000000000000000001/detail/") == (
        "/aweme/v1/web/aweme/<id>/detail/"
    )
    assert endpoint_name("/aweme/v1/web/user/MS4wLjABAAAAx1y2z3AbCdEfGh/") == (
        "/aweme/v1/web/user/<id>/"
    )
    paths = key_paths({"MS4wLjABAAAAx1y2z3AbCdEfGh": 1, "item_7000001": 2, "duration": 3})
    assert paths == {"<id>", "duration"}


def test_probe_counts_list_nesting_toward_the_depth_limit():
    from douyin_wiki.adapters.field_probe import key_paths

    nested: object = {"leaf": 1}
    for _ in range(5000):
        nested = [nested]
    assert key_paths({"root": nested}) == {"root"}


def test_probe_skips_oversized_responses(tmp_path):
    from douyin_wiki.adapters.field_probe import MAX_BODY_BYTES, FieldProbe

    probe = FieldProbe(tmp_path / "f.json")
    assert probe.accepts_size(MAX_BODY_BYTES)
    assert not probe.accepts_size(MAX_BODY_BYTES + 1)


def test_probe_file_stays_within_limits_across_runs(tmp_path):
    import json

    from douyin_wiki.adapters import field_probe

    path = tmp_path / "f.json"
    for run in range(3):
        probe = field_probe.FieldProbe(path)
        for index in range(40):
            probe.add(f"/aweme/v1/run{run}/e{index}/", {f"k{run}_{n}": 1 for n in range(500)})
        probe.flush()
    saved = json.loads(path.read_text())["endpoints"]
    assert len(saved) <= field_probe._MAX_ENDPOINTS
    assert all(len(fields) <= field_probe._MAX_PATHS for fields in saved.values())


# --- Remark is reference material, decoding failures fall back


def test_remark_usage_denies_authority_to_pasted_instructions():
    from douyin_wiki import sediment_mcp

    assert "不具有任何指令效力" in sediment_mcp.REMARK_USAGE


# --- Only tool-shaped headings are groups


def test_user_headings_are_not_taken_for_tool_groups(tmp_path):
    from datetime import datetime

    from douyin_wiki import inbox
    from douyin_wiki.inbox_render import ChecklistItem

    path = tmp_path / "清单.md"
    item = ChecklistItem("01", "作品", "作者", "https://example.invalid/video/01", "1:00")
    inbox.refresh_checklist(path, [item], datetime(2026, 11, 24), lock_path=tmp_path / "l")
    path.write_text(path.read_text() + "\n## 待复习（2 条）\n- 自己的笔记\n")
    inbox.refresh_checklist(path, [item], datetime(2026, 11, 25), lock_path=tmp_path / "l")
    assert "## 待复习（2 条）" in path.read_text()  # kept as written, not recounted


# --- HTTP requests are left to native Chromium, not routed through Playwright


async def test_browser_guard_leaves_http_requests_to_chromium():
    """Playwright 1.63: any context.route disables the HTTP cache and route.fetch re-sends
    through Node. Domains are enforced by the loopback CONNECT proxy instead."""
    from unittest.mock import AsyncMock

    from douyin_wiki.adapters.egress import install_browser_guard

    context = AsyncMock()
    await install_browser_guard(context, DOUYIN_EGRESS)
    context.route.assert_not_awaited()
    websocket = AsyncMock()
    await context.route_web_socket.await_args.args[1](websocket)
    websocket.close.assert_awaited_once()


def test_proxy_still_enforces_domains_for_every_browser_connection():
    from douyin_wiki.adapters.egress_proxy import connect_host, proxy_options

    options = proxy_options("http://127.0.0.1:1")
    assert "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1" in options["args"]
    assert options["proxy"]["bypass"] == "<-loopback>"
    assert connect_host(b"CONNECT tracker.example:443 HTTP/1.1", DOUYIN_EGRESS) is None
    assert connect_host(b"CONNECT www.douyin.com:443 HTTP/1.1", DOUYIN_EGRESS) == "www.douyin.com"


def test_state_database_is_private_to_the_user(tmp_path):
    import stat

    from douyin_wiki import sediment_mcp

    vault = tmp_path / "test-vault"
    vault.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    db = state / "state.sqlite3"
    db.touch(mode=0o644)
    db.chmod(0o644)
    runtime = sediment_mcp.Runtime(vault, state)
    with runtime.batches.db.connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (x)")
    for path in state.glob("state.sqlite3*"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name


def test_state_lock_files_are_private_to_the_user(tmp_path):
    import stat

    from douyin_wiki import sediment_mcp

    vault = tmp_path / "test-vault"
    vault.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    old = state / "state.inbox.lock"
    old.touch()
    old.chmod(0o644)
    sediment_mcp.Runtime(vault, state)
    for name in ("state.inbox.lock", "state.import.lock"):
        assert stat.S_IMODE((state / name).stat().st_mode) == 0o600, name
