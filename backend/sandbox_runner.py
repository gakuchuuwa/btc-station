"""
回测沙箱（最小可用版）：用户代码 / AI 生成代码一律在独立子进程里执行。
- 常驻 N 个预热子进程（SANDBOX_WORKERS，默认 2），避免每次冷启动 import vectorbt；
- 超时（SANDBOX_TIMEOUT_SEC，默认 120 秒）或内存超限（SANDBOX_MAX_MEMORY_MB，默认 3072）直接强杀整个进程树，下次自动重启；
- 子进程只拿到白名单环境变量（不含 SUPABASE / ANTHROPIC / OKX 等任何密钥）；
- 进程内的 AST 白名单（dynamic_runner._validate_safe_ast）保留为第一道检查。
限制：Windows 没有 resource 模块，CPU/地址空间硬限制只在 Linux 生效；Windows 靠 psutil 轮询内存。
"""
import json
import os
import queue
import struct
import subprocess
import sys
import threading
import time

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(BACKEND_DIR, "sandbox_worker.py")
_SAFE_ENV_KEYS = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "PATH", "PATHEXT", "COMSPEC",
                  "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "LANG", "LC_ALL", "HOME",
                  "USERPROFILE", "LOCALAPPDATA", "APPDATA")


class SandboxError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _timeout() -> float:
    return float(os.environ.get("SANDBOX_TIMEOUT_SEC", "120"))


def _max_mem_mb() -> int:
    return int(os.environ.get("SANDBOX_MAX_MEMORY_MB", "3072"))


def _clean_env() -> dict:
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    env.update(PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
               SANDBOX_TIMEOUT_SEC=str(int(_timeout())), SANDBOX_MAX_MEMORY_MB=str(_max_mem_mb()))
    return env


def _tree_rss(pid: int) -> int:
    try:
        import psutil
        p = psutil.Process(pid)
        return sum(x.memory_info().rss for x in [p] + p.children(recursive=True))
    except Exception:
        return 0


class _Worker:
    def __init__(self):
        self.proc = None

    def kill(self):
        if self.proc is None:
            return
        try:
            import psutil
            parent = psutil.Process(self.proc.pid)
            for child in parent.children(recursive=True):  # Windows venv 的 python.exe 是启动器，真进程是子进程
                child.kill()
            parent.kill()
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        self.proc = None

    def _recv(self, timeout: float, what: str):
        box = {}
        proc = self.proc

        def _reader():
            try:
                head = proc.stdout.read(4)
                if len(head) < 4:
                    return
                n = struct.unpack(">I", head)[0]
                box["v"] = json.loads(proc.stdout.read(n).decode("utf-8"))
            except Exception as e:  # noqa: BLE001
                box["e"] = e

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        deadline = time.monotonic() + timeout
        limit = _max_mem_mb() << 20
        while t.is_alive():
            t.join(0.5)
            if not t.is_alive():
                break
            if time.monotonic() > deadline:
                self.kill()
                raise SandboxError(f"{what}超过 {int(timeout)} 秒，已被强制终止（请检查是否有死循环）", 408)
            if _tree_rss(proc.pid) > limit:
                self.kill()
                raise SandboxError(f"{what}内存超过 {_max_mem_mb()} MB，已被强制终止", 413)
        if "v" not in box:
            self.kill()
            raise SandboxError("沙箱进程异常退出", 500)
        return box["v"]

    def _spawn(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-u", WORKER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
            cwd=BACKEND_DIR, env=_clean_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        msg = self._recv(float(os.environ.get("SANDBOX_STARTUP_TIMEOUT_SEC", "180")), "沙箱启动")
        if not msg.get("ready"):
            self.kill()
            raise SandboxError("沙箱进程启动失败", 500)

    def call(self, req: dict) -> dict:
        if self.proc is None or self.proc.poll() is not None:
            self.proc = None
            self._spawn()
        body = json.dumps(req, ensure_ascii=False).encode("utf-8")
        try:
            self.proc.stdin.write(struct.pack(">I", len(body)) + body)
            self.proc.stdin.flush()
        except Exception:
            self.kill()
            raise SandboxError("沙箱进程不可用，请重试", 503)
        return self._recv(_timeout(), "策略执行")


_pool: "queue.Queue[_Worker]" = queue.Queue()
_pool_lock = threading.Lock()
_created = 0


def _acquire() -> _Worker:
    global _created
    with _pool_lock:
        if _pool.empty() and _created < int(os.environ.get("SANDBOX_WORKERS", "2")):
            _created += 1
            return _Worker()
    try:
        return _pool.get(timeout=float(os.environ.get("SANDBOX_QUEUE_TIMEOUT_SEC", "120")))
    except queue.Empty:
        raise SandboxError("回测排队人数过多，请稍后再试", 503)


def run_in_sandbox(code: str, symbol: str, timeframe: str, parameters: dict) -> dict:
    """在子进程里跑一次回测，返回 run_dynamic_code 的 portfolio_data；失败抛 SandboxError。"""
    w = _acquire()
    try:
        resp = w.call({"code": code, "symbol": symbol, "timeframe": timeframe, "parameters": parameters or {}})
    finally:
        _pool.put(w)
    if not resp.get("ok"):
        raise SandboxError(resp.get("error") or "回测失败", int(resp.get("status") or 400))
    return resp["data"]


def prewarm():
    """后端启动时预热一个子进程（失败不影响主进程）。"""
    w = _acquire()
    try:
        if w.proc is None:
            w._spawn()
    except Exception as e:  # noqa: BLE001
        print(f"[Sandbox] 预热失败: {e}")
    finally:
        _pool.put(w)
