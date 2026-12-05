# AGENTS.md — AI 知识库助手

## 1. 项目概述

本仓库是一个 AI 知识库助手：从 GitHub 与 Hacker News 采集 AI / LLM / Agent 动态，经 AI 分析为结构化知识条目，通过**自动质量门禁**后分发至 Telegram 与飞书，形成「采集 → 分析 → 门禁 → 分发」流水线。

- 系统设计：`docs/design.md`
- 数据契约：`schema/article.schema.json`、`schema/raw.schema.json`
- 校验工具：`src/schema/validate.py`

## 2. 技术栈

| 组件 | 选型 |
| --- | --- |
| 运行时 | Python 3.12 |
| 编排 | LangGraph（**唯一运行时编排者**；OpenCode 仅作开发 Copilot） |
| 模型 | 主 MiMo（`mimo-v2.6-pro`，包月 OpenAI 兼容端点）、备 DeepSeek / Qwen |
| 分发 | `python-telegram-bot`、飞书 `lark-oapi` |
| 采集 | GitHub Search API、Hacker News Firebase API |
| 存储 | JSON 文件为真相源 + SQLite 可重建索引 |
| 依赖/构建 | `uv` + `hatchling` + `pyproject.toml` |

## 3. 构建 / 测试 / 验证

```bash
uv sync                          # 安装依赖（含 dev 组）
uv run ruff format .             # 格式化
uv run ruff check .              # 静态检查
uv run pytest                    # 单测（覆盖率门槛 80%，见 pyproject）
uv run python -m src.schema.validate knowledge/articles
uv run python -m src.schema.validate knowledge/raw --kind raw
```

要求：
- 提交前以上命令必须全绿；覆盖率 **≥ 80%**（`pyproject.toml` 已配 `--cov-fail-under=80`）。
- CI 至少执行：lint + 单测 + 密钥扫描。
- 修改数据契约时，必须同步更新 `schema/*.schema.json` 与 `src/schema/validate.py`。

## 4. 编码规范

- 遵循 **PEP 8**，行宽 88，使用 `ruff` / `black`。
- 命名一律 **snake_case**（变量、函数、模块、包）；类名 `PascalCase`；常量 `UPPER_SNAKE_CASE`。
- 所有公开模块、类、函数编写 **Google 风格 docstring**：

  ```python
  def fetch_trending(repo: str, since: str = "daily") -> list[dict]:
      """抓取 GitHub Trending 列表。

      Args:
          repo: 趋势榜分类，如 ``python`` 或 ``llm``。
          since: 统计周期，可选 ``daily`` / ``weekly`` / ``monthly``。

      Returns:
          包含仓库元信息的字典列表。

      Raises:
          FetchError: 网络请求失败或返回非 200 状态码。
      """
  ```

- **禁止裸 `print()`**：日志一律通过 `logging` 输出。
- 类型标注：函数签名必须带完整类型标注。
- 异常处理：禁止裸 `except:`，捕获具体异常、记录日志后按需向上抛出。
- 配置与常量：非敏感配置来自 `config.toml`，密钥来自环境变量，禁止硬编码。
- 测试放 `tests/`，文件命名 `test_*.py`。

## 5. 目录结构

```text
ai-knowledge-base/
├── AGENTS.md                  # 本文件：编码 Agent 操作规范（项目宪法 / Memory）
├── docs/design.md             # 系统设计
├── config.toml                # 非敏感运行时配置
├── .env.example               # 环境变量模板（.env 被忽略）
├── pyproject.toml             # 依赖 / 构建 / 测试配置（uv + hatchling）
├── uv.lock                    # 依赖锁文件
├── .opencode/                 # OpenCode 开发 Copilot 层（非 LangGraph 运行时编排者）
│   ├── agents/                # 角色 + 权限：谁 / 能碰什么（硬边界）
│   │   ├── collector.md       # 采集 Agent：read/grep/glob/webfetch，edit✗ bash✗
│   │   ├── analyzer.md        # 分析 Agent：read/grep/glob/webfetch，edit✗ bash✗
│   │   └── organizer.md       # 整理 Agent：read/grep/glob/write/edit，webfetch✗ bash✗
│   └── skills/                # 可复用流程：怎么做（软流程，按需加载）
│       ├── github-trending/SKILL.md   # 采集技能：HTML 解析 Top 50 → stdout JSON
│       └── tech-summary/SKILL.md      # 分析技能：4 步 → 分析批次
├── schema/                    # 数据契约（真相）
│   ├── article.schema.json    # 知识条目契约
│   └── raw.schema.json        # 原始记录契约（JSONL 单行）
├── specs/                     # 设计细化（issue / 契约 / PRD / 规范）
│   ├── project-vision.md      # 愿景、范围、成功标准、设计原则
│   ├── coding-standards.md    # 编码规范（AGENTS §4 展开）
│   ├── agents-collaboration.md # 三 Agent 协作契约（角色 / 写权 / 门禁）
│   ├── github-trending-skill.md # 采集技能规格（输入输出 / 验收 / 偏差）
│   ├── agents-prd.md
│   ├── issues/
│   └── schemas/
├── src/
│   ├── __init__.py
│   └── schema/validate.py     # Schema + 业务规则校验
├── knowledge/                 # 数据与真相源
│   ├── raw/                   # 只追加原始快照（流水线 byte-append）
│   │   └── YYYY-MM-DD_<source>.jsonl
│   ├── analysis/              # 分析批次派生（tech-summary-YYYY-MM-DD.json）
│   ├── articles/<id>.json     # 结构化知识条目（唯一真相源）
│   ├── tags.yaml              # 受控标签词表
│   └── index.sqlite           # 可重建索引（git 忽略，按需生成）
├── evals/                     # 技能触发评测（正/负例 + 指标）
│   └── github-trending/       # 触发正确率：trigger_cases.json + evaluate_trigger.py
├── exports/                   # 人读派生汇总（Markdown，非真相源）
└── tests/
```

