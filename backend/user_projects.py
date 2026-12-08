"""
每个用户一个隔离的项目目录（为以后"一人一个 Agent"做准备；第一步只建目录，不接 AI）。
  <USER_PROJECTS_ROOT>/<user_id>/{strategies,backtests,data,agent,logs}/ + project.json
- user_id 必须是服务器生成的 UUID（不从邮箱推导），并做路径穿越校验；
- 可重复调用（幂等），已存在的 project.json 不覆盖。
"""
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

SUBDIRS = ("strategies", "backtests", "data", "agent", "logs")
_DEFAULT_ROOT = Path(__file__).resolve().parent / "user_projects"


def projects_root() -> Path:
    raw = os.environ.get("USER_PROJECTS_ROOT", "").strip()
    return Path(raw).expanduser().resolve() if raw else _DEFAULT_ROOT


def project_dir(user_id: str) -> Path:
    try:
        canonical = str(uuid.UUID(str(user_id)))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("非法 user_id")
    if canonical != str(user_id):  # 只接受小写规范形式，杜绝同一用户多个目录
        raise ValueError("非法 user_id")
    root = projects_root()
    path = (root / canonical).resolve()
    if path.parent != root:
        raise ValueError("非法项目路径")
    return path


def ensure_user_project(user_id: str) -> Path:
    path = project_dir(user_id)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    for sub in SUBDIRS:
        (path / sub).mkdir(exist_ok=True)
    meta = path / "project.json"
    if not meta.exists():
        data = {"user_id": str(uuid.UUID(user_id)), "version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(), "subdirs": list(SUBDIRS)}
        tmp = path / f".project.json.{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            if meta.exists():
                tmp.unlink()
            else:
                os.replace(tmp, meta)
        except OSError:
            tmp.unlink(missing_ok=True)
    return path
