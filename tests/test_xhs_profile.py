import fcntl
from stat import S_IMODE
from types import SimpleNamespace

import pytest

from douyin_wiki import xhs_profile as profile

ENV = "DOUYIN_SEDIMENT_XHS_PROFILE"


@pytest.fixture
def check(tmp_path, monkeypatch):
    protected = tmp_path / "protected"
    protected.mkdir()
    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", str(protected))
    config = SimpleNamespace(vault_path=tmp_path / "vault", browser_profile_dir=tmp_path / "dy/p")
    config.vault_path.mkdir()

    def validate(name):
        if name is None:
            monkeypatch.delenv(ENV, raising=False)
        else:
            monkeypatch.setenv(ENV, str(tmp_path / name) if name else "")
        return profile.validate_profile(config, tmp_path / "state/root")

    return validate


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "dy",
        "dy/p",
        "dy/p/x",
        "state",
        "state/root",
        "state/root/x",
        "vault/x",
        "protected/x",
    ],
)
def test_invalid(check, name):
    with pytest.raises(profile.ProfileError) as error:
        check(name)
    reason = "和抖音目录或状态目录重叠"
    if not name:
        reason = "没有配置"
    elif name.startswith(("vault", "protected")):
        reason = "在 Vault 里"
    assert error.value.reason == reason


@pytest.mark.parametrize("name", ["link", "link/profile"])
def test_link(tmp_path, check, name):
    (tmp_path / "link").symlink_to(tmp_path / "vault")
    with pytest.raises(profile.ProfileError, match="是符号链接"):
        check(name)


def test_lifecycle(check):
    path = check("xhs")
    profile.delete_profile(path)
    assert not profile.profile_ready(path) and not path.exists()
    profile.prepare_profile(path)
    assert profile.profile_ready(path)
    assert path.stat().st_mode & 0o777 == 0o700
    assert (path / ".douyin-sediment-xhs-profile").stat().st_mode & 0o777 == 0o600
    profile.delete_profile(path)
    assert not path.exists()


@pytest.mark.parametrize("linked", [True, False])
def test_unowned(check, linked):
    path = check("xhs")
    path.mkdir()
    data = path / "data"
    data.touch()
    if linked:
        (path / ".douyin-sediment-xhs-profile").symlink_to(data)
    assert not profile.profile_ready(path)
    for action in (profile.prepare_profile, profile.delete_profile):
        with pytest.raises(profile.ProfileError, match="目录里已有别的数据"):
            action(path)
        assert data.exists()


@pytest.mark.parametrize("blocking", [True, False])
def test_files_are_private_after_use(tmp_path, blocking):
    path = tmp_path / "xhs"
    profile.prepare_profile(path)
    with pytest.raises(RuntimeError), profile.profile_lock(path, blocking=blocking):
        folder = path / "Default"
        folder.mkdir(mode=0o755)
        file = folder / "data"
        file.write_text("x")
        file.chmod(0o644)
        raise RuntimeError
    assert (S_IMODE(folder.stat().st_mode), S_IMODE(file.stat().st_mode)) == (0o700, 0o600)
    with profile.profile_lock(path, blocking=False):
        pass


def test_failed_tightening_still_releases_the_lock(tmp_path, monkeypatch, caplog):
    path = tmp_path / "xhs"
    profile.prepare_profile(path)

    def fail(*args):
        # 收紧期间锁还没交还，别的浏览器打不开这个目录。
        with pytest.raises(BlockingIOError), (tmp_path / "xhs.lock").open() as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise OSError("SYNTHETIC")

    monkeypatch.setattr(profile, "secure_profile_files", fail)
    for _ in range(2):
        with profile.profile_lock(path, blocking=False):
            pass
    assert "OSError" in caplog.text and "SYNTHETIC" not in caplog.text
