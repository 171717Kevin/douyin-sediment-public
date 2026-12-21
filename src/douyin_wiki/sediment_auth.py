"""Scan-code login and logout for the sediment workflow, without touching any vault.

Unlike ``douyin-wiki auth``, this never builds the upstream service, so it cannot
initialise, migrate or commit to a vault. Usage:

    python -m douyin_wiki.sediment_auth login [--timeout 600]
    python -m douyin_wiki.sediment_auth logout
"""

from __future__ import annotations

import argparse
import asyncio
import os
from contextlib import closing
from pathlib import Path

from .adapters import egress
from .adapters.image_note import PlaywrightImageNoteDownloader
from .adapters.xiaohongshu_browser import open_browser, wait_for_login
from .config import load_config
from .database import Database
from .sediment_guard import allowed_target, check_working_paths, protected_vaults
from .sediment_platforms import DOUYIN, PLATFORMS, XIAOHONGSHU
from .sediment_state import UpgradeError, initialize_state
from .xhs_inventory import clear_tokens, open_xhs_state
from .xhs_profile import UNOWNED, ProfileError, delete_profile, prepare_profile, validate_profile
from .xhs_refresh import OperationBusy, operation_lock


def _xiaohongshu(args, config, state):
    path = validate_profile(config, state)
    with operation_lock(state):
        if args.command == "logout":
            try:
                delete_profile(path)
            except BlockingIOError:
                raise OperationBusy() from None
            clear_tokens(open_xhs_state(state))
            print("已清除小红书专用浏览器的登录态。抖音的登录和两份清单都没有变化。")
            return 0

        print(
            "注意：同一个小红书账号在另一个网页端登录时，这里或那边可能会被踢下线，"
            "手机 App 一般不受影响。正在打开小红书专用浏览器，请用小红书 App 扫码。",
            flush=True,
        )
        prepare_profile(path)
        XIAOHONGSHU.egress.ledger.use(state / "xiaohongshu" / "egress-hosts-xiaohongshu.json")
        with closing(open_browser(config, state, headless=False)) as browser:
            success = wait_for_login(browser, args.timeout)
        if not success:
            print(_LOGIN_FAILED)
            return 1
        print("小红书已登录。下一步在 Codex 里说「刷新小红书收藏清单」。")
        return 0


_LOGIN_FAILED = "小红书登录没有完成。请重新运行小红书登录命令。"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m douyin_wiki.sediment_auth")
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login", help="打开专用浏览器扫码登录")
    login.add_argument("--timeout", type=int, default=600)
    logout = commands.add_parser("logout", help="清除专用浏览器的登录态")
    for command in (login, logout):
        command.add_argument("--platform", choices=tuple(PLATFORMS), default=DOUYIN.key)
    args = parser.parse_args(argv)
    if args.platform == DOUYIN.key:
        return _run(args)
    try:
        return _run(args)
    except OperationBusy:
        print("小红书清点正在进行，请等这次结束。")
    except ProfileError as exc:
        if args.command == "logout" and exc.reason == UNOWNED:
            print("这个目录不是工具创建的小红书专用目录，没有删除。请检查设置。")
        else:
            print(f"小红书专用浏览器目录没有配置好：{exc.reason}。请检查设置后重试。")
    except Exception:
        print(
            _LOGIN_FAILED if args.command == "login" else "小红书退出没有完成。请检查设置后重试。"
        )
    return 1


def _run(args):
    config = load_config()
    state_raw = os.environ.get("DOUYIN_SEDIMENT_STATE")
    if not state_raw or not os.environ.get("DOUYIN_WIKI_CONFIG"):
        raise ValueError("请显式配置测试 Vault 和独立状态目录")
    state = Path(state_raw)
    check_working_paths(
        config.vault_path,
        state,
        config.browser_profile_dir,
        protected_vaults(),
        allowed_target(),
    )
    if state.resolve().is_relative_to(config.vault_path.resolve()):
        raise ValueError("运行状态必须位于 Vault 外")
    try:
        notice = initialize_state(Database(state / "state.sqlite3"), terminal=True)
    except UpgradeError as exc:
        if args.platform == XIAOHONGSHU.key:
            print("无法初始化状态库。请检查设置后重试。")
        else:
            print(str(exc))
        return 1
    if notice:
        print(notice)
    if args.platform == XIAOHONGSHU.key:
        return _xiaohongshu(args, config, state)
    egress.ledger.use(state / "egress-hosts.json")
    browser = PlaywrightImageNoteDownloader(config.media, config.browser_profile_dir)
    try:
        if args.command == "login":
            print("正在打开专用浏览器，请用抖音 App 扫码……")
            asyncio.run(browser.authenticate(timeout_seconds=args.timeout))
            print("登录完成")
        else:
            asyncio.run(browser.logout())
            print("专用浏览器会话已清除")
    finally:
        egress.ledger.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
