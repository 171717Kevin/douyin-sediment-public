"""Domain-only HTTPS tunnel for dedicated Chromium and Playwright traffic."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from .egress import EgressPolicy, _matches_url

logger = logging.getLogger(__name__)


def connect_host(line: bytes, policy: EgressPolicy) -> str | None:
    try:
        method, authority, version = line.decode("ascii").split()
        host, port = authority.rsplit(":", 1)
    except (UnicodeDecodeError, ValueError):
        return None
    if (
        method == "CONNECT"
        and version == "HTTP/1.1"
        and port == "443"
        and ":" not in host
        and host.isascii()
        and "/" not in host
        and "?" not in host
        and "#" not in host
        and (
            _matches_url(f"https://{host}", policy.browser_hosts)
            or host.lower() in policy.page_hosts
        )
    ):
        return host.lower()
    return None


def _requested_authority(line: bytes) -> str:
    """The host a refused request asked for; the ledger sanitises it before storing."""
    parts = line.decode("ascii", "replace").split()
    if len(parts) != 3:
        return ""
    if parts[0] == "CONNECT":
        return parts[1].rsplit(":", 1)[0]
    return parts[1]  # a plain-HTTP proxy request carries an absolute URL; ledger keeps the host


async def _copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def _tunnel(reader, writer, policy: EgressPolicy):
    upstream = None
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        line = raw.split(b"\r\n", 1)[0]
        host = connect_host(line, policy)
        if host is None:
            policy.ledger.record(_requested_authority(line), False, "tunnel")
            logger.info("Chromium tunnel rejected")
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        policy.ledger.record(host, True, "tunnel")
        logger.info("Chromium tunnel allowed: %s", host)
        remote, upstream = await asyncio.wait_for(asyncio.open_connection(host, 443), 15)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        tasks = [
            asyncio.create_task(_copy(reader, upstream)),
            asyncio.create_task(_copy(remote, writer)),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, EOFError, asyncio.LimitOverrunError):
        pass
    finally:
        for stream in (writer, upstream):
            if stream is not None:
                stream.close()
                with suppress(OSError):
                    await stream.wait_closed()


@asynccontextmanager
async def browser_network(policy: EgressPolicy):
    handlers = set()

    def accept(reader, writer):
        task = asyncio.create_task(_tunnel(reader, writer, policy))
        handlers.add(task)
        task.add_done_callback(handlers.discard)

    server = await asyncio.start_server(accept, "127.0.0.1", 0, limit=8192)
    async with server:
        try:
            yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        finally:
            server.close()
            for task in handlers:
                task.cancel()
            await asyncio.gather(*handlers, return_exceptions=True)
            policy.ledger.flush()


def proxy_options(endpoint: str) -> dict:
    return {
        "args": [
            "--proxy-bypass-list=<-loopback>",
            "--disable-quic",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ],
        "proxy": {"server": endpoint, "bypass": "<-loopback>"},
    }
