"""K 线周期白名单：第一期只支持 15m / 1h / 4h / 1d，其余周期在 API 层一律拒绝。"""
from fastapi import HTTPException

ALLOWED_TIMEFRAMES = ("15m", "1h", "4h", "1d")


def check_timeframe(tf: str) -> str:
    if tf not in ALLOWED_TIMEFRAMES:
        raise HTTPException(status_code=400, detail=f"不支持的K线周期 {tf}，只允许 15m / 1h / 4h / 1d")
    return tf
