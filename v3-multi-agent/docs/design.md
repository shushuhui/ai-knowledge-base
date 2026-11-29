# AI 知识库助手 · 系统设计

本文是系统设计基线。编码 Agent 的操作规范见仓库根目录 `AGENTS.md`；机器可校验的数据契约见 `schema/*.schema.json`。

## 1. 目标与范围

自动从 GitHub 与 Hacker News 采集 AI / LLM / Agent 领域技术动态，经 AI 分析为结构化知识条目，通过自动质量门禁后分发至 Telegram 与飞书。范围仅覆盖：采集 → 分析 → 门禁 → 分发，以及支撑它的存储、可观测性与安全。

## 2. 架构总览

单一运行时编排为 **LangGraph**；OpenCode 仅作为开发期 Copilot，不参与运行时。

```text
            ┌───────────┐      ┌───────────┐      ┌────────┐
raw (JSONL) │ collector │ ───▶ │ analyzer  │ ───▶ │  gate  │
            └───────────┘      └───────────┘      └───┬────┘
                                                       │ pass
                                              ┌────────▼────────┐
                                              │  distributor    │ ──▶ Telegram / 飞书
                                              └─────────────────┘
        gate fail / 规则命中 ──▶ status=discarded（记 discard_reason）
```

- 状态通过 LangGraph checkpointer（`SqliteSaver`）持久化，崩溃后可从断点续跑，避免重复采集/分析。
- 每个节点只负责一个阶段，节点间以知识条目 JSON 为数据契约。

## 3. 技术栈

| 组件 | 选型 |
| --- | --- |
| 运行时 | Python 3.12 |
| 编排 | LangGraph（唯一运行时编排者） |
| 开发辅助 | OpenCode（仅编码期） |
| 模型 | 主 DeepSeek，备 Qwen |
| 分发 | `python-telegram-bot`、飞书 `lark-oapi` |
| 采集 | GitHub Search API、Hacker News Firebase API |
| 存储 | JSON 文件为真相源 + SQLite 可重建索引 |
| 依赖/构建 | `uv` + `hatchling` + `pyproject.toml` |

## 4. 目录结构

```text
ai-knowledge-base/
├── AGENTS.md                       # 编码 Agent 操作规范
├── docs/design.md                  # 本文：系统设计
├── config.toml                     # 非敏感运行时配置
├── .env.example                    # 环境变量模板（.env 忽略）
├── pyproject.toml
├── schema/
│   ├── article.schema.json         # 知识条目契约
│   └── raw.schema.json             # 原始记录契约（JSONL 单行）
├── src/
│   ├── __init__.py
│   └── schema/validate.py          # Schema + 业务规则校验
├── knowledge/
│   ├── raw/YYYY-MM-DD_<source>.jsonl   # 只追加原始快照
│   ├── articles/<id>.json              # 结构化条目
│   ├── tags.yaml                       # 受控标签词表
│   └── index.sqlite                    # 可重建索引（git 忽略）
└── tests/
```

## 5. 数据契约

### 5.1 知识条目（`knowledge/articles/<id>.json`）

完整字段与条件必填见 `schema/article.schema.json`。要点：

- `id` = `hn-<item_id>` / `gh-<repo_id>`；`source_item_id` 为来源侧稳定数字 ID，两者后缀必须一致，`id` 前缀由 `source` 决定（`hacker_news→hn`、`github_trending→gh`）。
- `status` 枚举：`analyzed` / `reviewed` / `published` / `discarded`（**不含 `raw`**，`raw` 仅是原始文件概念）。
- 时间戳一律 ISO 8601、时区 `Asia/Shanghai (+08:00)`。

**状态机与校验矩阵**

| status | 额外必填 | 门禁/条件 |
| --- | --- | --- |
| 基础（所有条目） | `id` `title` `source` `source_url` `summary` `tags` `status` `source_item_id` `collected_at` | — |
| `analyzed` | `content` `analyzed_at` `model` `prompt_version` | summary ≤100、content ≥200、tags 1–5 且来自词表 |
| `reviewed` | `reviewed_at` | 通过 §8 门禁全部检查 |
| `published` | `published_at` `channels`(非空) `deliveries` | 每个渠道 `deliveries[*].status == success` |
| `discarded` | `discard_reason` | — |

**再次上榜策略**：`raw/` 每次上榜追加一条快照；article 若 `status` 早于 `published`，更新 `score` 与 `last_seen_at`；已 `published` 的不改正文、不重复推送，仅在 raw 留痕。

### 5.2 原始记录（`knowledge/raw/YYYY-MM-DD_<source>.jsonl`）

- **JSONL**，每行一条记录，字段见 `schema/raw.schema.json`。
- **只追加**：以 byte-append + 独占文件锁写入，绝不覆盖或删除；每次上榜都追加一条快照。
- 去重只发生在分析阶段：analyzer 以 `source_item_id` 对照现有 `articles/`。
- 每条含 `run_id` 与 `collected_at`，用于追溯与断点续跑对账。

