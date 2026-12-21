import asyncio

import pytest

from douyin_wiki.adapters.egress import DOUYIN_EGRESS
from douyin_wiki.adapters.egress_proxy import browser_network, connect_host


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (b"CONNECT www.douyin.com:443 HTTP/1.1", "www.douyin.com"),
        (b"CONNECT external.invalid:443 HTTP/1.1", None),
        (b"CONNECT www.douyin.com:80 HTTP/1.1", None),
        (b"CONNECT localhost:443 HTTP/1.1", None),
        (b"GET http://www.douyin.com/ HTTP/1.1", None),
    ],
)
def test_connect_allows_only_approved_https_hosts(line, expected):
    assert connect_host(line, DOUYIN_EGRESS) == expected


@pytest.mark.asyncio
async def test_proxy_refuses_unapproved_host_without_opening_upstream(monkeypatch):
    async with browser_network(DOUYIN_EGRESS) as endpoint:
        port = int(endpoint.rsplit(":", 1)[1])
        dial = asyncio.open_connection

        async def guarded(host, port):
            assert host == "127.0.0.1", "proxy attempted an unapproved upstream connection"
            return await dial(host, port)

        monkeypatch.setattr(asyncio, "open_connection", guarded)
        reader, writer = await dial("127.0.0.1", port)
        try:
            writer.write(b"CONNECT external.invalid:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            assert (await reader.readline()).startswith(b"HTTP/1.1 403 ")
        finally:
            writer.close()
            await writer.wait_closed()


APPROVED_PAGE_HOSTS = [
    "lf-douyin-pc-web.douyinstatic.com",
    "lf-douyin-pc-web-back.douyinstatic.com",
    "sf1-cdn-tos.douyinstatic.com",
    "lf3-cdn-tos.bytegoofy.com",
    "lf-cdn-tos.bytescm.com",
    "lf-c-flwb.bytetos.com",
    "lf-headquarters-speed.yhgfb-cn-static.com",
    "lf-security.bytegoofy.com",
    "lf-security-backup.bytegoofy.com",
    "lf-rc1.yhgfb-cn-static.com",  # profile page code
    "lf-rc2.yhgfb-cn-static.com",
]


@pytest.mark.parametrize("host", APPROVED_PAGE_HOSTS)
def test_proxy_allows_each_approved_page_host_exactly(host):
    assert connect_host(f"CONNECT {host}:443 HTTP/1.1".encode(), DOUYIN_EGRESS) == host
    assert connect_host(f"CONNECT {host.upper()}:443 HTTP/1.1".encode(), DOUYIN_EGRESS) == host
    assert connect_host(f"CONNECT {host}:80 HTTP/1.1".encode(), DOUYIN_EGRESS) is None


@pytest.mark.parametrize(
    "host",
    [
        "evil.lf-security.bytegoofy.com",  # exact names only, no subdomains
        "bytegoofy.com",
        "lf6-cdn-tos.bytegoofy.com",
        "douyinstatic.com",
        "mon.zijieapi.com",  # telemetry stays refused (not needed by any page)
        "lf-static.applogcdn.com",
        "lf3-short.ibytedapm.com",
        "privacy.zijieapi.com",
        "accounts.google.com",
        "lf-rc3.yhgfb-cn-static.com",
        "lf-ucenter-web.yhgfb-cn-static.com",
    ],
)
def test_proxy_refuses_unapproved_page_hosts(host):
    assert connect_host(f"CONNECT {host}:443 HTTP/1.1".encode(), DOUYIN_EGRESS) is None


@pytest.mark.parametrize("host", APPROVED_PAGE_HOSTS)
def test_page_hosts_are_not_valid_for_media_or_image_downloads(host):
    from douyin_wiki.adapters.egress import permitted_url

    assert permitted_url(f"https://{host}/x.mp4", DOUYIN_EGRESS) is False
