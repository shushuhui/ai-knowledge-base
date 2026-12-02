"""多 Agent LLM 调用成本守卫。

提供三重保护机制：

- :meth:`CostGuard.record`：逐次记录各节点 LLM 调用的 Token 用量与成本。
- :meth:`CostGuard.check`：接近预算时返回预警；超出总预算 ``budget_yuan``
  或每日预算 ``daily_budget`` 时抛出 :class:`BudgetExceededError`，
  当日调用次数超过 ``max_calls`` 熔断上限时抛出
  :class:`CallLimitExceededError`。
- :meth:`CostGuard.get_report` / :meth:`CostGuard.save_report`：按节点汇总
  成本并落盘为 JSON。

直接运行本文件可执行内置自检：

.. code-block:: console

    uv run python tests/cost_guard.py
"""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOKEN_UNIT = 1_000_000
SHANGHAI_TZ = timezone(timedelta(hours=8))
DEFAULT_REPORT_PATH = (
    Path(__file__).resolve().parent.parent / "exports" / "cost_report.json"
)

__all__ = [
    "BudgetExceededError",
    "CallLimitExceededError",
    "CostGuard",
    "CostRecord",
]


class BudgetExceededError(RuntimeError):
    """累计成本超出预算时抛出。

    Attributes:
        total_cost: 已发生的总成本（元）。
        budget: 预算上限（元）。
        usage_ratio: 已用预算比例。
    """

    def __init__(
        self,
        total_cost: float,
        budget: float,
        message: str | None = None,
    ) -> None:
        self.total_cost = total_cost
        self.budget = budget
        self.usage_ratio = total_cost / budget if budget > 0 else math.inf
        super().__init__(
            message
            or (
                f"预算超限：已花费 {total_cost:.4f} 元，"
                f"超出预算 {budget:.4f} 元（已用 {self.usage_ratio:.1%}）"
            )
        )


class CallLimitExceededError(BudgetExceededError):
    """当日 LLM 调用次数超过熔断上限时抛出。

    继承 :class:`BudgetExceededError`，既有捕获预算超限的调用方
    无需改动即可同时拦截调用次数熔断。

    Attributes:
        calls: 当日已发生的调用次数。
        max_calls: 调用次数熔断上限。
    """

    def __init__(self, calls: int, max_calls: int) -> None:
        self.calls = calls
        self.max_calls = max_calls
        super().__init__(
            float(calls),
            float(max_calls),
            message=(
                f"调用次数熔断：当日已调用 {calls} 次，"
                f"超过上限 {max_calls} 次（已用 {calls / max_calls:.1%}）"
            ),
        )


