---
name: github-trending
description: 当需要采集 GitHub 热门开源项目时使用此技能
allowed-tools: Read, Grep, Glob, WebFetch
---

# GitHub Trending 采集

从 GitHub 采集当日热门开源项目，筛选 AI / LLM / Agent 相关仓库，生成结构化中文摘要并输出 JSON 快照。

## 使用场景

- 每日 / 定期采集 GitHub Trending 项目。
- 为知识库补充新的 AI、LLM、Agent 开源项目候选。
- 需要一份带中文摘要与热度指标的热门仓库清单。
- 在分析、选题或分发前，先获取原始候选数据。

## 执行步骤

### 1. 搜索热门仓库（GitHub API）

使用 GitHub Search API 按 star 数与近期活跃度检索仓库。优先使用以下查询思路：

```text
stars:>100 pushed:>YYYY-MM-DD topic:ai
stars:>100 pushed:>YYYY-MM-DD topic:llm
stars:>100 pushed:>YYYY-MM-DD topic:agent
```

- 将 `YYYY-MM-DD` 替换为近 7 天日期，保证项目仍然活跃。
- 可结合 `created:>YYYY-MM-DD` 发现新晋热门项目。
- 遵守 GitHub API 限速，避免高频请求；必要时复用已有 `GITHUB_TOKEN` 环境变量。

### 2. 提取信息

对每个候选仓库提取：

- 仓库名称：`owner/repo`
- 仓库地址：`html_url`
- star 数：`stargazers_count`
- 主要语言：`language`
- 话题标签：`topics`
- 仓库描述：`description`
- 最近更新时间：`pushed_at`

### 3. 过滤

纳入与 AI / LLM / Agent 相关的项目，例如：

- AI 模型、推理、训练、微调、RAG、向量检索
- LLM 应用框架、Agent 框架、MCP、工具调用
- AI 编程助手、自动化工作流、多智能体系统

排除以下内容：

- `Awesome` 列表、资源导航、教程合集、面试题合集
- 与 AI / LLM / Agent 无关的通用项目
- 描述为空且无法判断用途的项目
- 归档、停更或明显低质量仓库

### 4. 去重

- 按仓库全名 `owner/repo` 去重，保留信息更完整、star 数更高的一条。
- 按仓库 URL 去重，避免同一项目重复出现。
- 对照 `knowledge/articles/` 中已有条目，若同一项目已存在，可更新热度信息，不重复生成新条目。

### 5. 撰写中文摘要

每个项目撰写一句中文摘要，统一使用以下公式：

```text
项目名 + 做什么 + 为什么值得关注
```

示例：

```text
LangGraph 是一个用于构建有状态多智能体应用的编排框架，因其图式工作流与持久化能力值得关注。
```

要求：

- 必须基于真实仓库描述，不编造功能或数据。
- 摘要简洁准确，建议 40–100 字。
- 不使用夸大、营销化措辞。

### 6. 排序取 Top 15

- 综合 star 数、近期活跃度与 AI 相关度排序。
- 优先保留近期有提交、主题高度相关的项目。
- 最多保留 15 个项目。

### 7. 输出 JSON

将结果写入：

```text
knowledge/raw/github-trending-YYYY-MM-DD.json
```

- `YYYY-MM-DD` 使用采集当天日期。
- 若目标文件已存在，不得覆盖或删除历史数据；应合并后重新写入，或改用新的文件名，保留原始快照。
- 输出前校验 JSON 格式合法。

## 注意事项

- 只使用真实 GitHub 数据，禁止编造仓库、star 数、语言或 URL。
- 严格遵守 GitHub API 限速与使用条款，禁止高频抓取。
- 不得泄露 `GITHUB_TOKEN` 等密钥，不得将密钥写入 JSON、日志或代码。
- 不得修改或删除 `knowledge/raw/` 中已有的其他快照。
- `source_url` / `url` 必须指向真实页面。
- 过滤阶段宁可少而准，不要为了凑满 15 条纳入无关项目。
- 摘要必须使用中文，并遵循「项目名 + 做什么 + 为什么值得关注」公式。

## 输出格式

输出单个 JSON 对象，结构如下：

```json
{
  "source": "github_trending",
  "skill": "github-trending",
  "collected_at": "2026-11-26T10:00:00+08:00",
  "items": [
    {
      "name": "owner/repo",
      "url": "https://github.com/owner/repo",
      "summary": "项目名 + 做什么 + 为什么值得关注",
      "stars": 12345,
      "language": "Python",
      "topics": ["ai", "llm", "agent"]
    }
  ]
}
```

字段说明：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `source` | string | 固定为 `github_trending` |
| `skill` | string | 固定为 `github-trending` |
| `collected_at` | string | ISO 8601 时间戳，`Asia/Shanghai (+08:00)` |
| `items` | array | 最多 15 个热门项目 |
| `items[].name` | string | 仓库全名 `owner/repo` |
| `items[].url` | string | GitHub 仓库地址 |
| `items[].summary` | string | 中文摘要，遵循固定公式 |
| `items[].stars` | number | star 数 |
| `items[].language` | string | 主要编程语言，未知时用 `null` |
| `items[].topics` | array | 仓库 topics，最多 5 个 |
