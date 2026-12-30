#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Actions 签到定时的时间判断（北京时间）。

GitHub Actions 的 on.schedule.cron 写在 workflow 里，不能读取 Repository Variables。
所以 checkin.yml 用固定的每 30 分钟“心跳”唤醒，再由本脚本读取变量 WB_CHECKIN_TIME：

    WB_CHECKIN_TIME = "08:30,20:30"      # 逗号分隔的北京时间 HH:MM，24 小时制
    WB_CHECKIN_TIME = "08:15"            # 只跑一次也可以
    WB_CHECKIN_TIME = "" 或未设置         # 默认 08:30,20:30（保持原来的两次）

规则：当前北京时间落在某个目标时间之后的第一个心跳窗口内（目标时间 ~ 目标时间+29 分钟），
就输出 run=true；否则 run=false。
手动 workflow_dispatch 不看时间，直接 run=true。

注意：
  - GitHub 的 schedule 本身可能延迟几分钟到更久，这是 GitHub 的限制；
  - 心跳频率与 checkin.yml 的 cron "*/30 * * * *" 对应（HEARTBEAT_MINUTES=30）。
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
DEFAULT_TIMES = "08:30,20:30"
HEARTBEAT_MINUTES = 30
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{1,2})$")


def parse_times(raw: str) -> list[tuple[int, int]]:
    """解析 'HH:MM,HH:MM'，返回去重排序后的 (hour, minute) 列表。"""
    times: list[tuple[int, int]] = []
    for token in raw.replace("，", ",").split(","):
        token = token.strip()
        if not token:
            continue
        match = _TIME_RE.match(token)
        if not match:
            raise ValueError(f"时间格式不对: {token!r}，应类似 '08:30,20:30'")
        hour, minute = int(match.group(1)), int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"时间超出范围: {token!r}，小时 0-23，分钟 0-59")
        times.append((hour, minute))
    if not times:
        raise ValueError("WB_CHECKIN_TIME 是空的；请填写如 '08:30,20:30' 或留空用默认")
    return sorted(set(times))


def is_due(raw: str, now: datetime | None = None) -> bool:
    """当前时间是否已经进入某个目标时间对应的 30 分钟心跳窗口。"""
    current = now or datetime.now(BEIJING)
    current_minutes = current.hour * 60 + current.minute
    for hour, minute in parse_times(raw):
        target_minutes = hour * 60 + minute
        elapsed = (current_minutes - target_minutes) % (24 * 60)
        if elapsed < HEARTBEAT_MINUTES:
            return True
    return False


def main() -> int:
    raw = os.environ.get("WB_CHECKIN_TIME", "").strip() or DEFAULT_TIMES
    event = os.environ.get("GITHUB_EVENT_NAME", "").strip()

    if event == "workflow_dispatch":
        print("run=true")
        print("⏰ 手动触发，跳过时间判断，立即执行签到", file=sys.stderr)
        return 0

    try:
        now = datetime.now(BEIJING)
        due = is_due(raw, now)
    except Exception as exc:
        print(f"❌ WB_CHECKIN_TIME 配置错误：{exc}", file=sys.stderr)
        return 1

    stamp = now.strftime("%Y-%m-%d %H:%M")
    if due:
        print(f"⏰ 北京时间 {stamp} 命中定时 WB_CHECKIN_TIME={raw}，执行签到", file=sys.stderr)
        print("run=true")
    else:
        print(f"⏰ 北京时间 {stamp} 未到 WB_CHECKIN_TIME={raw} 的签到窗口，本轮跳过", file=sys.stderr)
        print("run=false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