@dataclass(slots=True)
class CostRecord:
    """单次 LLM 调用的成本记录。

    Attributes:
        timestamp: 调用发生时间，ISO 8601、``+08:00``。
        node_name: 发起调用的流水线节点名。
        prompt_tokens: 输入 Token 数。
        completion_tokens: 输出 Token 数。
        cost_yuan: 本次调用成本（元）。
        model: 模型名，未知时为空字符串。
    """

    timestamp: str
    node_name: str
    prompt_tokens: int
    completion_tokens: int
    cost_yuan: float
    model: str = ""

    @property
    def total_tokens(self) -> int:
        """返回本次调用的总 Token 数。"""
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化的字典。

        Returns:
            包含全部字段及 ``total_tokens`` 的字典。
        """
        return {
            "timestamp": self.timestamp,
            "node_name": self.node_name,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_yuan": self.cost_yuan,
            "model": self.model,
        }


def _parse_token_count(usage: Mapping[str, Any], key: str) -> int:
    """从用量字典中提取非负整数 Token 数。

    Args:
        usage: 单次调用用量，形如 ``{"prompt_tokens": 12, ...}``。
        key: 需读取的字段名。

    Returns:
        Token 数；字段缺失时返回 ``0``。

    Raises:
        TypeError: 字段存在但不是整数。
        ValueError: 字段为负数。
    """
    value = usage.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} 必须是非负整数，实际为 {value!r}")
    if value < 0:
        raise ValueError(f"{key} 不能为负数，实际为 {value}")
    return value


class CostGuard:
    """多 Agent LLM 调用预算守卫。

    三重熔断：总预算 ``budget_yuan``、每日预算 ``daily_budget``
    与每日调用次数 ``max_calls``。每日计数按 ``Asia/Shanghai``
    自然日滚动，跨日自动清零。

    Args:
        budget_yuan: 总预算（元），必须大于 0。
        daily_budget: 每日预算（元），必须大于 0；``None`` 表示不限。
        max_calls: 每日调用次数熔断上限，必须大于 0；``None`` 表示不限。
        alert_threshold: 预警阈值，已用比例达到该值时状态为 ``warning``，
            取值范围 ``(0, 1]``。
        input_price_per_million: 输入 Token 单价（元 / 百万 Token）。
        output_price_per_million: 输出 Token 单价（元 / 百万 Token）。

    Raises:
        ValueError: 任一参数越界。
        TypeError: ``max_calls`` 不是整数。
    """

    def __init__(
        self,
        budget_yuan: float = 1.0,
        daily_budget: float | None = None,
        max_calls: int | None = None,
        alert_threshold: float = 0.8,
        input_price_per_million: float = 1.0,
        output_price_per_million: float = 2.0,
    ) -> None:
        if budget_yuan <= 0:
            raise ValueError("budget_yuan 必须大于 0")
        if daily_budget is not None and daily_budget <= 0:
            raise ValueError("daily_budget 必须大于 0")
        if max_calls is not None:
            if isinstance(max_calls, bool) or not isinstance(max_calls, int):
                raise TypeError("max_calls 必须是整数")
            if max_calls <= 0:
                raise ValueError("max_calls 必须大于 0")
        if not 0 < alert_threshold <= 1:
            raise ValueError("alert_threshold 必须位于 (0, 1] 区间")
        if input_price_per_million < 0 or output_price_per_million < 0:
            raise ValueError("Token 单价不能为负数")

        self.budget_yuan = float(budget_yuan)
        self.daily_budget = float(daily_budget) if daily_budget is not None else None
        self.max_calls = max_calls
        self.alert_threshold = float(alert_threshold)
        self.input_price_per_million = float(input_price_per_million)
        self.output_price_per_million = float(output_price_per_million)

        self.records: list[CostRecord] = []
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cost_yuan = 0.0
        self._day = datetime.now(SHANGHAI_TZ).date().isoformat()
        self.daily_cost_yuan = 0.0
        self.daily_calls = 0
        self._lock = threading.Lock()

    def _roll_day(self) -> None:
        """跨自然日时清零每日计数。

        调用方须已持有 ``self._lock``。
        """
        today = datetime.now(SHANGHAI_TZ).date().isoformat()
        if today != self._day:
            logger.info(
                "每日成本计数清零：%s -> %s（昨日 %.4f 元 / %d 次）",
                self._day,
                today,
                self.daily_cost_yuan,
                self.daily_calls,
            )
            self._day = today
            self.daily_cost_yuan = 0.0
            self.daily_calls = 0

    def _calculate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        """按单价计算一次调用的成本。

        Args:
            prompt_tokens: 输入 Token 数。
            completion_tokens: 输出 Token 数。

        Returns:
            本次调用成本（元）。
        """
        prompt_cost = prompt_tokens / TOKEN_UNIT * self.input_price_per_million
        completion_cost = completion_tokens / TOKEN_UNIT * self.output_price_per_million
        return prompt_cost + completion_cost

    def record(
        self,
        node_name: str,
        usage: Mapping[str, Any],
        model: str = "",
    ) -> CostRecord:
        """记录一次 LLM 调用的 Token 用量。

        Args:
            node_name: 发起调用的节点名。
            usage: 用量字典，至少支持 ``prompt_tokens`` 与
                ``completion_tokens`` 两个字段。
            model: 模型名，可选。

        Returns:
            新增的 :class:`CostRecord`。

        Raises:
            TypeError: ``usage`` 不是映射，或 Token 字段不是整数。
            ValueError: 节点名为空，或 Token 字段为负数。
        """
        if not isinstance(usage, Mapping):
            raise TypeError("usage 必须是包含 Token 用量的映射")
        if not str(node_name).strip():
            raise ValueError("node_name 不能为空")

        prompt_tokens = _parse_token_count(usage, "prompt_tokens")
        completion_tokens = _parse_token_count(usage, "completion_tokens")
        cost_yuan = self._calculate_cost(prompt_tokens, completion_tokens)
        record = CostRecord(
            timestamp=datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
            node_name=node_name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_yuan=cost_yuan,
            model=model,
        )

        with self._lock:
            self._roll_day()
            self.records.append(record)
            self.total_prompt_tokens += prompt_tokens
            self.total_completion_tokens += completion_tokens
            self.total_cost_yuan += cost_yuan
            self.daily_cost_yuan += cost_yuan
            self.daily_calls += 1
            total_cost = self.total_cost_yuan

        logger.debug(
            "记录 LLM 用量：node=%s model=%s prompt=%d completion=%d "
            "cost=%.6f 累计=%.6f",
            node_name,
            model or "-",
            prompt_tokens,
            completion_tokens,
            cost_yuan,
            total_cost,
        )
        return record

    def _status_for(
        self,
        total_cost: float,
        daily_cost: float,
    ) -> tuple[str, float, float]:
        """根据累计成本与当日成本推导状态与已用比例。

        Args:
            total_cost: 累计成本（元）。
            daily_cost: 当日成本（元）。

        Returns:
            ``(status, usage_ratio, daily_usage_ratio)``，status 为
            ``ok`` / ``warning`` / ``exceeded``，取总预算与日预算
            两个维度中更严重的一侧。
        """
        usage_ratio = total_cost / self.budget_yuan
        daily_ratio = (
            daily_cost / self.daily_budget if self.daily_budget is not None else 0.0
        )
        exceeded = total_cost > self.budget_yuan or (
            self.daily_budget is not None and daily_cost > self.daily_budget
        )
        if exceeded:
            return "exceeded", usage_ratio, daily_ratio
        if max(usage_ratio, daily_ratio) >= self.alert_threshold:
            return "warning", usage_ratio, daily_ratio
        return "ok", usage_ratio, daily_ratio

    def check(self) -> dict[str, Any]:
        """检查当前预算与调用次数熔断状态。

        Returns:
            包含 ``status``、``total_cost``、``budget``、``usage_ratio``
            与 ``message`` 的字典；status 为 ``ok`` 或 ``warning``。
            另含 ``daily_cost``、``daily_budget``、``daily_usage_ratio``、
            ``daily_calls`` 与 ``max_calls`` 每日维度字段。

        Raises:
            BudgetExceededError: 累计成本或当日成本已超出预算。
            CallLimitExceededError: 当日调用次数已超过熔断上限
                （:class:`BudgetExceededError` 的子类）。
        """
        with self._lock:
            self._roll_day()
            total_cost = self.total_cost_yuan
            daily_cost = self.daily_cost_yuan
            daily_calls = self.daily_calls

        if total_cost > self.budget_yuan:
            raise BudgetExceededError(total_cost, self.budget_yuan)
        if self.daily_budget is not None and daily_cost > self.daily_budget:
            raise BudgetExceededError(
                daily_cost,
                self.daily_budget,
                message=(
                    f"日预算超限：今日已花费 {daily_cost:.4f} 元，"
                    f"超出日预算 {self.daily_budget:.4f} 元"
                    f"（已用 {daily_cost / self.daily_budget:.1%}）"
                ),
            )
        if self.max_calls is not None and daily_calls > self.max_calls:
            raise CallLimitExceededError(daily_calls, self.max_calls)

        status, usage_ratio, daily_ratio = self._status_for(total_cost, daily_cost)
        label = "预警" if status == "warning" else "正常"
        message = (
            f"预算{label}：已使用 {usage_ratio:.1%}"
            f"（{total_cost:.4f}/{self.budget_yuan:.2f} 元）"
        )
        if self.daily_budget is not None:
            message += (
                f"；今日 {daily_cost:.4f}/{self.daily_budget:.2f} 元"
                f"（{daily_ratio:.1%}），{daily_calls} 次调用"
            )
        return {
            "status": status,
            "total_cost": total_cost,
            "budget": self.budget_yuan,
            "usage_ratio": usage_ratio,
            "message": message,
            "daily_cost": daily_cost,
            "daily_budget": self.daily_budget,
            "daily_usage_ratio": daily_ratio,
            "daily_calls": daily_calls,
            "max_calls": self.max_calls,
        }

    def get_report(self) -> dict[str, Any]:
        """生成按节点分组的成本报告。

        Returns:
            含全局汇总、状态与 ``nodes`` 分组统计的字典；
            另含 ``daily_budget_yuan``、``daily_cost_yuan``、
            ``daily_calls`` 与 ``max_calls`` 每日维度字段。
        """
        with self._lock:
            self._roll_day()
            records = list(self.records)
            total_prompt_tokens = self.total_prompt_tokens
            total_completion_tokens = self.total_completion_tokens
            total_cost = self.total_cost_yuan
            daily_cost = self.daily_cost_yuan
            daily_calls = self.daily_calls

        nodes: dict[str, dict[str, Any]] = {}
        for record in records:
            node = nodes.setdefault(
                record.node_name,
                {
                    "calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "cost_yuan": 0.0,
                },
            )
            node["calls"] += 1
            node["prompt_tokens"] += record.prompt_tokens
            node["completion_tokens"] += record.completion_tokens
            node["total_tokens"] += record.total_tokens
            node["cost_yuan"] += record.cost_yuan

        status, usage_ratio, daily_ratio = self._status_for(total_cost, daily_cost)
        return {
            "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
            "budget_yuan": self.budget_yuan,
            "alert_threshold": self.alert_threshold,
            "total_calls": len(records),
            "total_prompt_tokens": total_prompt_tokens,
            "total_completion_tokens": total_completion_tokens,
            "total_tokens": total_prompt_tokens + total_completion_tokens,
            "total_cost_yuan": total_cost,
            "usage_ratio": usage_ratio,
            "status": status,
            "daily_budget_yuan": self.daily_budget,
            "daily_cost_yuan": daily_cost,
            "daily_usage_ratio": daily_ratio,
            "daily_calls": daily_calls,
            "max_calls": self.max_calls,
            "nodes": nodes,
        }

    def save_report(self, path: str | Path | None = None) -> Path:
        """把成本报告保存为 JSON 文件。

        Args:
            path: 目标文件路径；为 ``None`` 时写入 ``exports/cost_report.json``。

        Returns:
            实际写入的文件路径。
        """
        target = Path(path) if path is not None else DEFAULT_REPORT_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.get_report(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        logger.info("成本报告已保存至 %s", target)
        return target


def _verify_cost_tracking() -> None:
    """验证 record 后累计 Token 与成本计算正确。"""
    guard = CostGuard(
        budget_yuan=10.0,
        input_price_per_million=1.0,
        output_price_per_million=2.0,
    )
    record = guard.record(
        "analyzer",
        {"prompt_tokens": 1_000, "completion_tokens": 500},
        model="deepseek-chat",
    )
    expected_cost = 1_000 / TOKEN_UNIT * 1.0 + 500 / TOKEN_UNIT * 2.0

    assert record.total_tokens == 1_500, record.total_tokens
    assert record.model == "deepseek-chat", record.model
    assert guard.total_prompt_tokens == 1_000, guard.total_prompt_tokens
    assert guard.total_completion_tokens == 500, guard.total_completion_tokens
    assert math.isclose(guard.total_cost_yuan, expected_cost, rel_tol=1e-12), (
        guard.total_cost_yuan
    )
    assert guard.check()["status"] == "ok"
    logger.info(
        "成本追踪验证通过：prompt=%d completion=%d cost=%.6f 元",
        guard.total_prompt_tokens,
        guard.total_completion_tokens,
        guard.total_cost_yuan,
    )


def _verify_budget_exceeded() -> None:
    """验证超出预算时 check 抛出 BudgetExceededError。"""
    guard = CostGuard(
        budget_yuan=0.001,
        input_price_per_million=1.0,
        output_price_per_million=2.0,
    )
    guard.record("collector", {"prompt_tokens": 2_000, "completion_tokens": 0})

    try:
        guard.check()
    except BudgetExceededError as exc:
        assert math.isclose(exc.total_cost, 0.002, rel_tol=1e-12), exc.total_cost
        assert exc.budget == 0.001, exc.budget
        assert math.isclose(exc.usage_ratio, 2.0, rel_tol=1e-12), exc.usage_ratio
        logger.info("预算超限检测通过：%s", exc)
    else:
        raise AssertionError("check() 未在预算超限时抛出 BudgetExceededError")


def _verify_warning_threshold() -> None:
    """验证已用比例达到阈值时 check 返回 warning。"""
    guard = CostGuard(
        budget_yuan=1.0,
        alert_threshold=0.8,
        input_price_per_million=1.0,
        output_price_per_million=2.0,
    )
    guard.record("organizer", {"prompt_tokens": 850_000, "completion_tokens": 0})

    status = guard.check()
    assert status["status"] == "warning", status["status"]
    assert math.isclose(status["usage_ratio"], 0.85, rel_tol=1e-12), status[
        "usage_ratio"
    ]
    assert math.isclose(status["total_cost"], 0.85, rel_tol=1e-12), status["total_cost"]
    logger.info("预警阈值触发通过：%s", status["message"])


def _verify_daily_budget_exceeded() -> None:
    """验证超出日预算时 check 抛出 BudgetExceededError。"""
    guard = CostGuard(
        budget_yuan=10.0,
        daily_budget=0.001,
        input_price_per_million=1.0,
        output_price_per_million=2.0,
    )
    guard.record("analyzer", {"prompt_tokens": 2_000, "completion_tokens": 0})

    try:
        guard.check()
    except BudgetExceededError as exc:
        assert not isinstance(exc, CallLimitExceededError), type(exc)
        assert exc.budget == 0.001, exc.budget
        assert "日预算" in str(exc), exc
        logger.info("日预算熔断检测通过：%s", exc)
    else:
        raise AssertionError("check() 未在日预算超限时抛出 BudgetExceededError")


def _verify_max_calls_exceeded() -> None:
    """验证超过每日调用上限时 check 抛出 CallLimitExceededError。"""
    guard = CostGuard(budget_yuan=10.0, max_calls=2)
    for _ in range(3):
        guard.record("analyzer", {"prompt_tokens": 10, "completion_tokens": 0})

    try:
        guard.check()
    except CallLimitExceededError as exc:
        assert isinstance(exc, BudgetExceededError), type(exc)
        assert exc.calls == 3, exc.calls
        assert exc.max_calls == 2, exc.max_calls
        logger.info("调用次数熔断检测通过：%s", exc)
    else:
        raise AssertionError("check() 未在调用次数超限时抛出 CallLimitExceededError")


def _verify_daily_rollover() -> None:
    """验证跨自然日后每日计数清零而总累计不变。"""
    guard = CostGuard(budget_yuan=10.0, daily_budget=1.0, max_calls=5)
    guard.record("analyzer", {"prompt_tokens": 1_000, "completion_tokens": 500})

    guard._day = "2000-01-01"  # noqa: SLF001  # 自检内模拟跨日
    guard.record("analyzer", {"prompt_tokens": 1_000, "completion_tokens": 500})

    assert guard.daily_calls == 1, guard.daily_calls
    expected_daily = 1_000 / TOKEN_UNIT * 1.0 + 500 / TOKEN_UNIT * 2.0
    assert math.isclose(guard.daily_cost_yuan, expected_daily, rel_tol=1e-12), (
        guard.daily_cost_yuan
    )
    assert guard.total_cost_yuan > guard.daily_cost_yuan, guard.total_cost_yuan
    logger.info(
        "每日计数清零验证通过：daily=%.6f 元 total=%.6f 元",
        guard.daily_cost_yuan,
        guard.total_cost_yuan,
    )


def _verify_report_and_save() -> None:
    """验证按节点分组报告与 JSON 落盘。"""
    guard = CostGuard(budget_yuan=1.0)
    guard.record("collector", {"prompt_tokens": 1_000, "completion_tokens": 100})
    guard.record("analyzer", {"prompt_tokens": 2_000, "completion_tokens": 200})
    guard.record("analyzer", {"prompt_tokens": 3_000, "completion_tokens": 300})

    report = guard.get_report()
    assert report["total_calls"] == 3, report["total_calls"]
    assert report["nodes"]["collector"]["calls"] == 1
    assert report["nodes"]["analyzer"]["calls"] == 2
    assert report["nodes"]["analyzer"]["prompt_tokens"] == 5_000
    assert report["status"] == "ok", report["status"]

    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        target = guard.save_report(Path(tmp_dir) / "cost_report.json")
        assert target.exists(), target
        saved = json.loads(target.read_text(encoding="utf-8"))
        assert saved["total_calls"] == 3
        assert saved["nodes"]["analyzer"]["total_tokens"] == 5_500
    logger.info("报告生成与保存验证通过")


def main() -> int:
    """执行内置自检。

    Returns:
        进程退出码，全部通过时为 ``0``。
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    _verify_cost_tracking()
    _verify_budget_exceeded()
    _verify_warning_threshold()
    _verify_daily_budget_exceeded()
    _verify_max_calls_exceeded()
    _verify_daily_rollover()
    _verify_report_and_save()
    logger.info("全部成本守卫测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
