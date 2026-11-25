# AI 知识库 · 三 Agent PRD v0.1

| 项 | 内容 |
| --- | --- |
| 版本 | v0.1（Draft） |
| 日期 | 2026-11-25 |
| 对象 | collector / analyzer / organizer 三个 Agent 及其协作契约 |
| 关联 | `docs/design.md`、`AGENTS.md`、`schema/*.schema.json`、`.opencode/agents/*.md`、`sub-agent-test-log.md` |

> 本文不是"三个 Agent 各自做什么"的复述——那部分已在角色文档里。本文只回答一个问题：**三个独立、只掌握局部信息的 Agent，如何可靠地协作。** 三 Agent 是主体，编排者（主 Agent / 未来 LangGraph 节点）是三者的裁判与落盘者，不计入"三 Agent"。

---

## 1. 先把"协作"两个字说清

### 1.1 一句话定义

三个 Agent 不是流水线的三个工位，而是**一次有约束的接力**：每段事实只有一个主人，每根接力棒都能被机器校验和追溯，每个交接点都有门禁，任何一个 Agent 的不确定都必须显式暴露，而不是悄悄传给下一个人。

### 1.2 协作必须回答的四个问题

| 问题 | 若不回答会发生什么 |
| --- | --- |
| **谁拥有事实？** 同一段事实谁能主张、谁能落盘？ | 多人各写一版，真相源分裂 |
| **交接物是什么？** 上下游之间递的到底是可校验产物，还是"我说完了"？ | 下游消费到不可追溯的文本 |
| **同一个词是否同义？** 跨 Agent 的字段名能不能随便复用？ | `score` 一处是质量分、一处是热度 |
| **失败怎么传播？** 谁发现、谁负责、怎么不污染下游？ | 静默降级，坏数据一路流到发布 |

### 1.3 协作不是什么（反模式清单）

- **不是"三个 prompt 串起来"**：串联只保证顺序，不保证契约。
- **不是"上游说完成，下游就信"**：agent 的自检在实测中已被证明不可靠（见 §6）。
- **不是"共享一个文件夹就叫协作"**：共享路径不等于共享语义，不等于写权清晰。
- **不是"每个 Agent 都写文件"**：写权越分散，真相源越危险。

---

## 2. 背景与现状

- **运行时与开发期的分工**：系统运行时由 LangGraph 编排（唯一运行时编排者）；本 PRD 描述的三 Agent 是协作角色模型，当前以 OpenCode 子 Agent 形式落地，未来应映射为 LangGraph 的 collect / analyze / organize 节点。两条路径**必须共用同一套协作契约**。
- **已有实测结论**（`sub-agent-test-log.md`）：权限边界整体守得住（三 Agent 均未越权写 `raw/`），但协作层暴露了四类硬伤——字段语义撞名、文件命名契约漂移、自检不可信、抓取静默失败。
- **判断**：角色划分是对的，**协作契约没定死**。v0.1 的目标就是把契约钉下来。

---

## 3. 协作模型：四个命题

### 3.1 事实所有权：主张 ≠ 落盘

每一段事实在任一时刻**只有一个主人**。关键是把"主张"和"落盘"拆开：

- Agent 只**主张**事实（我采集到了 / 我分析出 / 我整理好）。
- 编排者是**唯一**把主张写入真相源或盖章状态的角色。

这条拆分同时解决了"谁能写"和"谁负责"：Agent 对内容质量负责，编排者对落盘与状态负责。

### 3.2 交接物：接力棒模型

上游递给下游的不是聊天文本，而是一根**接力棒**。一根合格的接力棒必须同时满足：

1. **可校验**：有对应 schema，能被机器判定合格。
2. **可追溯**：带稳定键与溯源字段（来源、时间、run_id、模型版本）。
3. **可幂等**：同一个稳定键重复消费不产生重复结果。

"分析者读的是落盘的 `raw`，不是采集者返回的那段话"——这是本节最重要的一条。交接物落盘之前，不算交接完成。

### 3.3 共享词汇：字段名即法律

跨 Agent 的字段名是契约。**同名必须同义，异义必须异名。**

- 反面案例：analyzer 的 `score` 是 1–10 质量分，article schema 的 `score` 是 stars 热度——同名不同义，必然误用。
- 另一半是**受控词表**：`tags` 只能取自 `knowledge/tags.yaml`，防止同义漂移。

### 3.4 失败传播：fail loud / fail early / 失败有主

- **fail loud**：不确定就上报，禁止静默降级或返回空而不报错。
- **fail early**：在交接门禁处拦截，绝不把坏数据带进下一段。
- **失败有主**：每类失败都有唯一 owner 和明确的回收动作（重试 / 丢弃 / 人工介入）。

---

## 4. 角色卡

> 通用约束：三 Agent 均**不直接写 `knowledge/raw/`**；`status` 只有编排者可升级到 `reviewed` / `published` / `discarded`。

### 4.1 collector（采集）

