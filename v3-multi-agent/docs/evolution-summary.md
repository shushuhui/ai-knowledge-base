# 三周进化总结 · V1 → V2 → V3

本文回顾 AI 知识库助手从「能跑」到「能自动跑」再到「能上生产」的三周演进，并给出每项能力对应的代码位置。

## 总览

| 维度 | V1 (Week 1) | V2 (Week 2) | V3 (Week 3) |
| --- | --- | --- | --- |
| 形态 | 手动 + OpenCode | 自动化流水线 | 多 Agent 协作 + 生产保护 |
| 核心 | Agent + Skill | Pipeline + Hooks | LangGraph 7 节点 + Plan/Review/Revise |
| 触发 | 手动触发 | CI/CD 定时触发 | 条件路由 + 审核循环 + Human-flag 兜底 |
| 质量 | 无质量控制 | 格式校验 + 评分 | Reviewer 5 维加权 + Eval 测试 |
| 成本 | 无成本意识 | `cost_tracker` | CostGuard 预算熔断（接入 `model_client`） |
| 安全 | — | — | Security 注入拦截 + PII 掩码（接入 collect/organize） |
| 口号 | 「能跑」 | 「能自动跑」 | 「能上生产」 |

## Week 1 (V1) — 手动 + OpenCode

- 角色与技能：`.opencode/agents/{collector,analyzer,organizer}.md`、`.opencode/skills/{github-trending,tech-summary}/SKILL.md`。
- 手动流程产出留在 `knowledge/articles/`（97 篇）与 `knowledge/raw/`（8 个快照）。
- 定位：验证「采集 → 分析 → 整理」链路可行，无质量门禁、无成本意识。

## Week 2 (V2) — 自动��流水线

- 统一模型客户端：`pipeline/model_client.py`（多 provider + token 成本统计）。
- 四步流水线：`pipeline/pipeline.py` — `collect → _analyze_items → _organize → _save_articles`（`run_pipeline`，pipeline.py:1178）。
- 质量校验：`hooks/validate_json.py`、`hooks/check_quality.py`（格式 + 评分）。
- 定时触发：`.github/workflows/daily-collect.yml`（`working-directory: v3-multi-agent`）。
- 定位：无人值守地「自动跑」，但仍为单链路、无审核协作、无硬性成本/安全边界。

## Week 3 (V3) — 多 Agent 协作 + 生产保护

- 状态契约：`workflows/state.py` 的 `KBState`（9 字段：`plan`、`sources`、`analyses`、`articles`、`review_feedback`、`review_passed`、`iteration`、`needs_human_review`、`cost_tracker`）。
- 分工节点：`workflows/{planner,collector,analyzer,reviewer,reviser,organizer,human_flag}.py` 七个 Agent 各一文件。
- 图编排：`workflows/graph.py` — 7 节点 + 审核循环（`revise → review`）+ 3 路条件边（`route_after_review → organize / revise / human_flag`）。
- 质量：`workflows/reviewer.py` 五维加权评分；`tests/eval_test.py` 评估测试（结构 / 分析 / LLM-as-Judge）。
- 成本防护：`tests/cost_guard.py` 的 `CostGuard` + `BudgetExceededError`，在 `workflows/model_client.py` 的 `chat()` 后 `record()` 并 `check()`。
- 安全防护：`tests/security.py` 的注入检测、PII 掩码、限流、审计；接入 `collector.py:207`（入口 `sanitize_input`）与 `organizer.py:223`（出口 `filter_output`）。
- 兜底：`workflows/human_flag.py` 将异常条目落盘 `knowledge/pending_review/`。
- 定位：具备审核循环、成本熔断与安全防护，达到「能上生产」。

## 验证结论

- 端到端（默认预算）跑通：planner → collect 10 → analyze 10/10 → review 第 1 轮通过（加权 7.00）→ organize 保留 5 篇，成本 0.0182 / 1.00 元（1.8%，11 次调用），`status=ok`。
- 熔断（`BUDGET_YUAN=0.001`）：首条分析后触发 `BudgetExceededError`，退出码 1，`knowledge/cost-report.json` 记为 `status=exceeded`（153.2%）。

一句话收尾：**V1 能跑 → V2 能自动跑 → V3 能上生产。**
