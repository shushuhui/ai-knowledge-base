---
name: github-trending
description: 采集 github.com/trending Top 50，按 repo topics 过滤 AI/LLM/Agent 项目并从 stdout 输出 JSON 数组
allowed-tools: Bash, Read
---

# GitHub Trending 采集

抓取 `github.com/trending` 列表页 Top 50，逐个读取仓库页的 topics，仅保留
topics 命中 `ai` / `llm` / `agent` / `ml` 的仓库，向 stdout 输出 JSON 数组。
本技能是**只读、一次性**命令：不调 GitHub API、不落库、不写文件、不去重。

## 运行

```bash
uv run python .opencode/skills/github-trending/scripts/trending.py
```

stdout 为 JSON 数组，日志走 stderr。退出码恒为 `0`。

## 行为约束

- **数据来源**：`https://github.com/trending?since=daily` 的 HTML，解析出 Top 50。
  禁止调用 GitHub API（rate limit 过紧）。
- **topics 来源**：列表页不含 topics，需并发抓取各仓库页（并发上限 10）提取
  `href="/topics/..."` 链接。
- **过滤规则**：topic 按非字母数字切分后，任一词等于 `ai` / `llm` / `agent` /
  `agents` / `ml` 即命中（避免 `html` 误命中 `ml`）。
- **不做去重**：重复项由 caller 处理。
- **不落库**：不写 `knowledge/`、不写数据库，只输出到 stdout。
- **时限**：整次执行硬上限 9s（单请求 8s，整体 `asyncio.wait_for` 9s），保证 <10s。
- **失败即空数组**：网络、解析、schema 校验任一失败都向 stdout 输出 `[]`，
  **不抛异常、非零退出**。
- **输出自校验**：输出前用 `jsonschema` 按 `output.schema.json` 校验，校验不过
  同样退回 `[]`。

> 说明：空数组无法区分「失败」与「Top 50 无 AI 项目」。需要区分时由 caller
> 通过 stderr 日志或重跑判定。此处按本技能需求优先「失败不抛异常」，与
> `specs/agents-prd.md` 的「静默失败」条款存在冲突，仅对本技能生效。

## 输出格式

输出单个 JSON **数组**，每项字段固定为 `name`、`url`、`stars`、`topics`、
`description`，无额外字段。契约：`output.schema.json`（同目录）。

```json
[
  {
    "name": "langgenius/dify",
    "url": "https://github.com/langgenius/dify",
    "stars": 12345,
    "topics": ["ai", "llm", "agent", "workflow"],
    "description": "Production-ready platform for agentic workflow development."
  }
]
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `name` | string | 仓库全名 `owner/repo` |
| `url` | string | `https://github.com/<owner>/<repo>` |
| `stars` | integer | star 数，无法解析时为 `0` |
| `topics` | string[] | 仓库 topics（小写、保序去重），可为空数组 |
| `description` | string | 仓库描述原文，可为空串 |

## 验收

```bash
uv run python .opencode/skills/github-trending/scripts/trending.py > out.json
python -c "import json,sys; d=json.load(open('out.json',encoding='utf-8')); assert isinstance(d,list); assert all(set(i)=={'name','url','stars','topics','description'} for i in d); print(len(d),'items ok')"
```

- 输出必须是合法 JSON 数组；
- 每项五个字段齐全、类型正确；
- 网络不可达时输出 `[]` 且退出码为 `0`。

## 注意事项

- 只使用真实页面数据，禁止编造仓库、star 数、topics 或描述。
- 遵守 GitHub 使用条款与 robots.txt，控制并发，不高频抓取。
- 不泄露任何密钥；本命令不需要 `GITHUB_TOKEN`。
- 不修改或删除 `knowledge/raw/` 等任何已有文件。
