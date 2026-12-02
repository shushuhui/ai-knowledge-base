"""``patterns.planner`` 单元测试。

覆盖参数校验、计划解析、截断与降级回退。运行::

    python -m pytest tests/test_planner.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pytest

from patterns import planner
from pipeline.model_client import LLMError


def _fake_chat(text: str):
    """构造返回固定文本的假 chat 函数。

    Args:
        text: 假模型返回的原始文本。

    Returns:
        可替换 ``patterns.planner.chat`` 的函数。
    """

    def _chat(prompt: str, system: str | None = None) -> str:
        return text

    return _chat


def _fake_chat_raising(exc: Exception):
    """构造抛异常的假 chat 函数。

    Args:
        exc: 调用时抛出的异常。

    Returns:
        可替换 ``patterns.planner.chat`` 的函数。
    """

    def _chat(prompt: str, system: str | None = None) -> str:
        raise exc

    return _chat


def test_plan_rejects_empty_goal():
    """空目标抛 ValueError。"""
    with pytest.raises(ValueError):
        planner.plan("")
    with pytest.raises(ValueError):
        planner.plan("   ")


def test_plan_rejects_non_positive_max_steps():
    """max_steps 非正整数抛 ValueError。"""
    with pytest.raises(ValueError):
        planner.plan("调研 LangGraph", max_steps=0)


def test_plan_parses_valid_payload(monkeypatch):
    """合法计划被解析并为步骤补 id。"""
    payload = {
        "goal": "调研 LangGraph",
        "rationale": "先读后写，最后横向对比。",
        "steps": [
            {"title": "读文档", "detail": "通读官方文档"},
            {"title": "跑示例", "detail": "运行官方示例"},
        ],
    }
    monkeypatch.setattr(planner, "chat", _fake_chat(json.dumps(payload)))
    result = planner.plan("调研 LangGraph", max_steps=5)
    assert result["goal"] == "调研 LangGraph"
    assert result["rationale"] == "先读后写，最后横向对比。"
    assert [step["id"] for step in result["steps"]] == [1, 2]
    assert result["steps"][0]["title"] == "读文档"
    assert "warning" not in result


def test_plan_drops_invalid_steps(monkeypatch):
    """缺 title 或非字典的步骤被丢弃并告警。"""
    payload = {
        "goal": "写报告",
        "rationale": "逐步推进。",
        "steps": [
            {"title": "收集材料"},
            {"detail": "没有标题的步骤"},
            "不是字典",
            {"title": "成稿", "detail": "输出报告"},
        ],
    }
    monkeypatch.setattr(planner, "chat", _fake_chat(json.dumps(payload)))
    result = planner.plan("写报告")
    assert [step["title"] for step in result["steps"]] == ["收集材料", "成稿"]
    assert "丢弃" in result["warning"]


def test_plan_truncates_extra_steps(monkeypatch):
    """步骤数超过 max_steps 时截断并告警。"""
    payload = {
        "goal": "大目标",
        "rationale": "拆细一点。",
        "steps": [{"title": f"步骤{i}", "detail": ""} for i in range(10)],
    }
    monkeypatch.setattr(planner, "chat", _fake_chat(json.dumps(payload)))
    result = planner.plan("大目标", max_steps=3)
    assert len(result["steps"]) == 3
    assert "截断" in result["warning"]


def test_plan_parses_fenced_json(monkeypatch):
    """带 Markdown 代码围栏的输出也能解析。"""
    payload = {"goal": "g", "rationale": "r", "steps": [{"title": "s", "detail": "d"}]}
    fenced = f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```"
    monkeypatch.setattr(planner, "chat", _fake_chat(fenced))
    result = planner.plan("g")
    assert result["steps"][0]["title"] == "s"


def test_plan_falls_back_on_llm_error(monkeypatch):
    """LLM 调用失败时回退单步计划并告警。"""
    monkeypatch.setattr(planner, "chat", _fake_chat_raising(LLMError("boom")))
    result = planner.plan("紧急目标")
    assert result["steps"] == [{"id": 1, "title": "执行原始目标", "detail": "紧急目标"}]
    assert "回退" in result["warning"]


def test_plan_falls_back_on_unparseable_output(monkeypatch):
    """模型输出不是 JSON 时回退单步计划并告警。"""
    monkeypatch.setattr(planner, "chat", _fake_chat("完全不是 JSON"))
    result = planner.plan("紧急目标")
    assert len(result["steps"]) == 1
    assert "回退" in result["warning"]
