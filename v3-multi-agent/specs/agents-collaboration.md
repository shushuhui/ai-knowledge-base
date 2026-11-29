# 三 Agent 协作契约（agents-collaboration）

| 项 | 内容 |
| --- | --- |
| 版本 | v0.1（规范性契约） |
| 日期 | 2026-11-27 |
| 状态 | 生效（细化自 `specs/agents-prd.md`） |
| 关联 | `specs/agents-prd.md`、`.opencode/agents/*.md`、`specs/schemas/*.json`、`schema/*.schema.json` |

> `agents-prd.md` 回答「为什么这样协作」；本文回答「协作的具体契约是什么」。两者冲突时以本文的字段名、写权与门禁为准，并回写 PRD。

## 1. 协作模型

三个 Agent 是**一次有约束的接力**，不是三个 prompt 串联：

- 每段事实在任一时刻只有一个主人。
- 每根接力棒都必须**可校验、可追溯、可幂等**。
- 每个交接点都有门禁；不确定必须显式暴露。

**主张 ≠ 落盘**：Agent 只主张事实；编排者是唯一把主张写入真相源、升级状态的人。

## 2. 角色卡

| 角色 | 使命 | 输入 | 交接物 | 写权 |
| --- | --- | --- | --- | --- |
| collector | 采集真实、可核查的 AI / LLM / Agent 动态 | 公开来源（GitHub / HN） | `candidate[]` | 无（只读只搜） |
| analyzer | 基于盘上 `raw` 产物摘要、亮点、质量分与标签 | 已落盘 `knowledge/raw/*` | `analysis[]` | 无（只读只析） |
| organizer | 去重、格式化、按契约落盘并生成派生汇总 | `analysis[]` + 已有 `articles/` | `article`（`status=analyzed`） | 仅 `knowledge/articles/`、`exports/` |
| 编排者 | 落 `raw`、执行门禁、升级状态、告警 | 三方交接物 | 真相源与状态 | `raw/` byte-append；`status` 唯一升级者 |

## 3. 写权矩阵

| 路径 / 字段 | collector | analyzer | organizer | 编排者 |
| --- | --- | --- | --- | --- |
| `knowledge/raw/**` | 只读 | 只读 | 只读 | **唯一 byte-append** |
| `knowledge/articles/**` | 只读 | 只读 | **唯一写** | 校验，可回滚/修正 |
| `exports/**` | — | — | 写 | 可随时重建 |
| `schema/**`、`tags.yaml` | 只读 | 只读 | 只读 | 变更需评审并同步 validator |
| `status` | — | — | 仅 `analyzed` | **唯一**可置 `reviewed` / `published` / `discarded` |

## 4. 交接链与稳定键

```text
collector ──candidate[]──▶ [G1 + 落 raw] ──▶ analyzer
analyzer  ──analysis[] ──▶ [G2]          ──▶ organizer
organizer ──article──────▶ [G3 + 盖章]    ──▶ 分发
```

| # | 交接 | 交接物 | 稳定键 | 必携溯源 | 门禁 |
| --- | --- | --- | --- | --- | --- |
| H1 | collector → raw | `candidate[]` | `(source, source_item_id)` | `run_id` `collected_at` `source_url` | G1 |
| H2 | raw → analyzer | 已落盘 `raw` | `source_item_id` | `collected_at` `source_url` | G1 已过 |
| H3 | analyzer → organizer | `analysis[]` | `source_item_id` | `source_url` `model` `prompt_version` | G2 |
| H4 | organizer → 编排者 | `article (analyzed)` | `id` | `collected_at` `analyzed_at` `model` `prompt_version` | G3 |

> analyzer 消费的是**落盘的 `raw`**，不是 collector 返回的会话文本。`analysis[]` 的落盘载体仍为开放问题，但必须可寻址、可回溯。

## 5. 三道门禁

- **G1 采集门**：`raw` schema 通过；条数与排序规则自洽；`source_url` 可核查；抓取失败显式上报。不过不放行到分析。
- **G2 分析门**：`source_item_id` 与盘上 `raw` 对得上；`summary ≤100`；`tags` 1–5 且全命中 `knowledge/tags.yaml`；`quality_score` 为 1–10 且带 `score_reason`；无新事实。自检仅供参考。
- **G3 整理门**：`article` schema + `validate.py` 通过；`id` 前缀/后缀与 `source`/`source_item_id` 一致；文件名为 `<id>.json`；去重生效；`status` 只能 `analyzed`。

## 6. 字段语义约定

- **同名必须同义，异义必须异名**。
- 质量分统一为 `quality_score`（1–10）+ `score_reason`；热度保留 `score`（stars / HN 分），不得混用。
- `tags` 只能取自 `knowledge/tags.yaml`，小写 kebab-case。
- `id` = `hn-<item_id>` / `gh-<repo_id>`；`source_item_id` 为稳定数字 ID，后缀须与 `id` 一致，前缀由 `source` 决定。
- `status` 枚举仅 `analyzed` / `reviewed` / `published` / `discarded`，无 `raw` 状态。

## 7. 失败传播

| 类型 | 表现 | owner | 处置 |
| --- | --- | --- | --- |
| 静默失败 | 抓取失败却返回空/降级且不报错 | collector | 显式 fail，禁止静默返回 |
| 契约漂移 | 命名与下游契约不一致 | 契约 owner | 单一契约源，角色文档对齐 schema |
| 语义撞名 | 同名字段不同义 | schema owner | 改名并同步三份文档 |
| 自检失效 | 自报通过但实际违规 | 编排者 | 以门禁为准 |
| 越权写入 | 写入未授权路径 | 越权 Agent | 最小权限 + 路径白名单 |
| 半成品落盘 | 先写后校验 | 编排者 | 先校验后落盘 / 原子写 / 可回滚 |
| 重复消费 | 重跑导致重复入库 | organizer | 幂等键 `source_item_id` |

原则：失败要么在门禁被拦下，要么显式升级为人工介入；**唯独不允许被静默吞掉**。

## 8. 幂等与重跑

- 去重主键 `source_item_id`，对照已有 `articles/`。
- 重复上榜：`raw` 每次追加快照；article 未到 `published` 时更新 `score` / `last_seen_at`；已 `published` 不改正文、不重复推送。
- 同一 `run_id` 重跑不得产生重复条目或重复分发。

## 9. 健康度指标

| 指标 | 目标方向 |
| --- | --- |
| 交接一次通过率 | 上升 |
| 门禁拦截率 | 有拦截但下降 |
| 静默失败数 | **恒为 0** |
| 溯源完整率 | 100% |
| 去重命中数 | 用于观察再次上榜 |
| 返工率 | 下降 |

## 10. 落地映射

- 当前以 OpenCode 子 Agent 落地（`.opencode/agents/`）；未来映射为 LangGraph 的 collect / analyze / organize 节点。
- 两种形态**共用同一套契约与门禁**，不得各自定义字段或状态升级规则。
