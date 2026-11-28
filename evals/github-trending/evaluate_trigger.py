"""github-trending 技能触发评测。

从技能 frontmatter 读取 `description`，对 `trigger_cases.json` 中的正/负例逐条
判定是否应触发该技能，并与人工标注比对，输出 accuracy / precision / recall。

判定器有两种：

- ``heuristic``：离线关键词代理，用于冒烟，**不代表真实模型触发率**。
- ``llm``：调用 OpenAI 兼容 Chat Completions 接口做语义路由，需
  ``LLM_API_KEY`` / ``LLM_BASE_URL`` / ``LLM_MODEL``。这是正式指标。

当 accuracy 低于阈值（默认 0.9）时退出码为 1。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES = Path(__file__).resolve().parent / "trigger_cases.json"
DEFAULT_SKILL = REPO_ROOT / ".opencode/skills/github-trending/SKILL.md"
DEFAULT_THRESHOLD = 0.9
LLM_TIMEOUT_SECONDS = 30.0

_POSITIVE_CUES = (
    "采集",
    "抓取",
    "拉一份",
    "拉取",
    "跑一遍",
    "跑一下",
    "热门",
    "trending",
    "top 50",
    "top50",
    "技能",
    "仓库",
    "项目",
)
_NEGATIVE_CUES = (
    "写一个",
    "写个",
    "写一段",
    "写文档",
    "总结",
    "解释",
    "修复",
    "报错",
    "配置",
    "部署",
    "发到",
    "推送",
    "readme",
    "github actions",
    "hacker news",
    "token",
    "限速",
    "打标签",
    "汇总",
    "推荐",
    "git push",
    "书",
)
_AI_TERMS = (
    r"\bai\b",
    r"\bllm\b",
    r"\bagents?\b",
    r"\bml\b",
    "机器学习",
    "开源项目",
)
_SYSTEM_PROMPT = "你是技能路由判定器。只输出 YES 或 NO，不要解释。"

Judge = Callable[[str, str], bool]


@dataclass(frozen=True)
class Case:
    """单条触发评测样例。

    Attributes:
        id: 样例标识。
        prompt: 用户请求文本。
        should_trigger: 人工标注，是否应触发技能。
        note: 备注。
    """

    id: str
    prompt: str
    should_trigger: bool
    note: str = ""


@dataclass(frozen=True)
class Prediction:
    """单条样例的判定结果。

    Attributes:
        case: 原始样例。
        predicted: 判定器给出的是否触发。
        correct: 是否与人工标注一致。
    """

    case: Case
    predicted: bool
    correct: bool


def load_skill_description(path: Path) -> str:
    """读取 SKILL.md frontmatter 中的 ``description``。

    Args:
        path: SKILL.md 路径。

    Returns:
        技能描述文本。

    Raises:
        ValueError: 缺少 frontmatter 或 description。
    """
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ValueError(f"缺少 frontmatter: {path}")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise ValueError(f"frontmatter 未闭合: {path}")
    data = yaml.safe_load(parts[1]) or {}
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"缺少 description: {path}")
    return description.strip()


def load_cases(path: Path) -> list[Case]:
    """读取并校验触发评测样例。

    Args:
        path: 样例 JSON 路径。

    Returns:
        样例列表。

    Raises:
        ValueError: 结构非法或存在重复 id。
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError(f"cases 为空或不是数组: {path}")
    cases: list[Case] = []
    seen: set[str] = set()
    for raw in raw_cases:
        if not isinstance(raw, dict):
            raise ValueError(f"样例不是对象: {raw!r}")
        case_id = raw.get("id")
        prompt = raw.get("prompt")
        should_trigger = raw.get("should_trigger")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError(f"id 非法: {raw!r}")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"prompt 非法: {raw!r}")
        if not isinstance(should_trigger, bool):
            raise ValueError(f"should_trigger 非布尔: {raw!r}")
        if case_id in seen:
            raise ValueError(f"重复 id: {case_id}")
        seen.add(case_id)
        note = raw.get("note", "")
        cases.append(
            Case(case_id, prompt.strip(), should_trigger, str(note))
        )
    return cases


def heuristic_should_trigger(description: str, prompt: str) -> bool:
    """离线关键词代理判定。

    先要求命中采集意图词，再用负向词否决，最后要求命中 AI 词或 `trending`。
    ``description`` 参数保留以对齐判定器签名。

    Args:
        description: 技能描述（本代理未使用）。
        prompt: 用户请求文本。

    Returns:
        代理认为是否应触发。
    """
    del description
    text = prompt.lower()
    if not any(cue in text for cue in _POSITIVE_CUES):
        return False
    if any(cue in text for cue in _NEGATIVE_CUES):
        return False
    if any(re.search(term, text) for term in _AI_TERMS):
        return True
    return "trending" in text


