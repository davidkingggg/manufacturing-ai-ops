#!/usr/bin/env python3
"""Set or rotate OPS_PASSWORD_HASH and OPS_SESSION_SECRET in .env (chmod 600)."""
from __future__ import annotations

import argparse
import hashlib
import os
import secrets
from pathlib import Path

PBKDF2_ITERATIONS = 260_000
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%"


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iter_s, salt, digest = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_s)
        if iterations < 200_000:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
        return secrets.compare_digest(dk.hex(), digest)
    except Exception:
        return False


def _read_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def _write_env(path: Path, data: dict[str, str]) -> None:
    lines = [f"{k}={v}" for k, v in data.items()]
    tmp = path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


def main() -> None:
    parser = argparse.ArgumentParser(description="Set ops-panel password in .env")
    parser.add_argument("--password", help="Explicit password (if omitted, generates 16-char random password)")
    parser.add_argument("--env", default=str(ENV_PATH), help="Path to .env file")
    args = parser.parse_args()

    env_path = Path(args.env)
    env_data = _read_env(env_path)

    generated = False
    password = args.password
    if not password:
        password = "".join(secrets.choice(ALPHABET) for _ in range(16))
        generated = True

    env_data["OPS_PASSWORD_HASH"] = hash_password(password)
    if not env_data.get("OPS_SESSION_SECRET"):
        env_data["OPS_SESSION_SECRET"] = secrets.token_hex(32)

    _write_env(env_path, env_data)
    if generated:
        print(f"Generated password: {password}")
    else:
        print("Password updated in", env_path)


if __name__ == "__main__":
    main()
