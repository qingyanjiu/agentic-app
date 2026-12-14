"""govern：超长工具输出的截断、落盘、以及落盘文件的回收。

落盘文件（`/tmp/agentic-loop-spill/`）只用于事后排查，必须滚动清理 ——
否则设备台账这类大返回每轮落一个，/tmp 会一直涨。
"""
import os

from agent.loop.govern import MAX_LINES, govern


def test_short_output_passes_through(tmp_path):
    assert govern("hello", spill_dir=str(tmp_path)) == "hello"
    assert list(tmp_path.iterdir()) == [], "没截断就不该落盘"


def test_long_output_spills_full_text_and_truncates(tmp_path):
    text = "行\n" * (MAX_LINES + 10)
    out = govern(text, label="device", spill_dir=str(tmp_path))

    assert "输出已截断" in out
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8") == text, "落盘的必须是完整原文"
    # 提示里不能出现落盘路径：loop 的工具没有读文件能力，路径对模型没用，
    # 还会诱发它编造"我已查看完整文件"。路径只进日志给人工排查。
    assert str(files[0]) not in out, "提示里不该出现落盘路径"
    assert "已落盘" not in out


def test_spill_files_pruned_to_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOP_SPILL_MAX_FILES", "3")
    for i in range(5):
        path = tmp_path / f"old-{i}.txt"
        path.write_text("x", encoding="utf-8")
        os.utime(path, (1000 + i, 1000 + i))    # 固定递增 mtime，保证顺序确定

    govern("行\n" * (MAX_LINES + 10), label="new", spill_dir=str(tmp_path))

    names = sorted(path.name for path in tmp_path.iterdir())
    assert len(names) == 3, f"应只保留 3 个，实际 {names}"
    assert not (tmp_path / "old-0.txt").exists(), "最旧的先删"
    assert any(name.startswith("new-") for name in names), "刚写的不能被删"


def test_prune_tolerates_missing_dir(tmp_path):
    """目录不存在（或不可读）时不能把工具调用带崩。"""
    missing = tmp_path / "not-created"
    out = govern("x", spill_dir=str(missing))
    assert out == "x"
