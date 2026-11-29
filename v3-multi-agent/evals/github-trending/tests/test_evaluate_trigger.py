"""github-trending 触发评测的单元测试。

运行：

    python -m unittest discover -s evals/github-trending/tests -v
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parent.parent / "evaluate_trigger.py"
_SPEC = importlib.util.spec_from_file_location("evaluate_trigger", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
evalmod = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = evalmod
_SPEC.loader.exec_module(evalmod)

_DATASET = Path(__file__).resolve().parent.parent / "trigger_cases.json"
_SKILL = (
    Path(__file__).resolve().parents[3] / ".opencode/skills/github-trending/SKILL.md"
)


def _pred(case_id: str, should: bool, predicted: bool) -> object:
    case = evalmod.Case(case_id, "x", should)
    return evalmod.Prediction(
        case=case, predicted=predicted, correct=should == predicted
    )


class LoadTest(unittest.TestCase):
    def test_dataset_balanced(self) -> None:
        cases = evalmod.load_cases(_DATASET)
        positives = [c for c in cases if c.should_trigger]
        negatives = [c for c in cases if not c.should_trigger]
        self.assertEqual(len(cases), 26)
        self.assertEqual(len(positives), 13)
        self.assertEqual(len(negatives), 13)

    def test_skill_description(self) -> None:
        description = evalmod.load_skill_description(_SKILL)
        self.assertIn("trending", description.lower())


class HeuristicTest(unittest.TestCase):
    def test_positive(self) -> None:
        self.assertTrue(
            evalmod.heuristic_should_trigger(
                "", "抓一下今天 GitHub trending 的 AI 项目"
            )
        )

    def test_negative(self) -> None:
        self.assertFalse(evalmod.heuristic_should_trigger("", "配置 GitHub Actions"))

    def test_dataset_accuracy(self) -> None:
        cases = evalmod.load_cases(_DATASET)
        predictions = evalmod.evaluate(cases, evalmod.heuristic_should_trigger, "")
        metrics = evalmod.compute_metrics(predictions)
        self.assertGreaterEqual(metrics["accuracy"], 0.9)


class MetricsTest(unittest.TestCase):
    def test_confusion(self) -> None:
        rows = [
            _pred("1", True, True),
            _pred("2", True, False),
            _pred("3", False, True),
            _pred("4", False, False),
        ]
        metrics = evalmod.compute_metrics(rows)
        self.assertEqual(metrics["tp"], 1)
        self.assertEqual(metrics["fn"], 1)
        self.assertEqual(metrics["fp"], 1)
        self.assertEqual(metrics["tn"], 1)
        self.assertEqual(metrics["accuracy"], 0.5)


class MainTest(unittest.TestCase):
    def test_heuristic_gate_passes(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = evalmod.main(["--judge", "heuristic", "--json"])
        self.assertEqual(code, 0)
        metrics = json.loads(buffer.getvalue())
        self.assertGreaterEqual(metrics["accuracy"], 0.9)
        self.assertEqual(metrics["judge"], "heuristic")


if __name__ == "__main__":
    unittest.main()
