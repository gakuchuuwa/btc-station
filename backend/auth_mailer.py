"""
发验证邮件：配置了 SMTP_HOST 就经 SMTP 发送；没配置（本地开发）时把验证链接打印到后端控制台。
发送在后台线程里做，接口耗时不随"邮箱是否存在/是否发信"变化，减少枚举风险。
"""
import logging
import os
import smtplib
import ssl
import threading
from email.message import EmailMessage

logger = logging.getLogger(__name__)


def app_base_url() -> str:
    return os.environ.get("APP_BASE_URL", "http://localhost:3000").strip().rstrip("/")


def verify_link(token: str) -> str:
    # 令牌放在 # 片段里：不会出现在服务器访问日志和 Referer 中
    return f"{app_base_url()}/verify-email#token={token}"


def _send(to: str, subject: str, body: str):
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    user = os.environ.get("SMTP_USER", "").strip()
    pwd = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM", "").strip() or user
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if os.environ.get("SMTP_SSL", "0") == "1":
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as s:
            if user:
                s.login(user, pwd)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            if os.environ.get("SMTP_STARTTLS", "1") == "1":
                s.starttls(context=ctx)
            if user:
                s.login(user, pwd)
            s.send_message(msg)


def send_verification(to: str, token: str):
    link = verify_link(token)
    hours = int(os.environ.get("AUTH_VERIFY_TTL_HOURS", "24"))
    if not os.environ.get("SMTP_HOST", "").strip():
        logger.warning("[AUTH] 未配置 SMTP，验证链接仅打印到控制台：%s -> %s", to, link)
        print(f"[AUTH] 未配置 SMTP，验证链接（仅开发用）：{to} -> {link}", flush=True)
        return
    body = (f"你好，\n\n请在 {hours} 小时内打开下面的链接完成 BTC Station（quant-lab.org）邮箱验证：\n\n{link}\n\n"
            "如果不是你本人注册，请忽略这封邮件。\n")

    def run():
        try:
            _send(to, "【BTC Station】请验证你的邮箱", body)
        except Exception as e:  # noqa: BLE001
            logger.error("[AUTH] 验证邮件发送失败：%s", type(e).__name__)

    threading.Thread(target=run, daemon=True).start()
