"""小红书专用浏览器目录的校验、初始化与清理。"""

import fcntl
import logging
import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

from .adapters.image_note import _acquire_file_lock, _release_file_lock, secure_profile_files
from .config import AppConfig
from .sediment_guard import _same_or_inside, check_outside_protected, protected_vaults
from .sediment_platforms import XIAOHONGSHU

_LOG = logging.getLogger(__name__)
_MARKER = ".douyin-sediment-xhs-profile"
UNOWNED = "目录里已有别的数据"


class ProfileError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _check_links(path: Path) -> None:
    parent = path.parent
    system_alias = sys.platform == "darwin" and parent in (Path("/var"), Path("/tmp"))
    if path.is_symlink() or (parent.is_symlink() and not system_alias):
        raise ProfileError("是符号链接")


def validate_profile(config: AppConfig, state: Path) -> Path:
    raw = os.environ.get(XIAOHONGSHU.profile_env)
    if not raw:
        raise ProfileError("没有配置")
    path = Path(raw).expanduser()
    _check_links(path)
    path = path.resolve()
    for other, reason in (
        (config.browser_profile_dir.resolve(), "和抖音目录或状态目录重叠"),
        (state.resolve(), "和抖音目录或状态目录重叠"),
        (config.vault_path.resolve(), "在 Vault 里"),
    ):
        if (
            path.is_relative_to(other)
            or other.is_relative_to(path)
            or _same_or_inside(path, other)
            or _same_or_inside(other, path)
        ):
            raise ProfileError(reason)
    try:
        check_outside_protected(path, protected_vaults(), "在 Vault 里")
    except ValueError:
        raise ProfileError("在 Vault 里") from None
    return path


@contextmanager
def profile_lock(path: Path, *, blocking: bool = True):
    _check_links(path)
    lock = path.with_name(path.name + ".lock")
    if lock.is_symlink():
        raise ProfileError("是符号链接")
    if blocking:
        handle = _acquire_file_lock(lock)
    else:
        handle = lock.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            handle.close()
            raise
    try:
        _check_links(path)
        yield
    finally:
        try:
            # Chromium 会按默认权限新建部分文件，浏览器关闭后统一收紧。
            secure_profile_files(path, _MARKER)
        except OSError as exc:
            # 目录本身仍是 700；这里抛出会打断浏览器关闭，锁也交不回去。
            _LOG.warning("小红书专用目录权限没能收紧：%s", type(exc).__name__)
        finally:
            _release_file_lock(handle)


def profile_ready(path: Path) -> bool:
    try:
        _check_links(path)
    except ProfileError:
        return False
    marker = path / _MARKER
    return path.is_dir() and not marker.is_symlink() and marker.is_file()


def prepare_profile(path: Path) -> None:
    _check_links(path)
    if path.exists() and not path.is_dir():
        raise ProfileError(UNOWNED)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = path / _MARKER
    if not profile_ready(path):
        if any(path.iterdir()):
            raise ProfileError(UNOWNED)
        with marker.open("x"):
            pass
    marker.chmod(0o600)
    path.chmod(0o700)


def delete_profile(path: Path) -> None:
    _check_links(path)
    if not path.exists():
        return
    with profile_lock(path, blocking=False):
        if not path.exists():
            return
        if not profile_ready(path):
            raise ProfileError(UNOWNED)
        shutil.rmtree(path)
        if path.exists() or path.is_symlink():
            raise OSError("小红书专用目录清理失败")
