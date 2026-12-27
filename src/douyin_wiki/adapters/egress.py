"""Restrict network requests to the reviewed host families for each platform."""

import fcntl
import json
import logging
import os
import re
import tempfile
import threading
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from ..errors import CollectionPausedError, ExternalToolError

HOSTS = (
    "douyin.com", "iesdouyin.com", "douyinpic.com", "byteimg.com", "pstatp.com", "douyinvod.com",
)
# Exact hostnames (no subdomains) the dedicated browser may reach through the
# loopback proxy only: page code, styles and the anti-bot script that the login
# page needs, each host reviewed individually;
# telemetry hosts stay refused. Media and image downloads never use this list.
PAGE_HOSTS = frozenset({
    "lf-douyin-pc-web.douyinstatic.com",
    "lf-douyin-pc-web-back.douyinstatic.com",
    "sf1-cdn-tos.douyinstatic.com",
    "lf3-cdn-tos.bytegoofy.com",
    "lf-cdn-tos.bytescm.com",
    "lf-c-flwb.bytetos.com",
    "lf-headquarters-speed.yhgfb-cn-static.com",
    "lf-security.bytegoofy.com",
    "lf-security-backup.bytegoofy.com",
    # The profile page stays empty without these.
    "lf-rc1.yhgfb-cn-static.com",
    "lf-rc2.yhgfb-cn-static.com",
})
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\Z")
_INVALID_HOST = "<无效主机名>"

# httpx and httpcore log every request URL at INFO/DEBUG, signatures included
# (TECH §5). Whatever level the host process configures, keep them at WARNING.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class HostLedger:
    """Count allowed and refused hostnames per layer, never paths, queries or credentials.

    Layers: ``browser`` (page request routing), ``tunnel`` (loopback CONNECT proxy),
    ``media`` (direct audio/video) and ``image`` (covers and image posts). One page
    request can appear in both ``browser`` and ``tunnel``, so counts are decisions,
    not request totals. Every decision is written at once; concurrent threads and
    processes add to the same file instead of overwriting each other.
    """

    def __init__(self) -> None:
        self.path: Path | None = None
        self._lock = threading.Lock()
        self._counts: dict[str, dict[str, dict[str, int]]] = {}
        self._pending: dict[str, dict[str, dict[str, int]]] = {}

    def use(self, path: Path) -> None:
        """Persist to ``path`` (mode 600); counts already in the file are kept and added to."""
        with self._lock:
            self.path = path
        self.flush()

    @staticmethod
    def _hostname(raw: str) -> str:
        if any(ord(char) <= 32 or char == "\\" for char in raw):
            return _INVALID_HOST  # urlsplit would silently drop newlines and tabs
        candidate = raw if "://" in raw else f"//{raw}"
        try:
            host = (urlsplit(candidate).hostname or "").lower()
        except ValueError:
            return _INVALID_HOST
        if not host or len(host) > 253 or not _HOST.fullmatch(host):
            return _INVALID_HOST
        return host

    @staticmethod
    def _bump(table: dict, host: str, layer: str, outcome: str, amount: int = 1) -> None:
        entry = table.setdefault(host, {}).setdefault(layer, {"allowed": 0, "denied": 0})
        entry[outcome] += amount

    def record(self, raw: str, allowed: bool, layer: str = "browser") -> None:
        host = self._hostname(raw)
        outcome = "allowed" if allowed else "denied"
        with self._lock:
            self._bump(self._counts, host, layer, outcome)
            self._bump(self._pending, host, layer, outcome)
        self.flush()

    def snapshot(self) -> dict[str, dict[str, int]]:
        """Totals per host for this process, summed over layers."""
        with self._lock:
            return {
                host: {
                    "allowed": sum(entry["allowed"] for entry in layers.values()),
                    "denied": sum(entry["denied"] for entry in layers.values()),
                }
                for host, layers in self._counts.items()
            }

    def snapshot_by_layer(self) -> dict[str, dict[str, dict[str, int]]]:
        with self._lock:
            return json.loads(json.dumps(self._counts))

    def flush(self) -> None:
        with self._lock:
            if self.path is None:
                return
            path, pending, self._pending = self.path, self._pending, {}
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(path.with_name(path.name + ".lock"), "a") as lock_file:
                os.chmod(lock_file.name, 0o600)
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                saved: dict = {}
                with suppress(OSError, ValueError, AttributeError, TypeError, KeyError):
                    loaded = json.loads(path.read_text())["hosts"]
                    for host, layers in loaded.items():
                        for layer, counts in layers.items():
                            for outcome in ("allowed", "denied"):
                                self._bump(saved, str(host), str(layer), outcome,
                                           int(counts[outcome]))
                if not pending and path.exists():
                    return
                for host, layers in pending.items():
                    for layer, counts in layers.items():
                        for outcome, amount in counts.items():
                            self._bump(saved, host, layer, outcome, amount)
                descriptor, staged = tempfile.mkstemp(dir=path.parent, prefix=".egress-")
                try:
                    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                        json.dump({"hosts": saved}, handle, ensure_ascii=False, indent=2)
                    os.chmod(staged, 0o600)
                    os.replace(staged, path)
                finally:
                    Path(staged).unlink(missing_ok=True)


