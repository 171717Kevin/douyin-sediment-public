from dataclasses import asdict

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
            "".join(f"- [{mark}] 示例 ^xhs{i:024x}\r\n" for i, mark in enumerate("x X")).encode()
        )
        before = path.read_bytes(), path.stat().st_mtime_ns
    work = "7000000000000000001"
    if case != "missing":
        mark = " " if case == "only" else "x"
        batches.checklist.write_text(f"- [{mark}] 示例 ^dy{work}\n")
    if case == "active":
        active = batches.start_selected_batch()
        batches.checklist.write_text("")
    if case == "skipped":
        batches.sources.mkdir(parents=True)
        (batches.sources / "sample.md").write_text(f'---\nvideo_id: "{work}"\n---\n')
    result = mcp.start_selected_batch()
    assert result.pop("xiaohongshu_checked") == (0 if case == "no_xhs" else 2)
    n = int(case in ("mixed", "active", "no_xhs"))
    assert result["pending"] == ([work] if n else [])
    if case != "no_xhs":
        assert result.pop("xiaohongshu_message") == (
            f"本批只处理抖音，共 {n} 条。"
            "你勾选的 2 条小红书会保留勾选，小红书的处理在 v0.4.1 提供。"
        )
        assert result.pop("next_step") == "把 xiaohongshu_message 原样转告用户。"
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    else:
        assert not path.exists()
    if case in ("only", "missing"):
        assert result == {"pending": []}
    elif case == "skipped":
        assert result["skipped"] == [work]
        assert result == mcp._finish_status(runtime, result["id"])
    else:
        assert result == asdict(
            active if case == "active" else batches.get_import_batch(result["id"])
        )
