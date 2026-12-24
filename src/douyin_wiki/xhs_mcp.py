"""小红书收藏清点的 MCP 返回值和只读清单统计。"""

import asyncio
import logging
import random
import time
from functools import partial
from pathlib import Path

from . import xhs_profile
from .adapters import xiaohongshu_browser
from .adapters.egress import XIAOHONGSHU_EGRESS
from .config import load_config
from .inbox import checklist_rows, parse_selection
from .sediment_platforms import XIAOHONGSHU
from .xhs_inventory import StopReason, open_xhs_state, read_pause
from .xhs_refresh import RefreshResult, Status, refresh_xhs

_LOG = logging.getLogger(__name__)
_REASONS = {
    StopReason.LIMIT: "读到上限",
    StopReason.PAGE_CAP: "读到上限",
    StopReason.STALLED: "页面没加载出新内容",
    StopReason.CURSOR_LOOP: "页面没加载出新内容",
    StopReason.GAP: "页面没加载出新内容",
    StopReason.TIMEOUT: "清点超时",
    StopReason.BROWSER_ERROR: "专用浏览器中途出错",
    StopReason.VERIFICATION: "小红书要求安全验证",
    StopReason.PERMISSION: "小红书要求安全验证",
    StopReason.RATE_LIMIT: "小红书限制了访问频率",
    StopReason.EXPIRED: "小红书登录已失效",
    StopReason.ACCOUNT_CHANGED: "清点中途换了小红书账号",
}
_MESSAGES = {
    "updated": ("小红书清单已更新：共 {total} 条，新增 {new} 条。去 Obsidian 的收件箱勾选吧。"),
    "limit": (
        "小红书清单已更新，读到 {n} 条后按上限停下，后面的还没读。"
        "想继续就说「继续刷新小红书清单」。"
    ),
    "stalled": (
        "小红书清单已更新，读到 {n} 条后页面连续几次没有加载出新内容，"
        "先停下了，后面的还没读。想继续就说「继续刷新小红书清单」。"
    ),
    "timeout": (
        "小红书清单已更新，读到 {n} 条后本次清点时间到了，先停下了，"
        "后面的还没读。想继续就说「继续刷新小红书清单」。"
    ),
    "browser_error": (
        "小红书清单已更新，读到 {n} 条后专用浏览器出错，先停下了，"
        "后面的还没读。想继续就说「继续刷新小红书清单」。"
    ),
    "browser_failed": (
        "小红书专用浏览器没能正常运行，这次什么都没读到，清单没有改动。"
        "请过一会儿再说「刷新小红书收藏清单」。我不会自己重试。"
    ),
    "browser_failed_paused": (
        "小红书专用浏览器没能正常运行，清单没有改动，暂停仍然保留。"
        "请过一会儿再说「继续刷新小红书清单」。我不会自己重试。"
    ),
    "not_logged_in": (
        "还没登录小红书。请在终端运行小红书登录命令，用小红书 App 扫码，然后再叫我。"
    ),
    "not_logged_in_paused": (
        "小红书登录已失效，暂停仍然保留。请重新扫码登录，然后说「继续刷新小红书清单」。"
    ),
    "already_paused": "小红书清点仍在暂停。",
    "expired": (
        "小红书登录已失效，可能是同一账号在别的网页登录了。"
        "{saved}请重新扫码登录，然后说「继续刷新小红书清单」。"
    ),
    "expired_saved": "已读到的 {n} 条都已保存。",
    "verification": (
        "小红书要求验证，清点已暂停{saved}。"
        "请先在手机 App 里确认账号状态，过一段时间再说「继续刷新小红书清单」。"
        "我不会自己重试。"
    ),
    "verification_saved": "，已读到的 {n} 条已保存",
    "account_changed": (
        "清点中途换了小红书账号，已暂停。{saved}请换回原来的账号登录，"
        "然后说「继续刷新小红书清单」。v0.4.0 不支持换绑。"
    ),
    "account_changed_saved": "换号前读到的 {n} 条已保存，换号之后的内容没有写入。",
    "account_mismatch": (
        "现在登录的小红书账号和之前绑定的不是同一个，我没有改动清单。"
        "请换回原账号登录；如果要换账号，"
        "需要先另外处理（v0.4.0 不支持换绑）。"
    ),
    "page_unconfirmed": (
        "没能确认打开的是你本人的收藏页，可能是小红书网页改版了。清单保持原样，没有改动。"
    ),
    "busy": "小红书清点正在进行，请等这次结束。",
    "internal_error": (
        "小红书清点这次没有完成：工具内部出错（例如清单文件写不进去）。"
        "我不会自己重试，请稍后再让我试一次；反复出现的话，"
        "把这句话发给负责开发的 AI 排查。"
    ),
}


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def checked_count(vault: Path) -> int:
    return len(parse_selection(_text(vault / XIAOHONGSHU.checklist), platform=XIAOHONGSHU))


