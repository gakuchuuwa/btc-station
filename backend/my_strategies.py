"""
AI 策略个人存储与下载接口（按用户隔离在 <USER_PROJECTS_ROOT>/<user_id>/strategies/<uuid>.json）：
  POST   /api/ai/strategies                   保存新策略（每用户最多 100 个）
  GET    /api/ai/strategies                   列出当前用户策略（按更新时间倒序，不含代码）
  GET    /api/ai/strategies/{id}              读取单条策略（含实时渲染的 code）
  PUT    /api/ai/strategies/{id}              改名或覆盖保存
  DELETE /api/ai/strategies/{id}              删除策略
  GET    /api/ai/strategies/{id}/download     下载 json 参数文件或 py 策略代码
"""
import json
import math
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api_v31 import current_user
from strategy_template import TemplateViolation, render_code, validate_slots
from timeframes import ALLOWED_TIMEFRAMES
from user_projects import ensure_user_project

router = APIRouter()

MAX_STRATEGIES_PER_USER = 100
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t\x00-\x1f]+')


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _user_strategies_dir(user_id: str) -> Path:
    try:
        return (ensure_user_project(user_id) / "strategies").resolve()
    except ValueError:
        raise HTTPException(400, "非法用户标识")


def _canonical_uuid(strategy_id: str) -> str:
    """严格校验小写规范 UUID，拒绝 ../ 等任意路径穿越或非 UUID 字符串。"""
    if not isinstance(strategy_id, str) or not strategy_id:
        raise HTTPException(404, "策略不存在")
    try:
        parsed = uuid.UUID(strategy_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(404, "策略不存在")
    canonical = str(parsed)
    if canonical != strategy_id:
        raise HTTPException(404, "策略不存在")
    return canonical


def _strategy_path(user_id: str, strategy_id: str) -> tuple[str, Path]:
    canonical = _canonical_uuid(strategy_id)
    sdir = _user_strategies_dir(user_id)
    target = (sdir / f"{canonical}.json").resolve()
    if target.parent != sdir:
        raise HTTPException(404, "策略不存在")
    return canonical, target


def _atomic_write_json(target: Path, payload: dict) -> None:
    tmp = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise HTTPException(500, "保存策略失败，请稍后重试")


def _read_strategy_file(target: Path) -> dict:
    if not target.is_file():
        raise HTTPException(404, "策略不存在")
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(500, "策略文件损坏")


def _safe_filename(name: str, ext: str) -> tuple[str, str]:
    """清理文件名中的非法字符，返回 (ascii_fallback, utf8_filename)。"""
    cleaned = _UNSAFE_FILENAME_RE.sub("_", (name or "").strip()).strip(". ")
    if not cleaned:
        cleaned = "strategy"
    cleaned = cleaned[:60]
    utf8_name = f"{cleaned}.{ext}"
    ascii_base = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._-") or "strategy"
    ascii_name = f"{ascii_base}.{ext}"
    return ascii_name, utf8_name


class StrategySummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_return_pct: float | None = None
    max_drawdown_pct: float | None = None
    win_rate_pct: float | None = None
    total_trades: int | None = Field(default=None, ge=0, le=1_000_000)

    @field_validator("total_return_pct", "max_drawdown_pct", "win_rate_pct")
    @classmethod
    def _finite_float(cls, v):
        if v is not None and not math.isfinite(v):
            raise ValueError("指标数值必须为有限实数")
        return v


class StrategyCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=40)
    timeframe: str
    params: dict
    summary: StrategySummary | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        s = v.strip()
        if not s or len(s) > 40:
            raise ValueError("策略名称长度须为 1～40 个字符")
        return s

    @field_validator("timeframe")
    @classmethod
    def _tf(cls, v: str) -> str:
        if v not in ALLOWED_TIMEFRAMES:
            raise ValueError("只允许 15m / 1h / 4h / 1d")
        return v


class StrategyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=40)
    timeframe: str | None = None
    params: dict | None = None
    summary: StrategySummary | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s or len(s) > 40:
            raise ValueError("策略名称长度须为 1～40 个字符")
        return s

    @field_validator("timeframe")
    @classmethod
    def _tf(cls, v: str | None) -> str | None:
        if v is not None and v not in ALLOWED_TIMEFRAMES:
            raise ValueError("只允许 15m / 1h / 4h / 1d")
        return v


