import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from douyin_wiki.adapters import egress
from douyin_wiki.adapters.egress_proxy import _tunnel, connect_host
from douyin_wiki.errors import ExternalToolError
from douyin_wiki.sediment_platforms import DOUYIN, XIAOHONGSHU


def test_hosts():
    dy = DOUYIN.egress
    assert dy is egress.DOUYIN_EGRESS
    assert (
        dy.browser_hosts
        == dy.media_hosts
        == egress.HOSTS
        == (
            "douyin.com",
            "iesdouyin.com",
            "douyinpic.com",
            "byteimg.com",
            "pstatp.com",
            "douyinvod.com",
        )
    )
    assert (
        dy.page_hosts
        == egress.PAGE_HOSTS
        == {
            "lf-douyin-pc-web.douyinstatic.com",
            "lf-douyin-pc-web-back.douyinstatic.com",
            "sf1-cdn-tos.douyinstatic.com",
            "lf3-cdn-tos.bytegoofy.com",
            "lf-cdn-tos.bytescm.com",
            "lf-c-flwb.bytetos.com",
            "lf-headquarters-speed.yhgfb-cn-static.com",
            "lf-security.bytegoofy.com",
            "lf-security-backup.bytegoofy.com",
            "lf-rc1.yhgfb-cn-static.com",
            "lf-rc2.yhgfb-cn-static.com",
        }
    )
    xhs = XIAOHONGSHU.egress
    assert xhs is egress.XIAOHONGSHU_EGRESS
    assert xhs.page_hosts == {
        "www.rednote.com",
        "fe-platform-s10.rednotecdn.com",
        "webapi.rednote.com",
        "as.rednote.com",
    }
    assert xhs.api_hosts == {"webapi.rednote.com"}
    assert not any((xhs.browser_hosts, xhs.media_hosts))
    assert xhs.ledger is not dy.ledger


def connect(host, policy):
    return connect_host(f"CONNECT {host}:443 HTTP/1.1".encode(), policy)


@pytest.mark.parametrize(
    "host",
    [
        "www.rednote.com",
        "fe-platform-s10.rednotecdn.com",
        "webapi.rednote.com",
        "as.rednote.com",
    ],
)
def test_xiaohongshu_browser_allows_only_exact_page_hosts(host):
    policy = XIAOHONGSHU.egress
    assert connect(host, policy) == host
    assert connect(host, DOUYIN.egress) is None
    assert not egress._matches_url(f"https://{host}/", policy.media_hosts)


@pytest.mark.parametrize(
    "host",
    [
        "rednote.com",
        "a.as.rednote.com",
        "a.www.rednote.com",
        "a.webapi.rednote.com",
        "t2.rnote.com",
        "rednotecdn.com",
        "fe-s10.rednotecdn.com",
        "a.fe-platform-s10.rednotecdn.com",
        "www.rednote.com.example.invalid",
        "www.xiaohongshu.com",
        "www.douyin.com",
        "example.invalid",
    ],
)
async def test_denied(host, monkeypatch):
    monkeypatch.setattr(egress, "ledger", egress.HostLedger())
    policy = replace(XIAOHONGSHU.egress, _ledger=egress.HostLedger())
    url = f"https://{host}/"
    assert connect(host, policy) is None
    assert not policy.ledger.snapshot()
    await tunnel(host, policy)
    assert not egress.permitted_url(url, policy)
    with pytest.raises(ExternalToolError):
        async with egress.media_response(url, policy, headers={}):
            pytest.fail()
    assert policy.ledger.snapshot()[host]["denied"] == 3
    assert not egress.ledger.snapshot()


async def test_separate(tmp_path, monkeypatch):
    monkeypatch.setattr(egress, "ledger", egress.HostLedger())
    dy = DOUYIN.egress
    host = "www.xiaohongshu.com"
    xhs = replace(XIAOHONGSHU.egress, _ledger=egress.HostLedger(), page_hosts=frozenset({host}))
    assert connect(host, xhs) == host
    assert not egress.permitted_url("https://" + host, xhs)
    xhs = replace(xhs, _ledger=egress.HostLedger())
    dy.ledger.use(tmp_path / "egress-hosts.json")
    xhs.ledger.use(tmp_path / "xiaohongshu/egress-hosts-xiaohongshu.json")
    assert connect("www.douyin.com", xhs) is None
    assert connect(host, dy) is None
    await tunnel("www.douyin.com", xhs)
    await tunnel(host, dy)
    for policy, name in [(xhs, "www.douyin.com"), (dy, host)]:
        policy.ledger.flush()
        assert set(json.loads(policy.ledger.path.read_text())["hosts"]) == {name}
    assert xhs.ledger.path.stat().st_mode & 0o777 == 0o600
    assert xhs.ledger.path.parent.stat().st_mode & 0o777 == 0o700


