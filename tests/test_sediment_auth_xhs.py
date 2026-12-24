import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from douyin_wiki import sediment_auth as auth
from douyin_wiki import xhs_inventory, xhs_profile, xhs_refresh
from douyin_wiki.adapters import egress

PROMPT = (
    "注意：同一个小红书账号在另一个网页端登录时，这里或那边可能会被踢下线，"
    "手机 App 一般不受影响。正在打开小红书专用浏览器，请用小红书 App 扫码。"
)
FAIL = "小红书登录没有完成。请重新运行小红书登录命令。"
SECRET = "SYNTHETIC_TOKEN sign=SYNTHETIC_SIG SYNTHETIC_COOKIE"


@pytest.fixture
def env(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    protected = tmp_path / "protected"
    state = tmp_path / "state"
    dy = Path(os.environ["DOUYIN_WIKI_BROWSER_PROFILE"])
    for path in (vault, protected, state, dy):
        path.mkdir()
    monkeypatch.setenv("DOUYIN_SEDIMENT_STATE", str(state))
    monkeypatch.setenv("DOUYIN_WIKI_CONFIG", str(tmp_path / "config"))
    monkeypatch.setenv("DOUYIN_SEDIMENT_PROTECTED_VAULTS", str(protected))
    monkeypatch.delenv("DOUYIN_SEDIMENT_ALLOWED_TARGET", raising=False)
    config = SimpleNamespace(vault_path=vault, browser_profile_dir=dy, media=None)
    monkeypatch.setattr(auth, "load_config", lambda: config)
    monkeypatch.setattr(egress, "ledger", egress.HostLedger())
    egress.ledger.use(state / "egress-hosts.json")
    ledger = egress.XIAOHONGSHU_EGRESS.ledger
    monkeypatch.setattr(ledger, "path", None)
    return SimpleNamespace(
        state=state, dy=dy, vault=vault, path=Path(os.environ["DOUYIN_SEDIMENT_XHS_PROFILE"])
    )


def check_probes(env, *outputs):
    values = [stream for output in outputs for stream in (output.out, output.err)]
    for path in (
        env.state / "egress-hosts.json",
        env.state / "xiaohongshu/egress-hosts-xiaohongshu.json",
    ):
        if path.exists():
            values.append(path.read_text())
    for probe in SECRET.split():
        assert all(probe not in value for value in values)


def run(command):
    return auth.main([command, "--platform", "xiaohongshu"])


@pytest.mark.parametrize("result", [True, False, RuntimeError(SECRET)])
def test_login(env, monkeypatch, capsys, result):
    fake = Mock()
    before = []

    def factory(config, state, *, headless):
        before.append((capsys.readouterr(), headless, xhs_profile.profile_ready(env.path)))
        egress.XIAOHONGSHU_EGRESS.ledger.record(
            "https://example.invalid/SYNTHETIC_TOKEN?sign=SYNTHETIC_SIG&key=SYNTHETIC_COOKIE",
            False,
        )
        return fake

    monkeypatch.setattr(auth, "open_browser", factory)
    monkeypatch.setattr(
        auth,
        "wait_for_login",
        Mock(return_value=result, side_effect=(result if isinstance(result, Exception) else None)),
    )
    assert run("login") == (0 if result is True else 1)
    assert len(before) == 1
    assert before[0][0].out == PROMPT + "\n"
    assert before[0][1:] == (False, True)
    fake.close.assert_called_once()
    success = "小红书已登录。下一步在 Codex 里说「刷新小红书收藏清单」。"
    after = capsys.readouterr()
    assert after.out == (success if result is True else FAIL) + "\n"
    assert (env.state / "egress-hosts.json").exists()
    assert (env.state / "xiaohongshu/egress-hosts-xiaohongshu.json").exists()
    check_probes(env, before[0][0], after)


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("owned", [True, False])
def test_logout(env, capsys, owned, existing, monkeypatch):
    path = env.state / "xiaohongshu/egress-hosts-xiaohongshu.json"
    original = b'{"hosts": {}}\n'
    if existing:
        path.parent.mkdir()
        path.write_bytes(original)
    ledger = egress.XIAOHONGSHU_EGRESS.ledger
    flush = Mock(wraps=ledger.flush)
    monkeypatch.setattr(ledger, "flush", flush)
    if owned:
        xhs_profile.prepare_profile(env.path)
    else:
        env.path.mkdir()
    (env.path / "data").write_text(SECRET)
    db = xhs_inventory.open_xhs_state(env.state)
    with db.connect() as conn:
        conn.execute("INSERT INTO xhs_tokens VALUES ('note', ?, 'synthetic')", (SECRET,))
        conn.execute("INSERT INTO xhs_binding VALUES (1, 'key', 'synthetic')")
    files = [env.dy / "data", env.vault / "dy.md", env.vault / "xhs.md"]
    for item in files:
        item.write_bytes(b"synthetic")
    assert run("logout") == (0 if owned else 1)
    success = "已清除小红书专用浏览器的登录态。抖音的登录和两份清单都没有变化。"
    failure = "这个目录不是工具创建的小红书专用目录，没有删除。请检查设置。"
    output = capsys.readouterr()
    assert output.out == (success if owned else failure) + "\n"
    assert env.path.exists() is not owned
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM xhs_tokens").fetchone()[0] == int(not owned)
        assert conn.execute("SELECT account_key FROM xhs_binding").fetchone()[0] == "key"
    assert all(path.read_bytes() == b"synthetic" for path in files)
    assert not xhs_profile.profile_ready(env.path)
    check_probes(env, output)
    assert path.exists() is existing
    if existing:
        assert path.read_bytes() == original
    flush.assert_not_called()


@pytest.mark.parametrize("command", ["login", "logout"])
def test_busy_and_invalid(env, monkeypatch, capsys, command):
    with xhs_refresh.operation_lock(env.state):
        assert run(command) == 1
    assert capsys.readouterr().out == "小红书清点正在进行，请等这次结束。\n"
    monkeypatch.delenv("DOUYIN_SEDIMENT_XHS_PROFILE")
    assert run(command) == 1
    expected = "小红书专用浏览器目录没有配置好：没有配置。请检查设置后重试。\n"
    assert capsys.readouterr().out == expected


def test_default(env, monkeypatch, capsys):
    monkeypatch.setattr(auth, "PlaywrightImageNoteDownloader", Mock(return_value=AsyncMock()))
    assert auth.main(["login"]) == 0
    assert capsys.readouterr().out == "正在打开专用浏览器，请用抖音 App 扫码……\n登录完成\n"
    assert auth.main(["logout"]) == 0
    assert capsys.readouterr().out == "专用浏览器会话已清除\n"


def test_logout_busy_profile(env, capsys):
    xhs_profile.prepare_profile(env.path)
    db = xhs_inventory.open_xhs_state(env.state)
    with db.connect() as conn:
        conn.execute("INSERT INTO xhs_tokens VALUES ('note', ?, 'synthetic')", (SECRET,))
    with ThreadPoolExecutor(max_workers=1) as pool, xhs_profile.profile_lock(env.path):
        assert pool.submit(run, "logout").result(timeout=1) == 1
        assert capsys.readouterr().out == "小红书清点正在进行，请等这次结束。\n"
    assert xhs_profile.profile_ready(env.path)
    with db.connect() as conn:
        assert conn.execute("SELECT token FROM xhs_tokens").fetchone()[0] == SECRET