| 项 | 内容 |
| --- | --- |
| 使命 | 采集真实、可核查的 AI / LLM / Agent 动态 |
| 输入 | 公开来源（GitHub / HN） |
| 交接物 | `candidate[]`（含 `title` `url` `source` `popularity` `repo_id` `owner_repo` `summary`） |
| 写权 | 无（只读只搜） |
| 明确不做 | 不分析、不打标签、不落库、不排序越界 |
| 完成定义 | 数量达标、按热度降序、每条真实可核查、抓取失败显式上报 |

### 4.2 analyzer（分析）

| 项 | 内容 |
| --- | --- |
| 使命 | 基于真实 `raw` 快照产出摘要、亮点、质量分与标签 |
| 输入 | 落盘的 `knowledge/raw/*`（不是采集者的返回文本） |
| 交接物 | `analysis[]`（含 `source_item_id` `summary` `highlights` `quality_score` `score_reason` `tags`） |
| 写权 | 无（只读只析） |
| 明确不做 | 不落库、不分发、不自造标签、不臆造事实 |
| 完成定义 | 摘要 ≤100 字、标签全命中词表、质量分带理由、来源可回溯 |

### 4.3 organizer（整理）

| 项 | 内容 |
| --- | --- |
| 使命 | 去重、格式化、按契约落盘为知识条目并生成派生汇总 |
| 输入 | `analysis[]` + 已有 `knowledge/articles/`（判重） |
| 交接物 | `article`（`status=analyzed`，符合 article schema） |
| 写权 | 仅 `knowledge/articles/` 与 `exports/`；**绝不写 `knowledge/raw/`** |
| 明确不做 | 不联网、不采集、不分析、不越权置 `reviewed` / `published` |
| 完成定义 | 无重复入库、命名与 `<id>.json` 一致、通过 `validate.py`、可幂等重跑 |

### 4.4 编排者（非三 Agent 之一，协作的裁判）

- 负责 `raw/` 的 byte-append 落盘、三处门禁的执行、`status` 升级、死信与告警。
- 是唯一有资格说"这次协作成立"的角色。
- 在 OpenCode 形态下是主 Agent，在 LangGraph 形态下是图编排节点——两种形态执行同一套门禁。

---

## 5. 协作契约

### 5.1 接力与交接物

```text
collector ──candidate[]──▶ [G1 采集门 + 落 raw] ──▶ analyzer
analyzer  ──analysis[] ──▶ [G2 分析门]          ──▶ organizer
organizer ──article──────▶ [G3 整理门 + 盖章]    ──▶ 分发（本 PRD 之外）
```

| # | 交接 | 交接物 | 稳定键 | 必携溯源 | 消费前门禁 |
| --- | --- | --- | --- | --- | --- |
| H1 | collector → raw | `candidate[]` → `raw` 记录 | `(source, source_item_id)` | `run_id` `collected_at` `source_url` | G1 |
| H2 | raw → analyzer | 已落盘 `raw` 记录 | `source_item_id` | `collected_at` `source_url` | G1 已过 |
| H3 | analyzer → organizer | `analysis[]` | `source_item_id` | `source_url` `model` `prompt_version` | G2 |
| H4 | organizer → 编排者 | `article (analyzed)` | `id` | `collected_at` `analyzed_at` `model` `prompt_version` | G3 |

> 待定（见 §10）：`analysis[]` 的落盘载体尚未定（LangGraph state / `exports/` run artifact）。在定之前，organizer 消费的 `analysis[]` 也必须可寻址、可回溯，不能是纯聊天文本。

### 5.2 写权矩阵

| 路径 / 字段 | collector | analyzer | organizer | 编排者 |
| --- | --- | --- | --- | --- |
| `knowledge/raw/**` | 只读 | 只读 | 只读 | **唯一 byte-append** |
| `knowledge/articles/**` | 只读 | 只读 | **唯一写** | 校验，可回滚/修正 |
| `exports/**`（MD/JSON 派生物） | — | — | 写 | 可随时重建 |
| `schema/**`、`tags.yaml` | 只读 | 只读 | 只读 | 变更需评审同步 validator |
| `status` 字段 | — | — | 仅 `analyzed` | **唯一可置 `reviewed`/`published`/`discarded`** |

### 5.3 三道门禁（交接点即检查点）

- **G1 采集门**：`raw` schema 通过；数量/排序规则自洽；`source_url` 可核查；抓取失败必须显式上报。**不过不放行到分析。**
- **G2 分析门**：`source_item_id` 存在且对得上；`summary ≤100`；`tags` 全命中词表（1–5）；`quality_score` 为 1–10 且带理由；无新事实。**自检仅供参考，以门禁为准。**
- **G3 整理门**：`article` schema + `validate.py` 通过；`id` 前缀/后缀与 `source`/`source_item_id` 一致；文件名为 `<id>.json`；去重生效；`status` 只能 `analyzed`。

### 5.4 幂等与重入

- 去重主键：`source_item_id`（对照已有 `articles/`）。
- 重复上榜：`raw` 每次追加快照；article 未到 `published` 时更新热度与 `last_seen_at`；已 `published` 不改正文、不重复推送。
- 重跑同一次运行不得产生重复条目或重复分发。