@router.post("/ai/strategies")
def create_my_strategy(req: StrategyCreateRequest, user_id: str = Depends(current_user)):
    try:
        slots = validate_slots(req.params)
    except TemplateViolation as e:
        raise HTTPException(400, str(e))

    sdir = _user_strategies_dir(user_id)
    existing_count = sum(1 for p in sdir.glob("*.json") if p.is_file())
    if existing_count >= MAX_STRATEGIES_PER_USER:
        raise HTTPException(400, f"每个账号最多保存 {MAX_STRATEGIES_PER_USER} 个策略，请先删除旧策略后再试")

    sid = str(uuid.uuid4())
    now = _now_iso()
    record = {
        "id": sid,
        "name": req.name,
        "timeframe": req.timeframe,
        "params": slots.model_dump(),
        "summary": req.summary.model_dump() if req.summary is not None else {},
        "created_at": now,
        "updated_at": now,
    }
    _, target = _strategy_path(user_id, sid)
    _atomic_write_json(target, record)
    return record


@router.get("/ai/strategies")
def list_my_strategies(user_id: str = Depends(current_user)):
    sdir = _user_strategies_dir(user_id)
    items = []
    for p in sdir.glob("*.json"):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        # 列表接口不返回 code
        data.pop("code", None)
        items.append(data)
    items.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return {"items": items}


@router.get("/ai/strategies/{strategy_id}")
def get_my_strategy(strategy_id: str, user_id: str = Depends(current_user)):
    _, target = _strategy_path(user_id, strategy_id)
    record = _read_strategy_file(target)
    try:
        slots = validate_slots(record.get("params") or {})
        code = render_code(slots)
    except TemplateViolation as e:
        raise HTTPException(500, f"策略参数校验失败：{e}")
    return {
        "id": record.get("id", strategy_id),
        "name": record.get("name", ""),
        "timeframe": record.get("timeframe", "4h"),
        "params": slots.model_dump(),
        "summary": record.get("summary") or {},
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "code": code,
    }


@router.put("/ai/strategies/{strategy_id}")
def update_my_strategy(strategy_id: str, req: StrategyUpdateRequest, user_id: str = Depends(current_user)):
    canonical, target = _strategy_path(user_id, strategy_id)
    record = _read_strategy_file(target)

    if req.name is not None:
        record["name"] = req.name
    if req.timeframe is not None:
        record["timeframe"] = req.timeframe
    if req.params is not None:
        try:
            slots = validate_slots(req.params)
        except TemplateViolation as e:
            raise HTTPException(400, str(e))
        record["params"] = slots.model_dump()
    if req.summary is not None:
        record["summary"] = req.summary.model_dump()

    record["id"] = canonical
    record["updated_at"] = _now_iso()
    record.pop("code", None)
    _atomic_write_json(target, record)
    return record


@router.delete("/ai/strategies/{strategy_id}")
def delete_my_strategy(strategy_id: str, user_id: str = Depends(current_user)):
    canonical, target = _strategy_path(user_id, strategy_id)
    if not target.is_file():
        raise HTTPException(404, "策略不存在")
    try:
        target.unlink()
    except OSError:
        raise HTTPException(500, "删除策略失败，请稍后重试")
    return {"deleted": True, "id": canonical}


@router.get("/ai/strategies/{strategy_id}/download")
def download_my_strategy(
    strategy_id: str,
    format: Literal["json", "py"] = Query("json"),
    user_id: str = Depends(current_user),
):
    _, target = _strategy_path(user_id, strategy_id)
    record = _read_strategy_file(target)
    try:
        slots = validate_slots(record.get("params") or {})
    except TemplateViolation as e:
        raise HTTPException(500, f"策略参数校验失败：{e}")

    name = str(record.get("name") or "strategy")
    ascii_name, utf8_name = _safe_filename(name, format)
    disp = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(utf8_name)}"

    if format == "json":
        payload = {
            "id": record.get("id", strategy_id),
            "name": name,
            "timeframe": record.get("timeframe", "4h"),
            "params": slots.model_dump(),
            "summary": record.get("summary") or {},
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
        }
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=body,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": disp},
        )

    code = render_code(slots)
    return Response(
        content=code.encode("utf-8"),
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": disp},
    )