def make_llm_judge() -> Judge:
    """构造基于 Chat Completions 的语义判定器。

    Returns:
        判定函数 ``(description, prompt) -> bool``。

    Raises:
        RuntimeError: 缺少 ``LLM_API_KEY``。
    """
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("使用 --judge llm 需设置环境变量 LLM_API_KEY")
    base_url = os.environ.get("LLM_BASE_URL", "https://api.deepseek.com")
    model = os.environ.get("LLM_MODEL", "deepseek-chat")
    endpoint = f"{base_url.rstrip('/')}/chat/completions"

    def judge(description: str, prompt: str) -> bool:
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 3,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"技能描述：{description}\n\n"
                        f"用户请求：{prompt}\n\n"
                        "是否应加载该技能？只回答 YES 或 NO。"
                    ),
                },
            ],
        }
        response = httpx.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=LLM_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        answer = str(content).strip().upper()
        if answer.startswith("YES"):
            return True
        if answer.startswith("NO"):
            return False
        raise ValueError(f"无法解析判定结果: {content!r}")

    return judge


def evaluate(cases: list[Case], judge: Judge, description: str) -> list[Prediction]:
    """对全部样例运行判定器。

    Args:
        cases: 样例列表。
        judge: 判定函数。
        description: 技能描述。

    Returns:
        逐条判定结果。
    """
    return [
        Prediction(
            case=case,
            predicted=(predicted := judge(description, case.prompt)),
            correct=predicted == case.should_trigger,
        )
        for case in cases
    ]


def compute_metrics(predictions: list[Prediction]) -> dict[str, Any]:
    """计算 accuracy / precision / recall / F1 与混淆矩阵。

    Args:
        predictions: 逐条判定结果。

    Returns:
        指标字典。正类为 ``should_trigger=True``。
    """
    total = len(predictions)
    tp = sum(1 for p in predictions if p.case.should_trigger and p.predicted)
    fp = sum(1 for p in predictions if not p.case.should_trigger and p.predicted)
    fn = sum(1 for p in predictions if p.case.should_trigger and not p.predicted)
    tn = total - tp - fp - fn
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision + recall
        else 0.0
    )
    return {
        "total": total,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "accuracy": (tp + tn) / total if total else 0.0,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }


def _emit(text: str) -> None:
    """向 stdout 写 UTF-8 文本，规避 Windows GBK 编码问题。

    Args:
        text: 待输出文本。
    """
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(text)
        return
    buffer.write(text.encode("utf-8"))
    buffer.flush()


def format_report(metrics: dict[str, Any], predictions: list[Prediction]) -> str:
    """生成人类可读的评测报告。

    Args:
        metrics: 指标字典。
        predictions: 逐条判定结果。

    Returns:
        多行报告文本。
    """
    lines = [
        "=== github-trending trigger evaluation ===",
        f"cases: {metrics['total']}  "
        f"accuracy: {metrics['accuracy']:.3f}  "
        f"precision: {metrics['precision']:.3f}  "
        f"recall: {metrics['recall']:.3f}  "
        f"f1: {metrics['f1']:.3f}",
        f"confusion: tp={metrics['tp']} fp={metrics['fp']} "
        f"fn={metrics['fn']} tn={metrics['tn']}",
    ]
    mismatches = [p for p in predictions if not p.correct]
    if mismatches:
        lines.append("mismatches:")
        for item in mismatches:
            expected = "触发" if item.case.should_trigger else "不触发"
            actual = "触发" if item.predicted else "不触发"
            lines.append(
                f"  - {item.case.id} 期望={expected} 实际={actual} "
                f"prompt={item.case.prompt!r}"
            )
    else:
        lines.append("mismatches: none")
    return "\n".join(lines) + "\n"


def _build_judge(name: str) -> Judge:
    """按名称构造判定器。

    Args:
        name: ``heuristic`` 或 ``llm``。

    Returns:
        判定函数。
    """
    if name == "heuristic":
        return heuristic_should_trigger
    if name == "llm":
        return make_llm_judge()
    raise ValueError(f"未知判定器: {name}")


def main(argv: list[str] | None = None) -> int:
    """CLI 入口。

    Args:
        argv: 参数列表，默认读取命令行。

    Returns:
        0 表示达标；1 表示低于阈值；2 表示配置/运行错误。
    """
    parser = argparse.ArgumentParser(description="github-trending 触发评测")
    parser.add_argument(
        "--judge",
        choices=("heuristic", "llm"),
        default="heuristic",
        help="判定器；正式指标用 llm",
    )
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--skill", type=Path, default=DEFAULT_SKILL)
    parser.add_argument(
        "--json", action="store_true", help="仅输出指标 JSON"
    )
    parser.add_argument(
        "--no-gate", action="store_true", help="低于阈值也返回 0"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        description = load_skill_description(args.skill)
        cases = load_cases(args.cases)
        judge = _build_judge(args.judge)
        predictions = evaluate(cases, judge, description)
    except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
        logger.error("评测失败: %s", exc)
        return 2

    metrics = compute_metrics(predictions)
    metrics["judge"] = args.judge
    metrics["threshold"] = args.threshold
    if args.json:
        _emit(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n")
    else:
        _emit(format_report(metrics, predictions))

    if args.judge == "heuristic":
        logger.warning("heuristic 仅为离线冒烟代理，不代表真实模型触发率")
    if not args.no_gate and metrics["accuracy"] < args.threshold:
        logger.error(
            "accuracy %.3f 低于阈值 %.3f", metrics["accuracy"], args.threshold
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