async def tunnel(host, policy):
    reader = AsyncMock()
    reader.readuntil.return_value = f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode()
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    await _tunnel(reader, writer, policy)


async def test_tunnel_counts(monkeypatch):
    ledger = egress.HostLedger()
    monkeypatch.setattr(egress, "ledger", ledger)
    dial = AsyncMock(side_effect=OSError)
    monkeypatch.setattr(asyncio, "open_connection", dial)
    for host in ("www.douyin.com", "example.invalid"):
        connect(host, DOUYIN.egress)
        await tunnel(host, DOUYIN.egress)
    dial.assert_awaited_once_with("www.douyin.com", 443)
    assert ledger.snapshot_by_layer() == {
        "www.douyin.com": {"tunnel": {"allowed": 1, "denied": 0}},
        "example.invalid": {"tunnel": {"allowed": 0, "denied": 1}},
    }


async def test_douyin_preflight_websocket_and_redirect_counts(monkeypatch):
    ledger = egress.HostLedger()
    monkeypatch.setattr(egress, "ledger", ledger)
    url = "https://www.douyin.com/start"
    assert egress.permitted_url(url, DOUYIN.egress)
    assert not egress.permitted_url("https://example.invalid", DOUYIN.egress)
    context = AsyncMock()
    await egress.install_browser_guard(context, DOUYIN.egress)
    socket = AsyncMock(url="wss://example.invalid")
    await context.route_web_socket.await_args.args[1](socket)
    socket.close.assert_awaited_once()
    assert ledger.snapshot_by_layer() == {}

    def reply(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://v.douyinvod.com/end"})
        return httpx.Response(200)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reply), **kw)
    )
    async with egress.media_response(url, DOUYIN.egress, headers={}) as response:
        assert response.status_code == 200
    assert ledger.snapshot_by_layer() == {
        host: {"media": {"allowed": 1, "denied": 0}}
        for host in ("www.douyin.com", "v.douyinvod.com")
    }


@pytest.mark.parametrize("host", ["sns-web-i123.rednotecdn.com", "sns-v8.rednotecdn.com"])
def test_media_only(host):
    policy = XIAOHONGSHU.egress
    assert connect(host, policy) is None
    assert egress.permitted_url(f"https://{host}/", policy)
    for url in (
        f"https://{host}.example.invalid", f"https://a.{host}", f"https://{host}:443",
        f"https://{host}:80", f"https://user@{host}", f"http://{host}", f"https://{host}.",
        "https://sns-v1234.rednotecdn.com", "https://sns-web-i.rednotecdn.com",
    ):
        assert not egress.permitted_url(url, policy)


@pytest.mark.parametrize("status", [461, 471, 429, 200, 302])
async def test_anonymous_redirect(tmp_path, monkeypatch, caplog, status):
    policy = replace(XIAOHONGSHU.egress, _ledger=egress.HostLedger())
    policy.ledger.use(tmp_path / "ledger")
    calls = []

    def reply(request):
        calls.append(request.url.path)
        assert "cookie" not in request.headers and "referer" not in request.headers
        if len(calls) == 1:
            return httpx.Response(302, headers={
                "location": "/next?sig=SYNTHETIC_SIG", "set-cookie": "id=SYNTHETIC_TOKEN"
            })
        assert len(calls) == 2
        return httpx.Response(status, headers={"location": "https://example.invalid"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)

    async def fetch():
        url = "https://sns-v8.rednotecdn.com/start?sig=SYNTHETIC_SIG"
        async with egress.media_response(url, policy, headers={}) as response:
            assert response.status_code == 200

    if status == 302:
        with pytest.raises(ExternalToolError):
            await fetch()
    elif status == 200:
        await fetch()
    else:
        with pytest.raises(egress.CollectionPausedError) as exc:
            await fetch()
        assert exc.value.reason == ("rate_limit" if status == 429 else "captcha")
    assert calls == ["/start", "/next"]
    assert "SYNTHETIC" not in caplog.text + policy.ledger.path.read_text()
