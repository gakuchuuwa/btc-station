"""每人每日次数上限（进程内计数，重启清零；项目不用 Redis）。"""
import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

_JST = timezone(timedelta(hours=9))
_DEFAULTS = {"backtest": 300, "ai": 30}
_LABELS = {"backtest": "回测", "ai": "AI 对话"}
_lock = threading.Lock()
_counts: dict = {}


def daily_limit(kind: str) -> int:
    return int(os.environ.get(f"{kind.upper()}_DAILY_LIMIT", _DEFAULTS[kind]))


def consume(user_id: str, kind: str) -> int:
    """计一次；超过上限抛 429。返回今日已用次数。"""
    today = datetime.now(_JST).date().isoformat()
    key = (user_id, kind, today)
    limit = daily_limit(kind)
    with _lock:
        for k in [k for k in _counts if k[2] != today]:
            del _counts[k]
        used = _counts.get(key, 0)
        if used >= limit:
            raise HTTPException(status_code=429, detail=f"今日{_LABELS[kind]}次数已达上限（{limit} 次），请明天再试")
        _counts[key] = used + 1
        return used + 1