def _response(result: RefreshResult, total: int) -> dict:
    status = result.status
    stop = result.pause_reason or result.stop
    if status == Status.START_FAILED:
        status = Status.BROWSER_FAILED
    elif status == Status.BROWSER_FAILED and result.stop == StopReason.BROWSER_ERROR:
        status = Status.PARTIAL
    key = status.value
    prefix = saved = ""
    if status in (Status.PARTIAL, Status.PAUSED):
        key = {
            StopReason.PAGE_CAP: "limit",
            StopReason.CURSOR_LOOP: "stalled",
            StopReason.GAP: "stalled",
            StopReason.RATE_LIMIT: "verification",
            StopReason.PERMISSION: "verification",
        }.get(stop, stop)
        if result.already_paused:
            prefix = _MESSAGES["already_paused"]
        elif status == Status.PAUSED and result.read:
            saved = _MESSAGES[f"{key}_saved"].format(n=result.read)
    elif status in (Status.BROWSER_FAILED, Status.NOT_LOGGED_IN) and result.can_continue:
        key += "_paused"
    return {
        "status": status.value,
        "total": total,
        "new": result.new,
        "read": result.read,
        "complete": result.complete,
        "stop_reason": _REASONS.get(stop),
        "can_continue": result.can_continue,
        "message": prefix
        + _MESSAGES[key].format(n=result.read, total=total, new=result.new, saved=saved),
    }


def refresh(runtime, *, resume: bool, browser_factory=None) -> dict:
    try:
        from .sediment_mcp import inventory_limit

        directory = runtime.root / "xiaohongshu"
        XIAOHONGSHU_EGRESS.ledger.use(directory / "egress-hosts-xiaohongshu.json")
        config = load_config()
        try:
            profile = xhs_profile.validate_profile(config, runtime.root)
            ready = xhs_profile.profile_ready(profile)
        except xhs_profile.ProfileError:
            ready = False
        path = runtime.batches.vault / XIAOHONGSHU.checklist
        runtime.batches.verify_path(path)
        if not ready:
            paused = read_pause(open_xhs_state(runtime.root)) is not None
            result = RefreshResult(Status.NOT_LOGGED_IN, can_continue=paused)
        else:
            if browser_factory is None:
                browser_factory = partial(
                    xiaohongshu_browser.open_browser, config, runtime.root, headless=True
                )
            result = refresh_xhs(
                runtime.root,
                path,
                directory / "inbox.lock",
                browser_factory=browser_factory,
                limit=inventory_limit(),
                api_hosts=XIAOHONGSHU_EGRESS.api_hosts,
                clock=time.time,
                sleep=time.sleep,
                uniform=random.uniform,
                resume=resume,
            )
        return _response(result, len(checklist_rows(_text(path), platform=XIAOHONGSHU)))
    except Exception as exc:
        return internal_error(runtime, exc)


def internal_error(runtime, exc: Exception) -> dict:
    _LOG.error("%s", type(exc).__name__)
    try:
        paused = runtime is not None and read_pause(open_xhs_state(runtime.root)) is not None
    except Exception:
        paused = False
    return {
        "status": "internal_error",
        "total": 0,
        "new": 0,
        "read": 0,
        "complete": False,
        "stop_reason": None,
        "can_continue": paused,
        "message": _MESSAGES["internal_error"],
    }


async def _run_refresh(*, resume: bool) -> dict:
    from .sediment_mcp import _runtime

    runtime = _runtime()
    try:
        return await asyncio.to_thread(refresh, runtime, resume=resume)
    except Exception as exc:
        return internal_error(runtime, exc)


async def refresh_xiaohongshu_favorites() -> dict:
    """仅在用户要求刷新小红书清单时调用。不要自己重试。把返回的 message 原样转告用户。"""
    return await _run_refresh(resume=False)


async def continue_xiaohongshu_refresh() -> dict:
    """仅在用户明确说「继续刷新小红书清单」时调用。不要自己重试。把返回的 message 原样转告用户。"""
    return await _run_refresh(resume=True)


def with_checked_count(result: dict, checked: int) -> dict:
    result["xiaohongshu_checked"] = checked
    if checked:
        result["xiaohongshu_message"] = (
            f"本批只处理抖音，共 {len(result['pending'])} 条。"
            f"你勾选的 {checked} 条小红书会保留勾选，"
            "小红书的处理在 v0.4.1 提供。"
        )
        # Codex 会改写没有要求原样转告的字段。
        result["next_step"] = "把 xiaohongshu_message 原样转告用户。"
    return result