ledger = HostLedger()


@dataclass(frozen=True)
class EgressPolicy:
    key: str
    browser_hosts: tuple[str, ...]
    page_hosts: frozenset[str]
    media_hosts: tuple[str, ...]
    api_hosts: frozenset[str]
    _ledger: HostLedger | None
    media_pattern: re.Pattern[str] | None = None

    @property
    def ledger(self) -> HostLedger:
        # 抖音沿用可替换的模块记账本。
        return ledger if self._ledger is None else self._ledger


DOUYIN_EGRESS = EgressPolicy("douyin", HOSTS, PAGE_HOSTS, HOSTS, frozenset(), None)
# Exact page hosts only: sibling subdomains, API hosts and media stay refused until
# each one is reviewed individually.
XIAOHONGSHU_PAGE_HOSTS = frozenset({
    "www.rednote.com",
    "fe-platform-s10.rednotecdn.com",  # page scripts
    # Lets the page talk to its own API (login included); reading favorites is
    # gated separately by api_hosts.
    "webapi.rednote.com",
    "as.rednote.com",  # security verification script, left to run normally
})
# The only host whose favorites-list responses the tool may read.
XIAOHONGSHU_API_HOSTS = frozenset({"webapi.rednote.com"})
XIAOHONGSHU_EGRESS = EgressPolicy(
    "xiaohongshu", (), XIAOHONGSHU_PAGE_HOSTS, (), XIAOHONGSHU_API_HOSTS, HostLedger(),
    # 图片和视频使用编号变化的分发主机，仅允许匿名媒体下载。
    re.compile(r"(?:sns-web-i|sns-v)[0-9]{1,3}\.rednotecdn\.com"),
)


def _matches_url(url: str, roots: tuple[str, ...], pattern: re.Pattern[str] | None = None) -> bool:
    if any(ord(char) <= 32 or char == "\\" for char in url):
        return False
    try:
        target = urlsplit(url)
        host = target.hostname or ""
        if (
            target.scheme != "https"
            or target.username is not None
            or target.password is not None
            or target.port not in {None, 443}
            or not _HOST.fullmatch(host)
        ):
            return False
    except ValueError:
        return False
    if pattern and pattern.fullmatch(host):
        return target.netloc.lower() == host
    return any(host == root or host.endswith("." + root) for root in roots)


def permitted_url(url: str, policy: EgressPolicy) -> bool:
    allowed = _matches_url(url, policy.media_hosts, policy.media_pattern)
    # 抖音的作品地址预检沿用原行为，仅在实际下载时记账。
    if policy.key != "douyin":
        policy.ledger.record(url, allowed, "media")
    return allowed


async def install_browser_guard(context, policy: EgressPolicy) -> None:
    """Close page WebSockets; leave HTTP(S) requests to Chromium itself.

    Domain limits for the browser are enforced by the loopback CONNECT proxy
    (``egress_proxy``): every connection, redirects included, must pass its host
    check, and direct DNS is disabled. HTTP routing is deliberately not used:
    in Playwright 1.63 any ``context.route`` disables the HTTP cache, and
    ``route.fetch`` re-sends requests through Node with a non-Chrome network
    fingerprint.
    """

    async def close_websocket(route):
        try:
            if policy.key != "douyin":
                policy.ledger.record(route.url, False)
        finally:
            await route.close()

    await context.route_web_socket("**/*", close_websocket)


@asynccontextmanager
async def media_response(url: str, policy: EgressPolicy, *, headers: dict[str, str]):
    """Stream validated direct media, validating every redirect before sending it."""
    async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
        for _ in range(6):
            allowed = _matches_url(url, policy.media_hosts, policy.media_pattern)
            policy.ledger.record(url, allowed, "media")
            if not allowed:
                raise ExternalToolError("拒绝访问未审核的媒体域名")
            if policy.key != "douyin":
                client.cookies.clear()
            async with client.stream(
                "GET", url, headers=headers, follow_redirects=False
            ) as response:
                if response.status_code == 429:
                    raise CollectionPausedError("rate_limit")
                if policy.key != "douyin" and response.status_code in (461, 471):
                    raise CollectionPausedError("captcha")
                location = response.headers.get("location")
                if response.is_redirect and location:
                    url = urljoin(url, location)
                    continue
                yield response
                return
        raise ExternalToolError("媒体重定向次数过多")
