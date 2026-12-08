"""
账号管理命令行（只在服务器本机运行；密码通过隐藏输入读取，不出现在命令行历史里）。

  venv\\Scripts\\python.exe auth_admin.py create <email>         新建已验证用户并设置密码
  venv\\Scripts\\python.exe auth_admin.py set-password <email>   重设密码（并注销该用户全部会话）
  venv\\Scripts\\python.exe auth_admin.py verify <email>         手动标记邮箱已验证并建项目目录
  venv\\Scripts\\python.exe auth_admin.py revoke-all <email>     注销该用户全部会话
  venv\\Scripts\\python.exe auth_admin.py show <email>           查看用户状态（不显示密码哈希）

用于：迁移前的老用户重设密码、没有 SMTP 时手动验证、紧急踢下线。
"""
import getpass
import pathlib
import sys

from dotenv import load_dotenv

load_dotenv(pathlib.Path(__file__).parent / ".env")

from auth_api import provision_project  # noqa: E402
from auth_security import hash_password, normalize_email, password_problem, valid_email  # noqa: E402
from auth_store import get_store  # noqa: E402


def _read_password(email: str) -> str:
    while True:
        p1 = getpass.getpass("新密码：")
        problem = password_problem(p1, email)
        if problem:
            print(problem)
            continue
        if p1 != getpass.getpass("再输入一次："):
            print("两次输入不一致")
            continue
        return p1


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    cmd, email = argv[1], normalize_email(argv[2])
    if not valid_email(email):
        print("邮箱格式不正确")
        return 2
    store = get_store()
    u = store.get_user_by_email(email)
    if cmd == "create":
        if u:
            print("该邮箱已存在")
            return 1
        u = store.create_user(email, hash_password(_read_password(email)), verified=True)
        provision_project(u["id"])
        print(f"已创建：{u['id']}")
        return 0
    if not u:
        print("用户不存在")
        return 1
    if cmd == "set-password":
        store.set_password(u["id"], hash_password(_read_password(email)))
        store.revoke_all(u["id"])
        print("密码已更新，已注销全部会话")
    elif cmd == "verify":
        store.mark_verified(u["id"])
        provision_project(u["id"])
        print("已标记为已验证")
    elif cmd == "revoke-all":
        store.revoke_all(u["id"])
        print("已注销全部会话")
    elif cmd == "show":
        print({"id": u["id"], "email": u["email"], "verified": bool(u.get("email_verified_at")),
               "has_password": bool(u.get("password_hash")), "disabled": bool(u.get("disabled"))})
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
