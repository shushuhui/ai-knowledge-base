#!/bin/sh
# 每日推送兜底：Windows 计划任务每天 08:05 拉起。
# 背景：WSL 空闲会被关停，内置 cron 不可靠；本任务从 Windows 侧按需拉起 WSL。
# 防双发：当天 05:00-12:59 已有推送记录（cron 或手动补跑）则直接跳过。
# 日期语义与 cron 一致：推送前一天的采集批次（采集任务 08:00 跑，
# 同日 08:00 的日报读不到刚落库的数据）。

BASE=/mnt/d/ai-knowledge-base/v4-production
LOG="$BASE/logs/cron.log"
FLOG="$BASE/logs/failsafe.log"
YESTERDAY=$(date -d yesterday +%F)

if grep -qE "^$(date +%F) (0[5-9]|1[0-2]):.*(推送完成|跳过推送)" "$LOG" 2>/dev/null; then
    echo "$(date -Is) already ran this morning, skip" >> "$FLOG"
    exit 0
fi

echo "$(date -Is) cron missed, failsafe runs the chain (date=$YESTERDAY)" >> "$FLOG"
cd "$BASE" || exit 1
cp -n /mnt/d/ai-knowledge-base/v3-multi-agent/knowledge/articles/*.json knowledge/articles/ 2>/dev/null
/mnt/d/ai-knowledge-base/.venv/Scripts/python.exe -c \
    "from distribution.formatter import rebuild_index; rebuild_index()" >> "$FLOG" 2>&1
/mnt/d/ai-knowledge-base/.venv/Scripts/python.exe daily_digest.py --date "$YESTERDAY" >> "$LOG" 2>&1
