"""Manage the local Bridge Web password verifier."""
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile

# Fuyao restores the user's /workspace directory across notebook restarts.
project = Path(__file__).resolve()
persistent_home = Path(*project.parts[:3]) if project.parts[1:2] == ("workspace",) else Path.home()
FILE = Path(os.environ.get(
    "AGENTCLI_BRIDGE_PASSWORD_FILE",
    persistent_home / ".secrets" / "fuyao-session-demo" / "verifier.json",
)).expanduser()
ROUNDS = 600_000


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password, salt, ROUNDS)


def store(password):
    FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    salt = secrets.token_bytes(16)
    record = {"version": 1, "salt": salt.hex(), "digest": derive(password, salt).hex()}
    with tempfile.NamedTemporaryFile(dir=FILE.parent, mode="w", delete=False) as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, FILE)


def read_verifier():
    record = json.loads(FILE.read_text())
    if record["version"] != 1:
        raise ValueError("Unknown password file format")
    return bytes.fromhex(record["salt"]), bytes.fromhex(record["digest"])


if __name__ == "__main__":
    value = getpass.getpass("新密码（12–64 个字符）: ")
    if not 12 <= len(value) <= 64 or value != getpass.getpass("再次输入: "):
        raise SystemExit("长度不符合要求，或两次输入不同。")
    store(value.encode())
    print("密码已更新。请重启 Bridge Web，使新密码生效并注销先前的登录。")
