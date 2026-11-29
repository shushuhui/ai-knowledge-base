# 03: 整理 Agent（organizer）硬化与交接

**What to build:** 整理者消费可寻址的分析批次，按单一命名 `<id>.json` 落盘合规条目；以 `status=analyzed` 交棒给门禁，并对重复上榜保持幂等——不重复入库、不重复推送。

**Blocked by:** 02（需要可寻址分析批次与分名后的质量分语义）

**Status:** ready-for-agent

- [ ] 输入为按 run 可寻址的分析批次，不依赖会话文本；按 `source_item_id` 与已有条目判重。
- [ ] 条目文件命名为 `<id>.json`，与 `id` 完全一致；旧的 `{date}-{source}-{slug}` 规则移除。
- [ ] 落盘条目符合知识条目契约并通过业务规则校验（`id` 前缀/后缀与来源一致、标签受控）；`status` 只能为 `analyzed`，不得越权置 `reviewed` / `published` / `discarded`。
- [ ] 未发布条目再次上榜时更新热度与 `last_seen_at`；已发布条目不改正文、不重复推送，仅在原始快照留痕。
- [ ] 先校验后落盘或失败可回滚；校验失败不留半成品，失败原因可追溯。
- [ ] 不联网、不修改 `knowledge/raw/`；Markdown 汇总仅作为派生输出，JSON 仍是真相源。
