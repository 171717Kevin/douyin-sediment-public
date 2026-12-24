"""The egress ledger keeps hostnames and counts only, so a run can be reviewed by hand."""

import asyncio
import json
import stat

import pytest

from douyin_wiki.adapters.egress import DOUYIN_EGRESS, HostLedger
from douyin_wiki.adapters.egress_proxy import browser_network


def test_ledger_counts_allowed_and_denied_per_host():
    ledger = HostLedger()
    ledger.record("WWW.Douyin.com", True)
    ledger.record("www.douyin.com", True)
    ledger.record("tracker.example", False)
    assert ledger.snapshot() == {
        "www.douyin.com": {"allowed": 2, "denied": 0},
        "tracker.example": {"allowed": 0, "denied": 1},
    }


@pytest.mark.parametrize(
    "raw",
    [
        "https://tracker.example/path?token=SECRET&sig=abc",
        "https://user:pass@tracker.example:8443/x#frag",
        "tracker.example:8443",
    ],
)
def test_ledger_keeps_only_the_hostname(raw):
    ledger = HostLedger()
    ledger.record(raw, False)
    assert list(ledger.snapshot()) == ["tracker.example"]
    assert "SECRET" not in json.dumps(ledger.snapshot())


@pytest.mark.parametrize("raw", ["", "bad host", "x" * 300 + ".example", "a\nb.example", "\\evil"])
def test_ledger_never_records_odd_text_verbatim(raw):
    ledger = HostLedger()
    ledger.record(raw, False)
    assert list(ledger.snapshot()) == ["<无效主机名>"]


def test_ledger_persists_privately_and_accumulates_across_runs(tmp_path):
    path = tmp_path / "state" / "egress-hosts.json"
    first = HostLedger()
    first.use(path)
    first.record("www.douyin.com", True)
    first.record("tracker.example", False)
    first.flush()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    second = HostLedger()
    second.use(path)
    second.record("tracker.example", False)
    second.flush()
    saved = json.loads(path.read_text())["hosts"]
    assert saved["tracker.example"] == {"browser": {"allowed": 0, "denied": 2}}
    assert saved["www.douyin.com"] == {"browser": {"allowed": 1, "denied": 0}}


def test_ledger_ignores_a_corrupt_file(tmp_path):
    path = tmp_path / "egress-hosts.json"
    path.write_text("not json")
    ledger = HostLedger()
    ledger.use(path)
    ledger.record("www.douyin.com", True)
    ledger.flush()
    assert json.loads(path.read_text())["hosts"]["www.douyin.com"]["browser"]["allowed"] == 1


async def test_proxy_records_refused_connect_hostname(monkeypatch):
    from douyin_wiki.adapters import egress

    ledger = HostLedger()
    monkeypatch.setattr(egress, "ledger", ledger)
    async with browser_network(DOUYIN_EGRESS) as endpoint:
        port = int(endpoint.rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"CONNECT external.invalid:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            assert (await reader.readline()).startswith(b"HTTP/1.1 403 ")
        finally:
            writer.close()
            await writer.wait_closed()
    assert ledger.snapshot() == {"external.invalid": {"allowed": 0, "denied": 1}}


async def test_media_redirect_refusal_is_recorded(monkeypatch):
    import httpx

    from douyin_wiki.adapters import egress
    from douyin_wiki.errors import ExternalToolError

    ledger = HostLedger()
    monkeypatch.setattr(egress, "ledger", ledger)
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    302, headers={"location": "https://evil.invalid/x?sig=SECRET"}
                )
            ),
            **kw,
        ),
    )
    with pytest.raises(ExternalToolError):
        async with egress.media_response("https://www.douyin.com/start", DOUYIN_EGRESS, headers={}):
            pass
    assert ledger.snapshot()["evil.invalid"] == {"allowed": 0, "denied": 1}


def test_runtime_points_the_ledger_at_the_state_directory(tmp_path):
    from douyin_wiki import sediment_mcp
    from douyin_wiki.adapters import egress

    vault = tmp_path / "test-vault"
    vault.mkdir()
    sediment_mcp.Runtime(vault, tmp_path / "state")
    assert egress.ledger.path == tmp_path / "state" / "egress-hosts.json"
    egress.ledger.path = None


def test_every_decision_is_on_disk_without_an_explicit_flush(tmp_path):
    path = tmp_path / "egress-hosts.json"
    ledger = HostLedger()
    ledger.use(path)
    for _ in range(3):
        ledger.record("p3.douyinpic.com", True, "image")
    assert json.loads(path.read_text())["hosts"]["p3.douyinpic.com"] == {
        "image": {"allowed": 3, "denied": 0}
    }


def test_threads_do_not_lose_counts(tmp_path):
    import threading

    path = tmp_path / "egress-hosts.json"
    ledger = HostLedger()
    ledger.use(path)

    def worker():
        for _ in range(50):
            ledger.record("p3.douyinpic.com", True, "image")

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert ledger.snapshot()["p3.douyinpic.com"]["allowed"] == 200
    saved = json.loads(path.read_text())["hosts"]["p3.douyinpic.com"]["image"]
    assert saved["allowed"] == 200


def test_two_processes_writing_the_same_file_add_up(tmp_path):
    path = tmp_path / "egress-hosts.json"
    mcp, login = HostLedger(), HostLedger()
    mcp.use(path)
    login.use(path)
    mcp.record("www.douyin.com", True, "tunnel")
    login.record("www.douyin.com", True, "tunnel")
    login.record("sso.douyin.com", True, "tunnel")
    saved = json.loads(path.read_text())["hosts"]
    assert saved["www.douyin.com"]["tunnel"]["allowed"] == 2
    assert saved["sso.douyin.com"]["tunnel"]["allowed"] == 1


async def test_allowed_direct_media_is_recorded_under_its_layer(monkeypatch):
    import httpx

    from douyin_wiki.adapters import egress

    ledger = HostLedger()
    monkeypatch.setattr(egress, "ledger", ledger)
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"v")),
            **kw,
        ),
    )
    async with egress.media_response(
        "https://v3.douyinvod.com/v.mp4?sig=SECRET", DOUYIN_EGRESS, headers={}
    ):
        pass
    assert ledger.snapshot_by_layer() == {
        "v3.douyinvod.com": {"media": {"allowed": 1, "denied": 0}}
    }
