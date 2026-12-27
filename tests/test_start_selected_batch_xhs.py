import pytest

from douyin_wiki import sediment_mcp as mcp
from douyin_wiki.sediment_platforms import XIAOHONGSHU


@pytest.mark.parametrize("case", ["only", "mixed", "missing", "active", "skipped", "no_xhs"])
def test_checked_rows_are_read_only(tmp_path, monkeypatch, case):
    vault = tmp_path / "vault"
    vault.mkdir()
    runtime = mcp.Runtime(vault, tmp_path / "state")
    monkeypatch.setattr(mcp, "_runtime", lambda: runtime)
    batches = runtime.batches
    path = vault / XIAOHONGSHU.checklist
    path.parent.mkdir(parents=True)
    if case != "no_xhs":
        path.write_bytes(
            "".join(
                f"- [{mark}] 示例 ^xhs{str(i) * 24}\r\n" for i, mark in enumerate("x X")
            ).encode()
        )
        before = path.read_bytes(), path.stat().st_mtime_ns
    work = "7000000000000000001"
    if case != "missing":
        mark = " " if case == "only" else "x"
        batches.checklist.write_text(f"- [{mark}] 示例 ^dy{work}\n")
    if case == "active":
        batches.start_selected_batch()
        batches.checklist.write_text("")
    if case == "skipped":
        batches.sources.mkdir(parents=True)
        (batches.sources / "sample.md").write_text(f'---\nvideo_id: "{work}"\n---\n')
    result = mcp.start_selected_batch()
    assert "xiaohongshu_checked" not in result and "xiaohongshu_message" not in result
    if case in ("only", "missing", "skipped"):
        assert result["platform"] == "xiaohongshu"
        assert result["pending"] == ["0" * 24, "2" * 24]
        assert "other_platform_message" not in result
    else:
        assert result["platform"] == "douyin" and result["pending"] == [work]
    if case in ("mixed", "active"):
        assert result["other_platform_message"] == (
            "本批只处理抖音，共 1 条。你还勾选了 2 条小红书，会保留勾选；"
            "处理完后对我说「处理已勾选的小红书」。"
        )
        assert result["next_step"] == "把 other_platform_message 原样转告用户。"
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        other = mcp.start_selected_batch("xiaohongshu")
        assert other["other_platform_message"] == (
            "本批只处理小红书，共 2 条。你还勾选了 1 条抖音，会保留勾选；"
            "处理完后对我说「处理已勾选的抖音」。"
        )
        assert mcp.start_selected_batch("douyin") == result
    if case == "no_xhs":
        assert not path.exists() and "other_platform_message" not in result


@pytest.mark.parametrize("platform", ["douyin", "xiaohongshu"])
def test_bad_other_checklist(tmp_path, monkeypatch, platform):
    vault = tmp_path / "vault"
    vault.mkdir()
    runtime = mcp.Runtime(vault, tmp_path / "state")
    monkeypatch.setattr(mcp, "_runtime", lambda: runtime)
    dy, xhs = runtime.batches.checklist, vault / XIAOHONGSHU.checklist
    dy.parent.mkdir()
    dy.write_text("- [x] 示例 ^dy7000000000000000001\n")
    xhs.write_text("- [x] 示例 ^xhs" + "a" * 24 + "\n")
    (dy if platform == "xiaohongshu" else xhs).write_bytes(b"\xff")
    assert mcp.start_selected_batch()["platform"] == platform
    assert "other_platform_message" not in mcp.start_selected_batch(platform)
