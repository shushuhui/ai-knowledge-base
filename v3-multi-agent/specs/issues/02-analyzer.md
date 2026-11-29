# 02: 分析 Agent（analyzer）硬化与交接

**What to build:** 分析者基于盘上 `raw` 快照产出可直接通过 G2 校验的分析批次：质量分与热度彻底分名、摘要长度与标签合规、来源可对账；批次可被编排者落为可寻址运行工件，供整理者按 run 消费。

**Blocked by:** None（可立即开始；分析契约已就绪，盘上已有 raw 快照）

**Status:** ready-for-agent

- [ ] 每条分析符合分析契约：`source_item_id`、`source`、`title`、`source_url`、`summary`（≤100 字）、`highlights`（2–4 条）、`quality_score`（1–10 整数）、`score_reason`、`tags`（1–5 个）齐全。
- [ ] `quality_score` + `score_reason` 表达分析质量；不出现热度含义的 `score`，避免与条目热度撞名。
- [ ] 所有标签命中原受控词表（`knowledge/tags.yaml`），不得自造。
- [ ] 每条 `source_item_id` / `source_url` 能与盘上 `raw` 对账；对不上即显式失败，不静默产出。
- [ ] 分析批次可被编排者落为运行工件（`run_id`、`source`、`analyzed_at`、`model`、`prompt_version`、`items`），整理者可按 run 读取；分析者自身不写文件。
- [ ] 有一个"自检声称通过但摘要超限"的样本会被 G2 拦下，证明自检不替代门禁。
