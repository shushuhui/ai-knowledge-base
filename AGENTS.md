# AGENTS.md — AI 知识库助手

## 1. 项目概述

本项目是一个 AI 知识库助手：自动从 GitHub Trending 和 Hacker News 采集 AI / LLM / Agent 领域的技术动态，经 AI 分析后结构化存储为 JSON 知识条目，并通过 Telegram、飞书等多渠道分发给订阅者，形成"采集 → 分析 → 整理 → 分发"的全自动知识流水线。

## 2. 技术栈

| 组件 | 选型 | 说明 |
| --- | --- | --- |
| 运行时 | Python 3.12 | 全部业务代码基于 Python 3.12 |
| Agent 编排 | OpenCode + 国产大模型 | Agent 定义与调度，模型使用国产大模型（如 DeepSeek / Qwen / GLM 等） |
| 工作流 | LangGraph | 多阶段采集-分析流水线的状态编排 |
| 网关 | OpenClaw | 外部服务接入与工具调用层 |
| 分发渠道 | Telegram Bot API、飞书开放平台 | 多渠道推送 |

## 3. 编码规范

- 遵循 **PEP 8**，行宽 88 字符（Black 默认），使用 `ruff` / `black` 格式化。
- 命名一律 **snake_case**（变量、函数、模块、包）；类名使用 `PascalCase`；常量使用 `UPPER_SNAKE_CASE`。
- 所有公开模块、类、函数必须编写 **Google 风格 docstring**：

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

- **禁止裸 `print()`**：日志一律通过 `logging` 模块输出（`logger.info(...)` / `logger.error(...)`）。
- 类型标注：函数签名必须带完整类型标注（`typing` / 内置泛型均可）。
- 异常处理：禁止裸 `except:`，捕获具体异常并记录日志后按需向上抛出。

## 4. 项目结构

```
ai-knowledge-base/
├── AGENTS.md                  # 本文件
├── .opencode/
│   ├── agents/                # Agent 定义（采集 / 分析 / 整理）
│   └── skills/                # Agent 可复用的技能与提示词
├── knowledge/
│   ├── raw/                   # 原始采集数据（只追加，不做修改）
│   └── articles/              # 结构化知识条目（JSON）
└── src/                       # 业务代码（按需创建）
```

约定：
- `knowledge/raw/` 只追加（append-only），文件名格式 `YYYY-MM-DD_<source>.json`。
- `knowledge/articles/` 中每个条目一个 `<id>.json`，字段见第 5 节。
- `.opencode/agents/` 中每个 Agent 一个 Markdown 定义文件，与第 6 节角色一一对应。

## 5. 知识条目 JSON 格式

每条知识条目存储为 `knowledge/articles/<id>.json`：

```json
{
  "id": "hn-41234567",
  "title": "Show HN: A framework for building autonomous LLM agents",
  "source": "hacker_news",
  "source_url": "https://news.ycombinator.com/item?id=41234567",
  "summary": "一句话概述该动态的核心内容，中文，100 字以内。",
  "content": "AI 生成的详细分析正文（Markdown）。",
  "tags": ["llm", "agent", "open-source"],
  "status": "published",
  "author": "pg",
  "score": 256,
  "collected_at": "2026-11-25T08:00:00+08:00",
  "analyzed_at": "2026-11-25T08:05:00+08:00",
  "published_at": "2026-11-25T09:00:00+08:00",
  "channels": ["telegram", "feishu"]
}
```

字段说明：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `id` | string | 是 | 全局唯一标识，格式 `<source>-<原始ID>`，如 `gh-123456`、`hn-41234567` |
| `title` | string | 是 | 条目标题（保留原文） |
| `source` | string | 是 | 来源，枚举：`github_trending` / `hacker_news` |
| `source_url` | string | 是 | 原始链接，必须可访问 |
| `summary` | string | 是 | AI 生成的一句话中文摘要，≤100 字 |
| `content` | string | 否 | AI 生成的详细分析（Markdown） |
| `tags` | string[] | 是 | 标签列表，小写 kebab-case，1–5 个 |
| `status` | string | 是 | 工作流状态，枚举：`raw` → `analyzed` → `reviewed` → `published` / `discarded` |
| `author` | string | 否 | 原作者 / 发布者 |
| `score` | int | 否 | 热度指标（star 数 / HN 分数） |
| `collected_at` | string | 是 | 采集时间，ISO 8601（含时区） |
| `analyzed_at` | string | 否 | 分析完成时间 |
| `published_at` | string | 否 | 发布时间 |
| `channels` | string[] | 否 | 已分发渠道：`telegram` / `feishu` |

`status` 状态机：`raw`（已采集）→ `analyzed`（已分析）→ `reviewed`（已审核）→ `published`（已分发）；任何阶段可标记为 `discarded`。

## 6. Agent 角色概览

| 角色 | 职责 | 输入 | 输出 | 定义位置 |
| --- | --- | --- | --- | --- |
| 采集 Agent（collector） | 抓取 GitHub Trending 与 Hacker News 的 AI/LLM/Agent 相关动态，去重后写入原始数据 | RSS / API / 网页 | `knowledge/raw/YYYY-MM-DD_<source>.json` | `.opencode/agents/collector.md` |
| 分析 Agent（analyzer） | 对原始数据做 AI 分析：生成摘要、提取标签、撰写深度解读，产出结构化知识条目 | `knowledge/raw/*.json` | `knowledge/articles/<id>.json`（`status: analyzed`） | `.opencode/agents/analyzer.md` |
| 整理 Agent（organizer） | 校验与合并知识条目，更新状态，并按渠道格式分发至 Telegram / 飞书 | `knowledge/articles/*.json` | 更新后的条目 + 渠道推送 | `.opencode/agents/organizer.md` |

所有 Agent 通过 LangGraph 状态图串联，共享知识条目 JSON 作为数据契约；可复用的提示词与工具封装放在 `.opencode/skills/`。

## 7. 红线（绝对禁止）

1. **禁止泄露任何密钥**：API Key、Token、Webhook URL 等敏感信息绝不写入代码、JSON、日志或提交到 Git；一律通过环境变量 / 密钥管理服务注入。
2. **禁止修改或删除 `knowledge/raw/` 中的原始数据**：原始采集数据只追加、不覆盖、不删除，保证可追溯。
3. **禁止编造数据**：摘要、标签、分析内容必须基于真实来源；`source_url` 必须指向真实存在的页面，不得伪造或猜测链接。
4. **禁止未审核分发**：`status` 未到达 `reviewed` 的条目绝不能推送至 Telegram / 飞书等外部渠道。
5. **禁止裸 `print()` 与调试残留**：任何提交的代码不得包含 `print()` 调试输出、注释掉的死代码或临时脚本。
6. **禁止绕过数据契约**：知识条目必须符合第 5 节的 JSON Schema，不得随意增删必填字段或修改 `id` 生成规则。
7. **禁止破坏性 Git 操作**：不得执行 `git push --force`、`git reset --hard`、删除历史提交等改写仓库历史的操作。
8. **禁止滥用抓取**：遵守目标站点的 robots.txt 与速率限制，不得高频爬取或绕过反爬机制。
