# GitHub Trending 采集技能（github-trending-skill）

| 项 | 内容 |
| --- | --- |
| 版本 | v1.0（已实现） |
| 日期 | 2026-11-27 |
| 状态 | 生效 |
| 实现 | `.opencode/skills/github-trending/scripts/trending.py` |
| 契约 | `.opencode/skills/github-trending/output.schema.json` |
| 说明 | `.opencode/skills/github-trending/SKILL.md` |

## 1. 目标

抓取 `github.com/trending` 列表页，按仓库 topics 过滤出 AI / LLM / Agent 项目，向 stdout 输出 JSON 数组，供采集链路的 caller 消费。

## 2. 非目标

- **不调 GitHub API**（rate limit 过紧），只解析 HTML。
- **不落库 / 不写文件**，只输出到 stdout。
- **不去重**，重复项由 caller 处理。
- **不做中文摘要**（摘要由 analyzer 环节负责）。
- 不负责 `raw` 落盘、状态升级与分发。

## 3. 输入与触发

```bash
uv run python .opencode/skills/github-trending/scripts/trending.py
```

- 无参数、无密钥依赖（不需要 `GITHUB_TOKEN`）。
- 日志输出到 stderr；stdout 仅输出 JSON 数组。
- 退出码恒为 `0`。

## 4. 行为流程

1. GET `https://github.com/trending?since=daily`，解析 `article.Box-row` 条目（上限 50）。
2. 对每个仓库并发抓取仓库页（并发上限 10，单请求超时 8s），提取 `href="/topics/..."`。
3. topic 按非字母数字切分后，任一词命中 `ai` / `llm` / `agent` / `agents` / `ml` 即保留（分词避免 `html` 误命中 `ml`）。
4. 按 `output.schema.json` 校验输出；通过则写 stdout，失败则退回 `[]`。

## 5. 输出契约

输出为 JSON **数组**，每项字段固定，无额外字段：

```json
[
  {
    "name": "langgenius/dify",
    "url": "https://github.com/langgenius/dify",
    "stars": 12345,
    "topics": ["ai", "llm", "agent"],
    "description": "Production-ready platform for agentic workflow development."
  }
]
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `name` | string | 仓库全名 `owner/repo` |
| `url` | string | `https://github.com/<owner>/<repo>` |
| `stars` | integer | star 数，无法解析时为 `0` |
| `topics` | string[] | 仓库 topics，小写、保序去重，可为空 |
| `description` | string | 仓库描述原文，可为空串 |

## 6. 失败语义

- 网络、解析或 schema 校验失败：输出 `[]`，**不抛异常、不非零退出**。
- 空数组同时表示「失败」与「无命中」，二者不可区分；需要区分时由 caller 结合 stderr 日志判定。
- 该行为是本技能的显式需求，与 `specs/agents-prd.md` §3.4「禁止静默返回空」存在冲突，**仅对本技能生效**。

## 7. 性能边界

- 整次执行硬上限 9s（整体 `asyncio.wait_for`），单请求 8s，保证 <10s。
- 实测（2026-11-27）：`EXIT=0`、耗时约 4.19s、输出 9 条。
- GitHub Trending 单页实际约 25 条，`TOP_N=50` 为解析上限，页面有多少取多少。

## 8. 验收

```bash
uv run python .opencode/skills/github-trending/scripts/trending.py > out.json
python -c "import json; d=json.load(open('out.json',encoding='utf-8')); assert isinstance(d,list); assert all(set(i)=={'name','url','stars','topics','description'} for i in d); print(len(d),'items ok')"
```

单测：

```bash
python -m unittest discover -s .opencode/skills/github-trending/tests -v
```

- 输出必须是合法 JSON 数组。
- 每项五个字段齐全、类型正确，且通过 `output.schema.json`。
- 网络不可达时输出 `[]` 且退出码为 `0`。

### 触发评测

「自动触发正确率」用 `evals/github-trending/` 量化（13 正例 + 13 负例）：

```bash
python evals/github-trending/evaluate_trigger.py --judge llm     # 正式指标
python evals/github-trending/evaluate_trigger.py --judge heuristic  # 离线冒烟
```

- 默认阈值 `accuracy >= 0.9`，不达标退出码为 `1`。
- `--judge llm` 模拟模型「读描述 → 决定是否加载」，是正式指标；`heuristic` 仅为关键词代理，不代表真实触发率。
- 详见 `evals/github-trending/README.md`。

## 9. 文件清单

| 文件 | 作用 |
| --- | --- |
| `SKILL.md` | 技能说明与验收 |
| `scripts/trending.py` | 采集 CLI 实现 |
| `output.schema.json` | 输出契约 |
| `tests/test_trending.py` | 解析、过滤、校验、失败路径单测 |
