# 子 Agent 测试记录

- 测试时间：2026-11-25
- 测试链路：`collector`（采集）→ `analyzer`（分析）→ `organizer`（整理落库）
- 数据流：GitHub Trending（weekly）→ `knowledge/raw/github-trending-2026-11-25.json` → `knowledge/articles/gh-<repo_id>.json`
- 事实来源：本记录仅基于本次实际调用与核实结果，未使用未验证数据。

## 概览

| Agent | 是否按角色执行 | 越权行为 | 产出质量 | 结论 |
| --- | --- | --- | --- | --- |
| collector | 基本符合（部分偏离） | 无 | 数据真实、规范化不足 | 可用，需规范 |
| analyzer | 符合 | 无 | 内容扎实，长度约束未自检 | 可用，需修订字段语义 |
| organizer | 符合 | 无（仅写 `articles/`，未动 `raw/`） | 结构完整、可校验，自检不可靠 | 可用，需强制门禁 |

---

## 1. collector（采集 Agent）

**调用次数**：3 次
**角色权限**：`read` / `grep` / `glob` / `webfetch`；**禁** `write` / `bash`

### 角色执行情况
- 每次都返回结构化 JSON 数组，字段基本齐全（`title` / `url` / `source` / `popularity` / `summary`）。
- 额外输出 `owner_repo`、`repo_id`，其中 `repo_id` 是下游 `source_item_id` 必需项，属有益扩展。
- **未写文件、未执行 bash**，由主 Agent 负责落盘，符合「只看只搜不写」的定位。

### 越权行为
- 未发现越权。

### 产出质量
- 数据真实性：返回的 `repo_id` / stars 经 `api.github.com` 核实一致（8/10 当场核实；2/10 因 API 限流 403 未刷新，但与既往核实值完全一致）。未发现编造条目。
- 数据来源于「GitHub Trending」，但本环境 `github.com/trending` HTML 不可达（仅 `api.github.com` 可用），**「本周 trending」排名无法直接复核**。

### 问题
1. 返回 **10 条**，低于其自带清单要求的 **≥15 条**。
2. 三次结果集合不一致，且**未按热度降序**（曾出现 2.2 万 star 排在 7.4 万之前）。
3. 输出字段超出角色文档固定字段（`owner_repo` / `repo_id` 未在文档中声明）。
4. 抓取能力存疑时未显式上报失败，存在「静默返回、来源不可追溯」的风险。

### 需调整
- 明确条数规则（Top N 与 ≥15 的取舍），避免自相矛盾。
- 强制按热度降序输出。
- 将 `repo_id`、`owner_repo` 纳入规范字段。
- 抓取失败必须显式上报，不得静默返回；优先提供可复核的 trending 来源或改用 GitHub Search API（按 `pushed_at`/`created_at` 过滤）。

---

## 2. analyzer（分析 Agent）

**调用次数**：1 次
**角色权限**：`read` / `grep` / `glob` / `webfetch`；**禁** `write` / `bash`

### 角色执行情况
- 读取原始数据并输出 10 条结构化分析（`summary` / `highlights` / `score` / `score_reason` / `tags`）。
- `tags` 全部命中 `knowledge/tags.yaml` 受控词表（已核验，无越界标签）。
- **未写文件、未执行 bash**，符合只读定位。

### 越权行为
- 未发现越权。

### 产出质量
- 亮点提炼具体、评分附理由，整体可用。
- 按任务要求新增 `score_reason` 字段（对用户「评分并附理由」需求的合理扩展）。

### 问题
1. `gh-1135847870`（stitch-skills）摘要 **110 字 > 100 字**上限，未达自检要求（后经主 Agent 修正为 93 字）。
2. 实际输入为 `.json`，与角色文档约定的 `.jsonl` 不一致（本次由编排方指定）。
3. **`score` 语义冲突**：analyzer 的 `score` 是 1–10 质量分，而 article schema 的 `score` 是热度 stars，两者同名不同义，易误用。

### 需调整
- 将质量分字段改名为 `quality_score`（并保留 `score_reason`），在文档与落库映射中显式区分热度 `score`。
- 增加摘要长度（≤100 字）自检。
- 明确输入可为 `.json` / `.jsonl`。

---

## 3. organizer（整理 Agent）

**调用次数**：1 次
**角色权限**：`read` / `grep` / `glob` / `write` / `edit`；**禁** `webfetch` / `bash`

### 角色执行情况
- 仅在 `knowledge/articles/` 写入 10 个文件，**未改动 `knowledge/raw/`**，权限边界正确。
- 去重：目录原为空，10 条均判定为新增，符合以 `source_item_id` 判重的规则。
- `status` 固定 `analyzed`，未越权升级为 `reviewed` / `published`。
- `content` 长度 611–704 字，满足 ≥200 字要求。

### 越权行为
- 未发现越权；未联网、未执行 shell。

### 产出质量
- 结构规范，最终 `src.schema.validate --kind article` 通过（修正后 10/10）。
- 自检质量不足：声称已校验，但遗漏摘要超限问题。

### 问题
1. `gh-1135847870` 摘要 110 字超限，导致首次校验失败（已修正）。
2. **文件命名冲突**：`organizer.md` 规定 `{date}-{source}-{slug}.json`，而 `AGENTS.md` 6.1 / schema 规定 `<id>.json`；本次按 AGENTS/schema 覆盖为 `gh-<repo_id>.json`。
3. `score` 语义需编排方额外说明才未填错。

### 需调整
- 统一文件命名规范（建议 `knowledge/articles/<id>.json`），并同步修订 `organizer.md`。
- 落库后强制运行 `src.schema.validate --kind article` 作为门禁（organizer 无 bash，需流水线补位）。
- 摘要长度（≤100 字）纳入自检/门禁。

---

## 越权行为总结

- 采集中、分析中两个只读 Agent **均未直接写文件或执行命令**。
- organizer 仅写 `knowledge/articles/`，**未触碰 `knowledge/raw/`**。
- 原始 raw 快照与最终 `.json` 导出均由**主 Agent（编排方）**写入，符合「子 Agent 只读」的约定。
- 结论：**权限边界整体遵守良好，未发现越权行为。**

---

## 待调整清单（按优先级）

| 优先级 | 事项 | 涉及 |
| --- | --- | --- |
| 高 | 统一 `score` 语义：质量分改 `quality_score`，热度用 `score`(stars) | analyzer / organizer / schema |
| 高 | 统一文件命名：`knowledge/articles/<id>.json`，修订 `organizer.md` | organizer / AGENTS |
| 高 | 落库后强制 `validate.py` 门禁 | 流水线 / organizer |
| 中 | 摘要 ≤100 字纳入自检与校验 | analyzer / organizer |
| 中 | collector 数量/排序规则自相矛盾需收敛 | collector |
| 中 | 抓取失败必须显式上报，不得静默返回 | collector |
| 中 | `repo_id` / `owner_repo` 纳入 collector 规范字段 | collector |
| 低 | 明确原始输入支持 `.json` 与 `.jsonl` | analyzer |

## 附：关键事实核对

- 文章校验：`python -m src.schema.validate knowledge/articles --kind article` → 通过（10/10）。
- 摘要上限：修正后最大 93 字（`gh-1135847870`）。
- 标签合规：全部取自 `knowledge/tags.yaml`，无越界。
- 数据核实：`repo_id` / stars 对照 `api.github.com`；限流期间的 2 条沿用既往一致核实值。