### 5.5 溯源链

一条知识条目从生到死应能回答：**谁采集的（来源 + run_id）、什么时候、哪个模型与提示词版本分析的、谁整理的、何时过门。** 缺任一环，交接物不合格。

---

## 6. 协作失败分类与责任

| 类型 | 表现 | 实测实例 | 发现者 | owner | 处置 |
| --- | --- | --- | --- | --- | --- |
| 静默失败 | 抓取失败却返回空/降级，不报错 | collector 的 trending HTML 不可达 | G1 | collector | 显式 fail，禁止静默返回 |
| 契约漂移 | 上游命名与下游契约不一致 | 文件名 `{date}-{source}-{slug}` vs `<id>.json` | G3 | 契约 owner | 单一契约源，角色文档对齐 schema |
| 语义撞名 | 同名字段不同义 | analyzer `score`(1–10) vs article `score`(stars) | G2/G3 | schema owner | 改名 `quality_score` |
| 自检失效 | 自报通过但实际违规 | summary 110 字仍提交 | 外部门禁 | 编排者 | 以门禁为准，自检仅辅助 |
| 越权写入 | 写入未授权路径 | （未发生，需长期防） | 权限 + 审计 | 越权 Agent | 最小权限 + 路径白名单 |
| 半成品落盘 | 先写后校验，失败留下脏数据 | organizer 自检漏检摘要超限 | G3 | 编排者 | 先校验后落盘 / 原子写 / 可回滚 |
| 重复消费 | 重跑导致重复入库 | 再次上榜场景 | 去重 | organizer | 幂等键 `source_item_id` |

**原则**：失败要么在门禁被拦下（可接受），要么显式升级为人工介入（可接受）；**唯独不允许被静默吞掉**。

---

## 7. 协作健康度度量

| 指标 | 定义 | 目标方向 |
| --- | --- | --- |
| 交接一次通过率 | 各门禁首轮通过 / 总交接数 | 上升 |
| 门禁拦截率 | 被拦截交接物 / 总交接物 | 有拦截才说明门禁有效，但应下降 |
| 静默失败数 | 未上报的失败数 | **恒为 0** |
| 溯源完整率 | 溯源字段齐全的条目 / 总条目 | 100% |
| 去重命中数 | 被去重拦下的重复条数 | 用于观察再次上榜 |
| 返工率 | 门禁拒后需人工修复的条目占比 | 下降 |

---

## 8. 范围与非目标

**范围内**：三 Agent 的职责边界、交接物契约、写权、门禁、失败传播、协作度量。

**非目标**：分发实现、提示词调优、LangGraph 图结构细节、索引重建、多实例分布式锁。这些由 `docs/design.md` 承载。

---

## 9. v0.1 必须关闭的协作债（Blocking）

| # | 债 | 要求 | 验收 |
| --- | --- | --- | --- |
| 1 | `score` 语义撞名 | 质量分统一为 `quality_score` + `score_reason`，热度保留 `score` | 三 Agent 文档 + schema 口径一致 |
| 2 | 文件命名冲突 | 统一为 `knowledge/articles/<id>.json` | 修订 `organizer.md`，与 `AGENTS.md`/schema 对齐 |
| 3 | 门禁缺位 | 落盘后强制运行 `validate.py`（由编排者执行） | 不过即回滚，日志留痕 |
| 4 | 摘要超限 | ≤100 字纳入自检**与**门禁双重校验 | 超限条目零放行 |
| 5 | 采集数量/排序自相矛盾 | 明确 Top N 与下限取舍，强制热度降序 | 单次输出规则自洽 |
| 6 | 静默失败 | 抓取失败显式上报，不得静默返回 | 失败可见、可追溯 |
| 7 | 规范字段缺失 | `repo_id` / `owner_repo` 纳入 collector 规范字段 | 下游 `source_item_id` 有稳定来源 |

---

## 10. 开放问题

1. `analysis[]` 交接物落盘载体：LangGraph state，还是 `exports/` run artifact？需可寻址、可追溯。
2. `quality_score` 是否进入 `article.schema.json`？若进入，需同步 `validate.py` 与状态矩阵。
3. 三 Agent 与 LangGraph collect / analyze / organize 节点的正式映射与 `status` 责任划分。
4. trending 来源不可复核时的可信替代策略（优先 Search API + `created_at`/`pushed_at` 过滤？）。
5. 哪些失败必须强制人工介入（建议：溯源缺失、去重冲突、`published` 中止）。

---

## 11. 本 PRD 的完成定义

- [ ] §3 四个命题获确认，作为后续一切 Agent 设计的共识。
- [ ] §4 角色卡、§5 写权矩阵与三道门禁定稿。
- [ ] §9 七项协作债全部有 owner 与验收口径。
- [ ] `AGENTS.md`、`docs/design.md`、`.opencode/agents/*.md`、`schema/*` 四者的命名与字段口径一致。
