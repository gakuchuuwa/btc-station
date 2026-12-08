"""
回测沙箱子进程（由 sandbox_runner.py 启动，不要直接运行）。
- 父进程只传入白名单环境变量，这里拿不到任何密钥；
- stdout 只用于长度前缀 JSON 协议，策略里的 print 被重定向到 stderr；
- 导入完成后禁用 socket（AST 白名单之外的第二道防线）；
- Linux 下用 resource 限制地址空间，Windows 无此模块，由父进程用 psutil 监控内存并强杀。
"""
import json
import os
import struct
import sys
import traceback


def _read(f):
    head = f.read(4)
    if len(head) < 4:
        return None
    n = struct.unpack(">I", head)[0]
    return json.loads(f.read(n).decode("utf-8"))


def _default(o):
    try:
        import numpy as np
        import pandas as pd
        if isinstance(o, np.generic):
            return o.item()
        if isinstance(o, np.ndarray):
            return o.tolist()
        if isinstance(o, pd.Timestamp):
            return o.isoformat()
    except Exception:
        pass
    return str(o)


def _write(f, obj):
    body = json.dumps(obj, default=_default, ensure_ascii=False).encode("utf-8")
    f.write(struct.pack(">I", len(body)) + body)
    f.flush()


def _limit_resources():
    try:
        import resource  # 仅 Linux/macOS
    except ImportError:
        return
    mb = int(os.environ.get("SANDBOX_MAX_MEMORY_MB", "3072"))
    resource.setrlimit(resource.RLIMIT_AS, (mb << 20, mb << 20))


def _block_network():
    import socket

    def _deny(*_a, **_k):
        raise OSError("沙箱禁止联网")

    socket.socket = _deny
    socket.create_connection = _deny
    socket.getaddrinfo = _deny


def main():
    proto_in = sys.stdin.buffer
    proto_out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    _limit_resources()

    import dynamic_runner
    from data_feeder import DataFeeder

    _block_network()
    dynamic_runner._EXEC_TIMEOUT_SEC = max(5, int(os.environ.get("SANDBOX_TIMEOUT_SEC", "120")) - 5)
    feeder = DataFeeder("okx")
    _write(proto_out, {"ready": True})

    while True:
        req = _read(proto_in)
        if req is None:
            break
        try:
            df = feeder.get_local_data(req["symbol"], req["timeframe"])
            if df.empty:
                resp = {"ok": False, "status": 503, "error": "数据同步中，请 10 秒后重试"}
            else:
                data, err = dynamic_runner.run_dynamic_code(
                    req["code"], df, req.get("parameters") or {}, timeframe=req["timeframe"])
                resp = {"ok": err is None, "status": 200 if err is None else 400, "data": data, "error": err}
        except BaseException:
            resp = {"ok": False, "status": 500, "error": traceback.format_exc()}
        _write(proto_out, resp)


if __name__ == "__main__":
    main()
