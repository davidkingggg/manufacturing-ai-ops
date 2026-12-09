#!/usr/bin/env python3
"""Ops Panel HTTP server (stdlib ThreadingHTTPServer)."""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import fnmatch
import hmac
import hashlib
import json
import mimetypes
import os
import re
import secrets
import signal
import subprocess
import threading
import time
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import bots
import collectors
import set_password
import tasks

TZ = ZoneInfo("Asia/Shanghai")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CONFIG_PATH = BASE_DIR / "config.json"

MAX_POST_BYTES = 65_536
SESSION_TTL_SEC = 12 * 3600
RATE_WINDOW_SEC = 10 * 60
RATE_MAX_FAILS = 5
RATE_LOCK_SEC = 15 * 60


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_env_defaults() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and k not in os.environ:
            os.environ[k] = v


class AuditLogger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, ip: str, action: str, target: str, ok: bool, detail: str = "") -> None:
        rec = {
            "ts": dt.datetime.now(TZ).isoformat(timespec="seconds"),
            "ip": ip,
            "action": action,
            "target": target,
            "ok": ok,
            "detail": bots.redact_secrets(detail)[:400],
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)

    def tail(self, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        if not self.path.is_file():
            return []
        with self._lock:
            try:
                dq: collections.deque[str] = collections.deque(maxlen=limit)
                with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if line.strip():
                            dq.append(line)
            except OSError:
                return []
        items: list[dict[str, Any]] = []
        for raw in reversed(dq):
            try:
                items.append(json.loads(raw))
            except Exception:
                continue
        return items


class RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def is_locked(self, ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            if until > now:
                return int(until - now)
            if ip in self._locked_until:
                del self._locked_until[ip]
            return 0

    def record_failure(self, ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._fails.get(ip, []) if now - t <= RATE_WINDOW_SEC]
            arr.append(now)
            self._fails[ip] = arr
            if len(arr) >= RATE_MAX_FAILS:
                self._locked_until[ip] = now + RATE_LOCK_SEC
                self._fails[ip] = []
                return RATE_LOCK_SEC
            return 0

    def clear(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)
            self._locked_until.pop(ip, None)


class TargetLocks:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def get(self, key: str) -> threading.Lock:
        with self._guard:
            if key not in self._locks:
                self._locks[key] = threading.Lock()
            return self._locks[key]


class OpsContext:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.collector = collectors.MetricsCollector(config)
        self.audit = AuditLogger(Path(config.get("audit_log_path", BASE_DIR / "data" / "audit.log")))
        self.rate_limiter = RateLimiter()
        self.target_locks = TargetLocks()
        self.log_sources: dict[str, dict[str, Any]] = {}
        self.systems_by_id: dict[str, dict[str, Any]] = {}
        for s in config.get("systems", []):
            self.systems_by_id[s["id"]] = s
            for lg in s.get("logs", []):
                self.log_sources[lg["id"]] = lg

    def sign_session(self) -> str:
        secret = os.environ.get("OPS_SESSION_SECRET", "")
        exp = int(time.time()) + SESSION_TTL_SEC
        nonce = secrets.token_hex(12)
        msg = f"{exp}.{nonce}"
        sig = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{msg}.{sig}"

    def verify_session(self, token: str) -> bool:
        secret = os.environ.get("OPS_SESSION_SECRET", "")
        if not secret or not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        exp_s, nonce, sig = parts
        if not exp_s.isdigit():
            return False
        if int(exp_s) < int(time.time()):
            return False
        msg = f"{exp_s}.{nonce}"
        expected = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig)


def _tail_file(path: Path, lines: int) -> tuple[bool, str, str]:
    if not path.is_file():
        return True, "", f"日志文件尚不存在: {path}"
    dq: collections.deque[str] = collections.deque(maxlen=lines)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                dq.append(line)
        return True, bots.redact_secrets("".join(dq)), ""
    except OSError as e:
        return False, "", f"读取日志失败: {e}"


def _tail_journal(unit: str, user: bool, lines: int) -> tuple[bool, str, str]:
    cmd = ["journalctl"]
    if user:
        cmd.append("--user")
    cmd.extend(["-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"])
    try:
        out = subprocess.check_output(cmd, text=True, timeout=6, stderr=subprocess.STDOUT)
        return True, bots.redact_secrets(out), ""
    except subprocess.CalledProcessError as e:
        return False, bots.redact_secrets(e.output or ""), f"journalctl 退出码 {e.returncode}"
    except Exception as e:
        return False, "", f"journalctl 执行异常: {e}"


def _resume_watchdog_if_needed(sys_cfg: dict[str, Any]) -> None:
    scfg = sys_cfg.get("stop")
    if isinstance(scfg, dict) and scfg.get("watchdog_match"):
        tasks.set_watchdog_paused(scfg["watchdog_match"], False)


def _restart_system(sys_cfg: dict[str, Any], config: dict[str, Any]) -> tuple[bool, str]:
    rcfg = sys_cfg.get("restart")
    if not rcfg:
        return False, "该系统不支持在面板中重启"
    rtype = rcfg.get("type")

    if rtype == "script":
        argv = rcfg.get("argv", [])
        if not argv or not Path(argv[0]).is_file():
            return False, f"启动脚本不存在: {argv}"
        _resume_watchdog_if_needed(sys_cfg)
        logs_dir = BASE_DIR / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
        out_log = logs_dir / f"restart-{sys_cfg['id']}-{stamp}.log"
        with open(out_log, "ab") as fh:
            proc = subprocess.Popen(
                argv,
                cwd=str(Path(argv[0]).parent),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        return True, f"已触发重启脚本 (PID {proc.pid})"

    if rtype == "systemd_user":
        unit = rcfg.get("unit", "")
        allowed = config.get("allowed_service_globs", [])
        if not any(fnmatch.fnmatch(unit, g) for g in allowed):
            return False, f"服务单元不在白名单中: {unit}"
        res = subprocess.run(
            ["systemctl", "--user", "restart", unit],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode != 0:
            return False, res.stderr.strip() or f"systemctl restart 失败 ({res.returncode})"
        return True, f"已重启 {unit}"

    if rtype == "forecast":
        pid_file = Path(rcfg["pid_file"])
        start_script = rcfg["start_script"]
        if not Path(start_script).is_file():
            return False, f"启动脚本不存在: {start_script}"
        _resume_watchdog_if_needed(sys_cfg)

        if pid_file.is_file():
            try:
                pid_str = pid_file.read_text(encoding="utf-8").strip()
                if pid_str.isdigit():
                    pid = int(pid_str)
                    try:
                        os.kill(pid, signal.SIGTERM)
                        deadline = time.monotonic() + 8.0
                        while time.monotonic() < deadline:
                            try:
                                os.kill(pid, 0)
                                time.sleep(0.25)
                            except ProcessLookupError:
                                break
                        else:
                            try:
                                os.kill(pid, signal.SIGKILL)
                                time.sleep(0.3)
                            except ProcessLookupError:
                                pass
                    except ProcessLookupError:
                        pass
            except Exception as e:
                return False, f"停止旧进程失败: {e}"

        res = subprocess.run(
            [start_script],
            cwd=str(Path(start_script).parent),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            start_new_session=True,
        )
        if res.returncode != 0:
            return False, (res.stderr or res.stdout or f"start.sh 返回码 {res.returncode}").strip()[:200]
        return True, "发货预测提醒重启成功"

    return False, f"未知重启类型: {rtype}"


def _stop_system(sys_cfg: dict[str, Any], config: dict[str, Any]) -> tuple[bool, str]:
    scfg = sys_cfg.get("stop")
    if not scfg:
        return False, "该系统不支持在面板中关闭"
    stype = scfg.get("type")

    if stype == "systemd_user":
        unit = scfg.get("unit", "")
        allowed = config.get("allowed_service_globs", [])
        if not any(fnmatch.fnmatch(unit, g) for g in allowed):
            return False, f"服务单元不在白名单中: {unit}"
        res = subprocess.run(
            ["systemctl", "--user", "stop", unit],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode != 0:
            return False, res.stderr.strip() or f"systemctl stop 失败 ({res.returncode})"
        return True, f"已关闭 {unit}"

    if stype == "pid_port":
        wd_match = scfg.get("watchdog_match", "")
        wd_note = ""
        if wd_match:
            ok_wd, changed = tasks.set_watchdog_paused(wd_match, True)
            if not ok_wd:
                return False, "暂停 crontab 探活任务失败，已取消关闭以防误重启"
            if changed:
                wd_note = "（已暂停 watchdog 自动拉起）"

        pids: set[int] = set()
        port = int(scfg.get("port", 0))
        if port > 0:
            try:
                out = subprocess.check_output(
                    ["ss", "-ltnpH", f"( sport = :{port} )"],
                    text=True, timeout=3, stderr=subprocess.DEVNULL,
                )
                for m in re.finditer(r"pid=(\d+)", out):
                    pids.add(int(m.group(1)))
            except Exception:
                pass

        pid_file_str = scfg.get("pid_file", "")
        pid_file = Path(pid_file_str) if pid_file_str else None
        if pid_file and pid_file.is_file():
            try:
                ps = pid_file.read_text(encoding="utf-8").strip()
                if ps.isdigit():
                    pids.add(int(ps))
            except Exception:
                pass

        alive: list[int] = []
        for pid in sorted(pids):
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                pass

        if not alive:
            if pid_file and pid_file.is_file():
                try:
                    pid_file.unlink()
                except Exception:
                    pass
            return True, f"系统未在运行{wd_note}"

        for pid in alive:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            still = []
            for pid in alive:
                try:
                    os.kill(pid, 0)
                    still.append(pid)
                except ProcessLookupError:
                    pass
            if not still:
                alive = []
                break
            alive = still
            time.sleep(0.25)

        if alive:
            for pid in alive:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(0.3)

        if pid_file and pid_file.is_file():
            try:
                pid_file.unlink()
            except Exception:
                pass
        return True, f"已关闭系统{wd_note}"

    return False, f"未知关闭类型: {stype}"


class OpsRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OpsPanel"

    def log_message(self, format: str, *args: Any) -> None:
        # Quiet default stderr logging; journal captures print if needed
        pass

    @property
    def ctx(self) -> OpsContext:
        return self.server.ops_ctx  # type: ignore[attr-defined]

    def _client_ip(self) -> str:
        xreal = (self.headers.get("X-Real-IP") or "").strip()
        if xreal:
            return xreal.split(",")[0].strip()
        xff = (self.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    def _send_json(self, code: int, payload: Any, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, file_path: Path) -> None:
        if not file_path.is_file():
            self._send_json(404, {"error": "文件不存在"})
            return
        ctype, _ = mimetypes.guess_type(str(file_path))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _is_authed(self) -> bool:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return False
        c = cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return False
        morsel = c.get("ops_session")
        if not morsel:
            return False
        return self.ctx.verify_session(morsel.value)

    def _require_auth(self) -> bool:
        if not self._is_authed():
            self._send_json(401, {"error": "未登录或会话已过期"})
            return False
        return True

    def _read_json_post(self) -> dict[str, Any] | None:
        if self.headers.get("X-Requested-With") != "ops-panel":
            self._send_json(400, {"error": "缺少安全请求头 X-Requested-With"})
            return None
        ctype = (self.headers.get("Content-Type") or "").lower()
        if not ctype.startswith("application/json"):
            self._send_json(400, {"error": "Content-Type 必须为 application/json"})
            return None
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "无效的 Content-Length"})
            return None
        if length < 0 or length > MAX_POST_BYTES:
            self._send_json(413, {"error": "请求体超过大小限制 (64KB)"})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "无效的 JSON 请求体"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "请求体必须是 JSON 对象"})
            return None
        return data

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "":
            self._send_file(STATIC_DIR / "index.html")
            return

        if path.startswith("/static/"):
            rel = path[len("/static/") :]
            if not rel or "/" in rel or "\\" in rel or ".." in rel:
                self._send_json(403, {"error": "非法静态路径"})
                return
            self._send_file(STATIC_DIR / rel)
            return

        if not self._require_auth():
            return

        if path == "/api/me":
            self._send_json(200, {"authenticated": True, "ip": self._client_ip()})
            return

        if path == "/api/overview":
            self._send_json(200, self.ctx.collector.get_overview())
            return

        if path == "/api/tasks":
            self._send_json(200, tasks.collect_all_tasks(self.ctx.config))
            return

        if path == "/api/bots":
            t_data = tasks.collect_all_tasks(self.ctx.config)
            b_data, _ = bots.collect_bots_overview(t_data)
            self._send_json(200, b_data)
            return

        if path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            src_id = (qs.get("source") or [""])[0]
            if src_id not in self.ctx.log_sources:
                self._send_json(404, {"error": f"未知日志源: {src_id}"})
                return
            max_lines = int(self.ctx.config.get("max_log_lines", 2000))
            try:
                lines = int((qs.get("lines") or ["200"])[0])
            except ValueError:
                lines = 200
            lines = max(10, min(lines, max_lines))

            src = self.ctx.log_sources[src_id]
            if "path" in src:
                ok, content, note = _tail_file(Path(src["path"]), lines)
            elif "journal_unit" in src:
                ok, content, note = _tail_journal(src["journal_unit"], bool(src.get("user", True)), lines)
            else:
                ok, content, note = False, "", "日志源配置无效"

            self._send_json(200 if ok else 500, {
                "source": src_id,
                "label": src.get("label", src_id),
                "lines": lines,
                "content": content,
                "note": note,
            })
            return

        if path == "/api/audit":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int((qs.get("limit") or ["200"])[0])
            except ValueError:
                limit = 200
            self._send_json(200, {"items": self.ctx.audit.tail(limit)})
            return

        self._send_json(404, {"error": "接口不存在"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        ip = self._client_ip()

        if path == "/api/login":
            data = self._read_json_post()
            if data is None:
                return
            wait_sec = self.ctx.rate_limiter.is_locked(ip)
            if wait_sec > 0:
                self.ctx.audit.log(ip, "login", "ops_panel", False, f"IP已被锁定，剩余 {wait_sec}s")
                self._send_json(429, {"error": f"登录失败次数过多，请 {wait_sec} 秒后再试"})
                return

            password = str(data.get("password") or "")
            stored_hash = os.environ.get("OPS_PASSWORD_HASH", "")
            if not stored_hash or not set_password.verify_password(password, stored_hash):
                locked = self.ctx.rate_limiter.record_failure(ip)
                msg = "密码错误" if not locked else f"密码错误次数过多，已锁定 {locked // 60} 分钟"
                self.ctx.audit.log(ip, "login", "ops_panel", False, msg)
                self._send_json(401, {"error": msg})
                return

            self.ctx.rate_limiter.clear(ip)
            token = self.ctx.sign_session()
            cookie_val = (
                f"ops_session={token}; Path=/ops; HttpOnly; Secure; SameSite=Strict; Max-Age={SESSION_TTL_SEC}"
            )
            self.ctx.audit.log(ip, "login", "ops_panel", True, "登录成功")
            self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie_val)])
            return

        if not self._require_auth():
            return

        data = self._read_json_post()
        if data is None:
            return

        if path == "/api/logout":
            self.ctx.audit.log(ip, "logout", "ops_panel", True, "退出登录")
            cookie_val = "ops_session=; Path=/ops; HttpOnly; Secure; SameSite=Strict; Max-Age=0"
            self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie_val)])
            return

        if path.startswith("/api/systems/") and path.endswith("/restart"):
            sid = path[len("/api/systems/") : -len("/restart")].strip("/")
            sys_cfg = self.ctx.systems_by_id.get(sid)
            if not sys_cfg:
                self._send_json(404, {"error": f"未知系统: {sid}"})
                return
            lock = self.ctx.target_locks.get(f"sys:{sid}")
            if not lock.acquire(blocking=False):
                self._send_json(409, {"error": "该系统正在执行启停操作，请勿重复提交"})
                return
            try:
                ok, msg = _restart_system(sys_cfg, self.ctx.config)
                self.ctx.collector.invalidate_cache()
                self.ctx.audit.log(ip, "restart_system", sid, ok, msg)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            finally:
                lock.release()
            return

        if path.startswith("/api/systems/") and path.endswith("/stop"):
            sid = path[len("/api/systems/") : -len("/stop")].strip("/")
            sys_cfg = self.ctx.systems_by_id.get(sid)
            if not sys_cfg:
                self._send_json(404, {"error": f"未知系统: {sid}"})
                return
            lock = self.ctx.target_locks.get(f"sys:{sid}")
            if not lock.acquire(blocking=False):
                self._send_json(409, {"error": "该系统正在执行启停操作，请勿重复提交"})
                return
            try:
                ok, msg = _stop_system(sys_cfg, self.ctx.config)
                self.ctx.collector.invalidate_cache()
                self.ctx.audit.log(ip, "stop_system", sid, ok, msg)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            finally:
                lock.release()
            return

        if path == "/api/tasks/run":
            task_id = str(data.get("id") or "")
            lock = self.ctx.target_locks.get(f"task:{task_id}")
            if not lock.acquire(blocking=False):
                self._send_json(409, {"error": "该任务正在触发中，请勿重复提交"})
                return
            try:
                ok, msg, extra = tasks.run_task_action(task_id, self.ctx.config, BASE_DIR)
                self.ctx.audit.log(ip, "run_task", task_id, ok, msg)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, **extra})
            finally:
                lock.release()
            return

        if path == "/api/tasks/toggle":
            task_id = str(data.get("id") or "")
            if "enabled" not in data or not isinstance(data.get("enabled"), bool):
                self._send_json(400, {"error": "缺少布尔字段 enabled"})
                return
            enable = bool(data["enabled"])
            lock = self.ctx.target_locks.get(f"task:{task_id}")
            if not lock.acquire(blocking=False):
                self._send_json(409, {"error": "该定时器正在操作中，请勿重复提交"})
                return
            try:
                ok, msg = tasks.toggle_timer_action(task_id, enable, self.ctx.config)
                self.ctx.audit.log(ip, "enable_timer" if enable else "disable_timer", task_id, ok, msg)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            finally:
                lock.release()
            return

        if path == "/api/bots/test":
            target_id = str(data.get("target_id") or "")
            lock = self.ctx.target_locks.get(f"bot:{target_id}")
            if not lock.acquire(blocking=False):
                self._send_json(409, {"error": "正在向该群发送测试消息，请勿重复点击"})
                return
            try:
                ok, msg, extra = bots.test_send_bot(target_id)
                self.ctx.audit.log(ip, "bot_test_send", target_id, ok, msg)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, **extra})
            finally:
                lock.release()
            return

        self._send_json(404, {"error": "接口不存在"})


def main() -> None:
    parser = argparse.ArgumentParser(description="Ops Panel Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=19323)
    args = parser.parse_args()

    load_env_defaults()
    cfg = load_config()
    ctx = OpsContext(cfg)
    ctx.collector.start()

    httpd = ThreadingHTTPServer((args.host, args.port), OpsRequestHandler)
    httpd.ops_ctx = ctx  # type: ignore[attr-defined]
    print(f"Ops Panel listening on http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ctx.collector.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
