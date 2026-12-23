"""重复任务重排锚定测试（2026-12-23 修复漂移）。

运行：python tools/anchored_reschedule_test.py
"""

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from app.time_parser import (  # noqa: E402
    is_fixed_interval,
    next_occurrence,
    next_occurrence_anchored,
)

FAILURES = []
CHECKS = 0
TZ = ZoneInfo("Asia/Shanghai")


def check(name, condition, extra=""):
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(name)
        print(f"  FAIL  {name} {extra}")
    else:
        print(f"  ok    {name}")


def ts(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=TZ).timestamp()


def fmt(t):
    return datetime.fromtimestamp(t, TZ).strftime("%Y-%m-%d %H:%M:%S")


fixed = {"type": "interval", "interval_range": [86400, 86400]}
random_sched = {"type": "interval", "interval_range": [1500, 3300]}

check("固定间隔识别", is_fixed_interval(fixed) is True)
check("随机区间不算固定", is_fixed_interval(random_sched) is False)

print("=== 固定间隔：晚触发不漂移 ===")
prev = ts(2026, 12, 23, 8, 0)       # 原定早上 8 点
now = ts(2026, 12, 23, 17, 29, 27)  # 下午 5 点半才补跑
nxt = next_occurrence_anchored(fixed, None, prev, now)
check("下次仍是次日 08:00（不是 17:29）",
      fmt(nxt) == "2026-12-24 08:00:00", fmt(nxt))
check("旧逻辑会漂到 17:29", fmt(next_occurrence(fixed, None, now)) == "2026-12-24 17:29:27",
      fmt(next_occurrence(fixed, None, now)))

print("\n=== 固定间隔：错过好几天仍保持原相位 ===")
nxt2 = next_occurrence_anchored(fixed, None, prev, ts(2026, 12, 27, 9, 0))
check("错过多天后仍锚在 08:00", fmt(nxt2) == "2026-12-28 08:00:00", fmt(nxt2))

print("\n=== 随机区间：维持从 now 起算 ===")
now3 = ts(2026, 12, 23, 12, 0)
nxt3 = next_occurrence_anchored(random_sched, None, now3 - 600, now3)
check("随机区间落在 [now+1500, now+3300]", now3 + 1500 <= nxt3 <= now3 + 3300, fmt(nxt3))

print("\n=== 固定间隔 + 执行时段 ===")
win = [9 * 3600, 22 * 3600]  # 09:00-22:00
prev4 = ts(2026, 12, 23, 10, 0)
now4 = ts(2026, 12, 23, 10, 30)
nxt4 = next_occurrence_anchored(
    {"type": "interval", "interval_range": [3600, 3600]}, win, prev4, now4
)
check("窗口内固定间隔仍按锚点推进", fmt(nxt4) == "2026-12-23 11:00:00", fmt(nxt4))

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
