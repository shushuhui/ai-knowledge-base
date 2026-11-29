# 01: 采集 Agent（collector）硬化与交接

**What to build:** 采集者输出一份可直接通过 G1 校验的候选批次：字段固定、条数与排序规则自洽、抓取失败显式上报。候选进入落盘 `raw` 后，分析者拿到的是可追溯的快照，而不是不可核查的会话文本。

**Blocked by:** None（可立即开始；候选契约已就绪）

**Status:** ready-for-agent

- [ ] 每条候选符合候选契约：`title`、`url`、`source`、`popularity`、`summary`（≤100 字）、`source_item_id` 齐全；GitHub 条目另含 `repo_id`、`owner_repo`，且 `repo_id` 与 `source_item_id` 一致。
- [ ] `source` 仅为 `github_trending` 或 `hacker_news`；`url` 指向真实可访问页面，不编造链接或数据。
- [ ] 条数规则唯一且自洽（明确 Top N 与最低条数的取舍），输出按热度降序。
- [ ] 来源不可达或抓取失败时显式上报原因，不返回空壳或降级结果。
- [ ] 不写文件：候选批次交由编排者 byte-append 落 `raw`；采集者不直接修改真相源。
- [ ] 以 `source_item_id` 与来源链接可逐条追溯，为下游去重与对账提供稳定键。
