"""``pipeline.pipeline`` 运行日志单元测试。

覆盖 ``logs/run_YYYYMMDD.jsonl`` 的追加写入与失败兜底。运行::

    python -m pytest tests/test_pipeline_run_log.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from pipeline import pipeline as pp


def _make_item() -> pp.CollectedItem:
    """构造一个测试用采集条目。"""
    return pp.CollectedItem(
        source="github_trending",
        source_item_id="123456",
        title="Test repo",
        source_url="https://github.com/example/test",
        description="A test repo",
        collected_at="2026-12-03T20:11:50+08:00",
        run_id="20261203T201150-ffcb8245",
    )


def _read_records(path: Path) -> list[dict]:
    """读取 JSONL 运行日志为字典列表。"""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TestWriteRunLog:
    """``_write_run_log`` 的追加与容错行为。"""

    def test_appends_one_json_line_per_call(self, tmp_path: Path, monkeypatch) -> None:
        """多次调用逐行追加，字段保持 JSON 编码。"""
        monkeypatch.setattr(pp, "_LOGS_DIR", tmp_path / "logs")
        monkeypatch.setattr(pp, "_today_compact", lambda: "20261203")
        pp._write_run_log({"run_id": "r1"})
        pp._write_run_log({"run_id": "r2", "status": "ok"})
        records = _read_records(tmp_path / "logs" / "run_20261203.jsonl")
        assert records == [{"run_id": "r1"}, {"run_id": "r2", "status": "ok"}]

    def test_write_failure_does_not_raise(self, tmp_path: Path, monkeypatch) -> None:
        """日志目录不可写时仅告警，不向调用方抛错。"""
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        monkeypatch.setattr(pp, "_LOGS_DIR", blocker / "logs")
        monkeypatch.setattr(pp, "_today_compact", lambda: "20261203")
        pp._write_run_log({"run_id": "r1"})


class TestRunPipelineRunLog:
    """``run_pipeline`` 各退出点都写运行摘要。"""

    def _run(self, tmp_path: Path, monkeypatch, items: list[pp.CollectedItem]) -> int:
        """以假采集器执行 dry-run 流水线。

        Args:
            tmp_path: pytest 临时目录，用作日志目录。
            monkeypatch: pytest 夹具。
            items: 假采集器返回的条目。

        Returns:
            流水线退出码。
        """
        monkeypatch.setattr(pp, "_LOGS_DIR", tmp_path)
        monkeypatch.setattr(pp, "_today_compact", lambda: "20261203")
        monkeypatch.setattr(pp, "_collect_github", lambda *a, **k: list(items))
        monkeypatch.setattr(pp, "_collect_rss", lambda *a, **k: [])
        return pp.run_pipeline(["github", "rss"], 10, True, {})

    def test_dry_run_records_counts(self, tmp_path: Path, monkeypatch) -> None:
        """dry-run 运行记录采集数与 dry_run 状态。"""
        code = self._run(tmp_path, monkeypatch, [_make_item()])
        assert code == 0
        records = _read_records(tmp_path / "run_20261203.jsonl")
        assert len(records) == 1
        record = records[0]
        assert record["status"] == "dry_run"
        assert record["collected"] == 1
        assert record["dry_run"] is True
        assert record["run_id"]
        assert record["duration_seconds"] >= 0

    def test_no_items_records_status(self, tmp_path: Path, monkeypatch) -> None:
        """没有采集到内容时记录 ``no_items`` 状态。"""
        code = self._run(tmp_path, monkeypatch, [])
        assert code == 0
        records = _read_records(tmp_path / "run_20261203.jsonl")
        assert records[0]["status"] == "no_items"
        assert records[0]["collected"] == 0
