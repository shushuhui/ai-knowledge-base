# AI 知识库系统

> 基于多 Agent 协作的 AI 技术知识库——自动采集、智能分析、定时推送。

从 GitHub 与 Hacker News 采集 AI / LLM / Agent 动态，经多 Agent 分析为结构化知识条目，通过质量门禁后定时推送至 Telegram / 飞书。

## 1. 架构概览

```text
┌─ Agent 层 ─────────────────────────────────────────────────
│  OpenCode 三 Agent：collector（采集）/ analyzer（分析）/ organizer（整理）
│  patterns 三模式：Planner（规划）/ Router（路由）/ Supervisor（监督）
│  OpenClaw 知识库助手：Telegram 对话入口，读 knowledge/ 应答
└──────────────────────────────────────────────────────────
                            │
┌─ Pipeline 层 ──────────────────────────────────────────────
│  LangGraph 工作流（唯一运行时编排者，SqliteSaver 断点续跑）
│  plan → collect → analyze → gate（review / revise）→ distribute
│  CostGuard 预算熔断 · Security 注入拦截 / PII 掩码 · human_flag 兜底
└──────────────────────────────────────────────────────────
                            │
┌─ 工程层 ───────────────────────────────────────────────────
│  schema 数据契约 + validate 校验器 · pytest 单测 + eval 评测
│  Docker / compose 容器化 · GitHub Actions 定时采集
└──────────────────────────────────────────────────────────
                            │
┌─ 分发层 ───────────────────────────────────────────────────
│  Telegram Bot API · 飞书 lark-oapi · daily_digest 日报推送
│  质量门禁独立于分发 · article_id+channel 幂等重试 · dead-letter 告警
└──────────────────────────────────────────────────────────

数据流：采集（GitHub / Hacker News）→ 分析（DeepSeek）→ 门禁 → 分发（Telegram / 飞书）
```

## 2. 快速开始

```bash
# 1. 克隆仓库
git clone https://github.com/shushuhui/ai-knowledge-base.git
cd ai-knowledge-base/v4-production

# 2. 配置密钥
cp .env.example .env
# 编辑 .env：Telegram / 飞书 / LLM 密钥（清单见 v4-production/AGENTS.md §8）

# 3. 跑起来
docker compose up --build
# 构建镜像并试跑一次日报推送（镜像 CMD = daily_digest.py），
# Telegram 收到日报即成功
```

定时调度、大陆地域代理出海、镜像回滚见 [`v4-production/DEPLOY.md`](v4-production/DEPLOY.md)。

## 3. 目录结构

| 目录 | 说明 | 版本 |
| --- | --- | --- |
| `.opencode/` | OpenCode Agent 角色（collector / analyzer / organizer）与技能（github-trending / tech-summary） | V1 |
| `v3-multi-agent/pipeline/` | 自动化流水线与统一模型客户端（多 provider、成本统计） | V2 |
| `v3-multi-agent/workflows/` | LangGraph 7 节点多 Agent 工作流（plan→collect→analyze→review→revise→organize→human_flag） | V3 |
| `v3-multi-agent/patterns/` | 多 Agent 协作模式（Planner / Router / Supervisor） | V3 |
| `v3-multi-agent/tests/` | 单测 + eval 评测 + CostGuard + Security | V2–V3 |
| `v3-multi-agent/knowledge/` | 知识库真相源（raw 原始快照 / articles 条目） | V1–V3 |
| `v4-production/` | 生产自包含体：流水线 + 分发 + Bot + 容器化 | V4 |
| `v4-production/bot/` · `distribution/` | Telegram 知识库 Bot 与多渠道格式化 / 发布 | V4 |
| `v4-production/daily_digest.py` | 日报生成与定时推送入口 | V4 |
| `v4-production/openclaw/` | OpenClaw 知识库助手工作区（AGENTS / SOUL / skills / 配置模板） | V4 |
| `.github/workflows/` | 定时采集 CI（daily-collect / daily-collect-v4） | V2 / V4 |

数据契约见 `schema/article.schema.json` 与 `schema/raw.schema.json`；各版本演进详录见 [`v3-multi-agent/docs/evolution-summary.md`](v3-multi-agent/docs/evolution-summary.md)。

## 4. 技术栈

| 领域 | 选型 |
| --- | --- |
| 开发 Copilot | OpenCode（agents 定角色与权限，skills 定可复用流程） |
| 运行时编排 | LangGraph（条件路由 + 审核循环，**唯一**运行时编排者） |
| 大模型 | DeepSeek（`deepseek-chat`，主）/ Qwen（`qwen-plus`，备） |
| 容器与部署 | Docker + docker compose（腾讯云 CVM，见 DEPLOY.md） |
| 分发 | Telegram Bot API（`python-telegram-bot`）· 飞书（`lark-oapi`） |
| 采集 | GitHub Search API · Hacker News Firebase API |
| 存储 | JSON 文件为真相源 + SQLite 可重建索引 |

## 5. 版本历史

> V1 能跑 → V2 能自动跑 → V3 能上生产 → V4 上线交付。

| 版本 | 阶段 | 核心能力 |
| --- | --- | --- |
| **V1** | 手动 + OpenCode「能跑」 | 三 Agent 角色 + 采集 / 分析技能；验证「采集 → 分析 → 整理」链路（97 篇文章、8 个原始快照） |
| **V2** | 自动化流水线「能自动跑」 | 统一模型客户端（多 provider + token 成本统计）；四步流水线 collect → analyze → organize → save；hooks 格式 / 评分校验；CI 定时采集 |
| **V3** | 多 Agent 协作「能上生产」 | LangGraph 7 节点 + 审核循环 / 条件路由 / human 兜底；Reviewer 五维加权评分；CostGuard 预算熔断；Security 注入拦截 + PII 掩码；端到端实测 ¥0.0182 / 轮（11 次调用） |
| **V4** | 生产部署 | 自包含 v4-production；质量门禁独立于分发、幂等重试；Telegram / 飞书双渠道 + 日报 daily_digest；Docker 化 + 腾讯云部署手册；OpenClaw 知识库助手；daily-collect-v4 工作流 |

## 6. 月度成本估算

以 V3 端到端实测为锚点（¥0.0182 / 轮，11 次调用），按每日 1–3 轮采集分析外加日报、Bot 问答与重试余量估算：

| 项目 | 口径 | 月成本（估算） |
| --- | --- | --- |
| 大模型（DeepSeek API） | 实测锚点 × 30 天 + 日报 / 问答 / 兜底模型余量 | ¥1 – 10 |
| 服务器（腾讯云 1C1G） | CVM / 轻量；大陆地域需可出海代理 | ¥50 – 80 |
| **合计** | | **约 ¥60 – 90** |

- Telegram / 飞书 Bot API 免费；代理与域名费用未计入。
- 实际金额以 DeepSeek 官方单价与用量为准；Qwen 兜底、多渠道重试会小幅上浮。

## 7. License

MIT
