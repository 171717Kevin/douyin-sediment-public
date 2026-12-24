"""Real Chromium, no HTTP routing: the loopback proxy alone must refuse other hosts."""

import pytest

from douyin_wiki.adapters import egress
from douyin_wiki.adapters.egress import DOUYIN_EGRESS, HostLedger, install_browser_guard
from douyin_wiki.adapters.egress_proxy import browser_network, proxy_options


@pytest.mark.local_browser_profile
@pytest.mark.parametrize(
    "url",
    [
        "https://tracker.invalid/pixel.gif",
        "https://127.0.0.1/admin",
        "http://www.douyin.com/plain-http",
        "https://www.douyin.com:8443/odd-port",
    ],
)
async def test_unrouted_chromium_cannot_reach_other_hosts(tmp_path, monkeypatch, url):
    from playwright.async_api import Error, async_playwright

    ledger = HostLedger()
    monkeypatch.setattr(egress, "ledger", ledger)
    async with async_playwright() as playwright, browser_network(DOUYIN_EGRESS) as endpoint:
        context = await playwright.chromium.launch_persistent_context(
            str(tmp_path / "profile"), headless=True, service_workers="block",
            **proxy_options(endpoint),
        )
        try:
            await install_browser_guard(context, DOUYIN_EGRESS)
            page = await context.new_page()
            try:
                response = await page.goto(url, timeout=15_000)
            except Error:
                response = None  # tunnel refused: Chromium reports a connection error
            # Plain HTTP reaches the proxy as "GET http://..." and gets the proxy's own 403;
            # nothing is forwarded upstream in either case.
            assert response is None or response.status == 403
        finally:
            await context.close()
    assert ledger.snapshot(), "the refusal must be recorded"
    if url.startswith("http://"):
        assert ledger.snapshot()["www.douyin.com"]["denied"] >= 1
    assert all(entry["allowed"] == 0 for entry in ledger.snapshot().values())
