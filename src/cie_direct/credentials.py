"""凭据获取：1Password CLI 优先，其次环境变量，最后交互输入。"""

import getpass
import json
import os
import shutil
import subprocess

OP_ITEM_ID = "kjtrzzyejbvoaosmsu7zk7prae"
OP_VAULT = "Employee"


def from_1password() -> tuple[str, str] | None:
    if not shutil.which("op"):
        return None
    proc = subprocess.run(
        [
            "op", "item", "get", OP_ITEM_ID,
            "--vault", OP_VAULT,
            "--fields", "label=username,label=password",
            "--reveal", "--format", "json",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(f"1Password 读取失败，改用其他方式: {proc.stderr.strip()}")
        return None
    fields = {f.get("id") or f.get("label"): f.get("value", "") for f in json.loads(proc.stdout)}
    username, password = fields.get("username"), fields.get("password")
    if not (username and password):
        print("1Password 条目缺少 username/password 字段，改用其他方式")
        return None
    return username, password


def get_credentials() -> tuple[str, str]:
    creds = from_1password()
    if creds:
        print("已从 1Password 读取凭据")
        return creds
    username = os.environ.get("CIE_USERNAME") or input("Username: ")
    password = os.environ.get("CIE_PASSWORD") or getpass.getpass("Password: ")
    return username, password