## 6. 采集

- **GitHub**：以官方 Search API 为主（如 `created:>近7天 sort:stars` + topic/language 过滤 AI/LLM/agent），用 `GITHUB_TOKEN` 提升配额；通过 `GET /repos/{owner}/{repo}` 换取稳定 `repo_id`。Trending HTML 仅作可选兜底（合规 UA + 限速 + 缓存）。
- **Hacker News**：官方 Firebase API（`topstories` / `item`）。
- **缓存与限速**：HTTP 响应本地缓存（默认 TTL 1h），遵守 `Retry-After`、指数退避；不得高频爬取或绕过反爬。

## 7. 分析

- 模型主 `deepseek-chat`、备 `qwen-plus`（`LLM_MODEL` 可覆盖主模型）；`temperature` 固定 0.2。
- 每次产出写入 `model` 与 `prompt_version`，保证可复现与可计费。
- 失败重试 3 次后标记失败并跳过，写入日志与 dead-letter。
- 标签只能取自 `knowledge/tags.yaml` 受控词表。

## 8. 审核门禁（`reviewed` = 自动质量门）

计划与可执行的检查（规则为主，可选 AI 复核）：

1. Schema 与业务规则校验通过（`src/schema/validate.py`）。
2. `source_url` 可达（HTTP 200，超时/失败即拒绝）。
3. 摘要长度、正文下限、标签数量与词表合规。
4. 去重：`source_item_id` 不与已存在条目冲突。
5. 无敏感信息残留。

门禁通过由独立步骤置 `reviewed`；**分发节点不得给自己盖章**。

## 9. 分发

- `published` 判定：**所有目标渠道均成功**。
- 每渠道结果记入 `deliveries`：`{status, message_id, at, error}`。
- 幂等键 `article_id + channel`：重试跳过已成功渠道，避免重复推送。
- 部分失败：保持 `reviewed`，对失败渠道指数退避重试；超限进 dead-letter 并告警。
- 格式适配：Telegram 单条上限 4096 字按段落切分并转义；飞书用 post / card 富文本。
- `published_at` 在全部目标渠道完成后写入。

## 10. 调度与成本

- 调度：GitHub 每日一次、HN 每日一次（默认 07:00 +08:00，见 `config.toml`）。
- 默认每个来源最多 30 条、全局每日 ≤60 条，封顶 LLM 成本。
- 模型锁定 + fallback；失败重试上限见配置。

## 11. 存储与并发

- JSON 文件为唯一真相源（便于 git 与符合契约）。
- `knowledge/index.sqlite` 为可重建索引，承载去重/查询，避免每次扫全量目录；删除后可重建。
- 写入串行化 + 文件锁；raw 追加用独占打开，保证只追加不损坏。

## 12. 可观测性与告警

- 结构化（JSON）日志，每次运行一个 `run_id`。
- 每次运行产出汇总：采集 / 分析 / 过门 / 分发 / 失败 计数。
- 失败或超阈值告警发往**独立运维渠道**（`TELEGRAM_ADMIN_CHAT_ID` 或飞书运维 webhook），与订阅频道隔离。
- LangGraph `SqliteSaver` 支持断点续跑；失败条目进 dead-letter 文件记录原因。

## 13. 安全与密钥

密钥仅通过环境变量注入（模板见 `.env.example`）：

`TELEGRAM_BOT_TOKEN`、`TELEGRAM_TARGET_CHAT_ID`、`TELEGRAM_ADMIN_CHAT_ID`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_TARGET`、`GITHUB_TOKEN`、`LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_FALLBACK_API_KEY`、`LLM_FALLBACK_BASE_URL`。

非敏感配置放 `config.toml`。启动时校验必需变量，缺失即 fail-fast。`.env` 入 `.gitignore`，CI 跑密钥扫描。

## 14. 红线

1. 禁止泄露任何密钥（代码 / JSON / 日志 / git）。
2. `knowledge/raw/` 只追加，不覆盖、不删除。
3. 禁止编造数据，`source_url` 必须指向真实页面。
4. 未通过 `reviewed` 门禁的条目绝不分发。
5. 禁止裸 `print()` 与调试残留。
6. 禁止绕过数据契约，必须通过 `schema` 与 validator。
7. 禁止破坏性 Git 操作（force-push / reset --hard / 改写历史）。
8. 禁止滥用抓取，遵守 API/robots 与限速。

## 15. 后续待办（TBD）

- `prompt_version` 与提示词文件的版本管理方式。
- index.sqlite 的 schema 与重建脚本。
- 门禁的 AI 复核策略与阈值调优。
- 多实例并发下的分布式锁评估（当前假设单实例）。