说明：

- **`.opencode/` 仅用于开发期 Copilot**：agents 定角色与权限、skills 定步骤与产出；真实编排由 LangGraph 承担，二者不可越权。
- **raw 规范形态**为 `YYYY-MM-DD_<source>.jsonl`（只追加）。开发期手工采集可能落为 `github-trending-YYYY-MM-DD.json` 快照，**进流水线前应回流为规范 JSONL**。
- **articles 真相源文件名必须 = `<id>.json`**（`gh-<repo_id>` / `hn-<item_id>`）。工具另存的其它命名（如 slug 名）仅供阅读，不作为流水线输入。
- **`analysis/`、`exports/` 均为派生物**，可随时由 `raw/` 与 `articles/` 重建，不构成真相源。
- **`logs/run_YYYYMMDD.jsonl` 是运行摘要**：流水线每次运行追加一行 JSON（run_id、各阶段计数、耗时、成本估算），`cat logs/run_<日期>.jsonl` 即可查看当日运行。

## 6. 数据契约

### 6.1 知识条目 `knowledge/articles/<id>.json`

字段与条件必填以 `schema/article.schema.json` 为准。要点：

- `id` = `hn-<item_id>` / `gh-<repo_id>`；`source_item_id`（来源侧稳定数字 ID）须与 `id` 后缀一致，前缀由 `source` 决定（`hacker_news→hn`、`github_trending→gh`）。
- `status` 枚举：`analyzed` → `reviewed` → `published`，任意阶段可 `discarded`（**无 `raw` 状态**）。
- 时间戳统一 ISO 8601、`Asia/Shanghai (+08:00)`；`summary` ≤100 字，`content` ≥200 字，`tags` 1–5 个且来自 `knowledge/tags.yaml`。
- `batch_date`（可选）= 批次归属日期（采集计划日 `YYYY-MM-DD`）；日报按 `batch_date` 归批，缺省回退 `collected_at` 日期。调度延迟跨午夜时由 workflow 注入 `COLLECT_BATCH_DATE` 锚定到计划日，raw 文件名同样按批次日命名。

校验矩阵（validator 强制）：

| status | 额外必填 |
| --- | --- |
| 所有条目 | `id` `title` `source` `source_url` `summary` `tags` `status` `source_item_id` `collected_at` |
| `analyzed` | `content` `analyzed_at` `model` `prompt_version` |
| `reviewed` | `reviewed_at` |
| `published` | `published_at` `channels`(非空) `deliveries`（每渠道 `status=success`） |
| `discarded` | `discard_reason` |

再上榜：article 早于 `published` 时更新 `score` / `last_seen_at`；已 `published` 不改正文、不重复推送。

### 6.2 原始记录 `knowledge/raw/YYYY-MM-DD_<source>.jsonl`

- **JSONL**，每行一条记录，字段见 `schema/raw.schema.json`。
- **文件名日期 = 批次归属日**（采集计划日，`COLLECT_BATCH_DATE` 锚定；缺省为落库日）。
- **只追加**：byte-append + 独占文件锁，绝不覆盖或删除；每次上榜都追加一条快照。
- 去重只发生在分析阶段：以 `source_item_id` 对照现有 `articles/`。
- 每条含 `run_id` 与 `collected_at`。

## 7. 流水线（LangGraph）

```text
collect（写 raw jsonl）→ analyze（status=analyzed）→ gate（过则 status=reviewed）→ distribute（status=published）
gate 不通过 → status=discarded（记 discard_reason）
```

- 使用 `SqliteSaver` 持久化状态，崩溃后可断点续跑。
- **gate 独立于 distribute**：distributor 不得自行将条目置为 `reviewed` 后分发。
- 分发幂等：以 `article_id + channel` 为键，重试跳过已成功渠道；部分失败保持 `reviewed`。
- 失败条目进 dead-letter 文件并告警至独立运维渠道。

## 8. 环境变量与配置

密钥仅走环境变量（模板 `.env.example`）：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_TARGET_CHAT_ID`、`TELEGRAM_ADMIN_CHAT_ID`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_TARGET`、`GITHUB_TOKEN`、`MIMO_API_KEY`、`DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY`、`LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_FALLBACK_API_KEY`、`LLM_FALLBACK_BASE_URL`。

- 非敏感配置（调度、条数上限、阈值、告警渠道）放 `config.toml`。
- 启动时校验必需变量，缺失即 fail-fast。
- `.env` 已被 `.gitignore` 忽略；`.env.example` 仅含占位符。

## 9. 红线（绝对禁止）

1. **禁止泄露任何密钥**：绝不写入代码、JSON、日志或 git；一律环境变量注入。
2. **禁止修改或删除 `knowledge/raw/`**：只 byte-append，不覆盖、不删除。
3. **禁止编造数据**：摘要、标签、分析必须基于真实来源，`source_url` 指向真实页面。
4. **禁止绕过门禁分发**：未达 `reviewed` 的条目绝不分发；distributor 不得自盖 `reviewed`。
5. **禁止裸 `print()` 与调试残留**：不得提交调试输出、注释掉的死代码或临时脚本。
6. **禁止绕过数据契约**：改动必须通过 `schema/*.schema.json` 与 `src/schema/validate.py`。
7. **禁止破坏性 Git 操作**：不得 `git push --force`、`git reset --hard`、删除历史。
8. **禁止滥用抓取**：遵守 GitHub/HN API 与 robots.txt、限速与缓存，不得高频爬取或绕过反爬。
