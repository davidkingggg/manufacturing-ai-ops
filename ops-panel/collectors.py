"""Host metrics, process top-10, port/service status, and concurrent health checks."""
from __future__ import annotations

import os
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any

import tasks

CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
HISTORY_LEN = 720  # 1 hour at 5s interval


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _read_boot_time() -> float:
    for line in _read_text("/proc/stat").splitlines():
        if line.startswith("btime "):
            try:
                return float(line.split()[1])
            except Exception:
                pass
    return 0.0


def _read_cpu_totals() -> tuple[int, int]:
    """Return (total_jiffies, idle_jiffies) from /proc/stat."""
    first = _read_text("/proc/stat").splitlines()[0] if _read_text("/proc/stat") else ""
    parts = first.split()
    if len(parts) < 5 or parts[0] != "cpu":
        return 0, 0
    vals = [int(x) for x in parts[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def _read_meminfo() -> dict[str, Any]:
    raw: dict[str, int] = {}
    for line in _read_text("/proc/meminfo").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        num_s = v.strip().split()[0] if v.strip() else "0"
        if num_s.isdigit():
            raw[k.strip()] = int(num_s)  # kB
    total_kb = raw.get("MemTotal", 0)
    avail_kb = raw.get("MemAvailable", raw.get("MemFree", 0))
    used_kb = max(0, total_kb - avail_kb)
    swap_total_kb = raw.get("SwapTotal", 0)
    swap_free_kb = raw.get("SwapFree", 0)
    swap_used_kb = max(0, swap_total_kb - swap_free_kb)
    return {
        "total_mb": round(total_kb / 1024, 1),
        "used_mb": round(used_kb / 1024, 1),
        "available_mb": round(avail_kb / 1024, 1),
        "percent": round((used_kb / total_kb * 100.0) if total_kb else 0.0, 1),
        "swap_total_mb": round(swap_total_kb / 1024, 1),
        "swap_used_mb": round(swap_used_kb / 1024, 1),
    }


def _read_net_bytes() -> tuple[int, int]:
    rx = 0
    tx = 0
    for line in _read_text("/proc/net/dev").splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        if iface == "lo":
            continue
        cols = rest.split()
        if len(cols) >= 10:
            rx += int(cols[0])
            tx += int(cols[8])
    return rx, tx


def _read_load_uptime() -> tuple[list[float], float]:
    load_s = _read_text("/proc/loadavg").split()
    loads = [float(load_s[i]) for i in range(3)] if len(load_s) >= 3 else [0.0, 0.0, 0.0]
    up_s = _read_text("/proc/uptime").split()
    uptime = float(up_s[0]) if up_s else 0.0
    return loads, uptime


def _read_disk_root() -> dict[str, Any]:
    try:
        st = os.statvfs("/")
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, st.f_blocks * st.f_frsize - st.f_bfree * st.f_frsize)
        pct = (used / (used + free) * 100.0) if (used + free) else 0.0
        return {
            "total_gb": round(total / (1024**3), 1),
            "used_gb": round(used / (1024**3), 1),
            "free_gb": round(free / (1024**3), 1),
            "percent": round(pct, 1),
        }
    except OSError:
        return {"total_gb": 0, "used_gb": 0, "free_gb": 0, "percent": 0}


def _read_proc_stat(pid: int) -> dict[str, Any] | None:
    raw = _read_text(f"/proc/{pid}/stat")
    if not raw:
        return None
    rparen = raw.rfind(")")
    lparen = raw.find("(")
    if lparen < 0 or rparen < 0:
        return None
    comm = raw[lparen + 1 : rparen]
    rest = raw[rparen + 2 :].split()
    if len(rest) < 22:
        return None
    utime = int(rest[11])
    stime = int(rest[12])
    starttime = int(rest[19])
    rss_pages = int(rest[21])
    rss_mb = round(rss_pages * PAGE_SIZE / (1024 * 1024), 1)
    cmd_raw = _read_text(f"/proc/{pid}/cmdline").replace("\x00", " ").strip()
    return {
        "pid": pid,
        "comm": comm,
        "cmd": (cmd_raw or comm)[:160],
        "ticks": utime + stime,
        "starttime": starttime,
        "rss_mb": rss_mb,
    }


def _scan_port_pids() -> dict[int, int]:
    """Return {port: pid} from ss -ltnpH."""
    mapping: dict[int, int] = {}
    try:
        out = subprocess.check_output(["ss", "-ltnpH"], text=True, timeout=3, stderr=subprocess.DEVNULL)
    except Exception:
        return mapping
    for line in out.splitlines():
        cols = line.split()
        if len(cols) < 4:
            continue
        local = cols[3]
        port_s = local.rsplit(":", 1)[-1]
        if not port_s.isdigit():
            continue
        port = int(port_s)
        m = re.search(r"pid=(\d+)", line)
        if m and port not in mapping:
            mapping[port] = int(m.group(1))
    return mapping


def _check_health(url: str, insecure_tls: bool, timeout: float = 3.0) -> tuple[int | None, int | None, str]:
    t0 = time.monotonic()
    ctx = None
    if url.startswith("https://") and insecure_tls:
        ctx = ssl._create_unverified_context()
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ms = int((time.monotonic() - t0) * 1000)
            return resp.status, ms, ""
    except urllib.error.HTTPError as e:
        ms = int((time.monotonic() - t0) * 1000)
        return e.code, ms, str(e.reason or "")
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        return None, ms, str(e)[:120]


class MetricsCollector:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.boot_time = _read_boot_time()
        self.cpu_cores = os.cpu_count() or 1
        self.history: deque[dict[str, Any]] = deque(maxlen=HISTORY_LEN)
        self._lock = threading.Lock()
        self._prev_cpu = _read_cpu_totals()
        self._prev_net = _read_net_bytes()
        self._prev_net_ts = time.monotonic()
        self._prev_proc_ticks: dict[int, tuple[int, float]] = {}
        self._top_procs: list[dict[str, Any]] = []
        self._latest_host: dict[str, Any] = {}
        self._overview_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._sample_once()
        self._thread = threading.Thread(target=self._loop, name="metrics-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _loop(self) -> None:
        while not self._stop_event.wait(5.0):
            try:
                self._sample_once()
            except Exception:
                pass

    def _sample_once(self) -> None:
        now_ts = time.time()
        now_mono = time.monotonic()

        # CPU
        cur_total, cur_idle = _read_cpu_totals()
        prev_total, prev_idle = self._prev_cpu
        d_total = max(0, cur_total - prev_total)
        d_idle = max(0, cur_idle - prev_idle)
        cpu_pct = round(((d_total - d_idle) / d_total * 100.0) if d_total > 0 else 0.0, 1)
        self._prev_cpu = (cur_total, cur_idle)

        # Memory, load, disk
        mem = _read_meminfo()
        loads, uptime = _read_load_uptime()
        disk = _read_disk_root()

        # Network
        rx, tx = _read_net_bytes()
        prx, ptx = self._prev_net
        dt = max(0.1, now_mono - self._prev_net_ts)
        rx_kbps = round(max(0, rx - prx) / dt / 1024.0, 1)
        tx_kbps = round(max(0, tx - ptx) / dt / 1024.0, 1)
        self._prev_net = (rx, tx)
        self._prev_net_ts = now_mono

        # Process scan + delta CPU
        procs: list[dict[str, Any]] = []
        new_ticks: dict[int, tuple[int, float]] = {}
        try:
            pids = [int(name) for name in os.listdir("/proc") if name.isdigit()]
        except OSError:
            pids = []
        for pid in pids:
            info = _read_proc_stat(pid)
            if not info:
                continue
            prev = self._prev_proc_ticks.get(pid)
            proc_cpu = 0.0
            if prev is not None:
                p_ticks, p_mono = prev
                dt_p = max(0.1, now_mono - p_mono)
                d_ticks = max(0, info["ticks"] - p_ticks)
                proc_cpu = round(d_ticks / CLK_TCK / dt_p * 100.0, 1)
            new_ticks[pid] = (info["ticks"], now_mono)
            info["cpu_pct"] = proc_cpu
            procs.append(info)
        self._prev_proc_ticks = new_ticks

        top_procs = sorted(procs, key=lambda p: (p["cpu_pct"], p["rss_mb"]), reverse=True)[:10]

        point = {
            "ts": int(now_ts),
            "cpu_pct": cpu_pct,
            "mem_pct": mem["percent"],
            "mem_used_mb": mem["used_mb"],
            "net_rx_kbps": rx_kbps,
            "net_tx_kbps": tx_kbps,
            "load1": loads[0],
        }
        host = {
            "hostname": socket.gethostname(),
            "uptime_sec": int(uptime),
            "cpu_cores": self.cpu_cores,
            "cpu_pct": cpu_pct,
            "load": loads,
            "mem": mem,
            "disk": disk,
            "net": {"rx_kbps": rx_kbps, "tx_kbps": tx_kbps},
            "sampled_at": int(now_ts),
        }
        with self._lock:
            self.history.append(point)
            self._latest_host = host
            self._top_procs = top_procs

    def _collect_systems(self) -> list[dict[str, Any]]:
        port_pids = _scan_port_pids()
        paused_watchdogs = tasks.get_paused_watchdogs()
        now_ts = time.time()
        with self._lock:
            proc_ticks_snapshot = dict(self._prev_proc_ticks)

        systems_cfg = self.config.get("systems", [])
        health_results: dict[str, tuple[int | None, int | None, str]] = {}

        def _probe(sys_cfg: dict[str, Any]) -> None:
            sid = sys_cfg["id"]
            url = sys_cfg.get("health_url") or ""
            if not url:
                health_results[sid] = (None, None, "")
                return
            health_results[sid] = _check_health(url, bool(sys_cfg.get("insecure_tls", False)), timeout=3.0)

        threads = [threading.Thread(target=_probe, args=(s,), daemon=True) for s in systems_cfg]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=3.5)

        out: list[dict[str, Any]] = []
        for s in systems_cfg:
            sid = s["id"]
            port = int(s["port"])
            pid = port_pids.get(port)
            pinfo = _read_proc_stat(pid) if pid else None
            uptime_sec = None
            mem_mb = None
            cpu_pct = None
            cpu_sec = None
            if pinfo:
                mem_mb = pinfo["rss_mb"]
                cpu_sec = round(pinfo["ticks"] / CLK_TCK, 1)
                if self.boot_time > 0:
                    start_epoch = self.boot_time + pinfo["starttime"] / CLK_TCK
                    uptime_sec = max(0, int(now_ts - start_epoch))
                # approximate recent cpu% if tracked
                if pid in proc_ticks_snapshot:
                    prev_t, prev_m = proc_ticks_snapshot[pid]
                    dt_p = max(0.1, time.monotonic() - prev_m)
                    cpu_pct = round(max(0, pinfo["ticks"] - prev_t) / CLK_TCK / dt_p * 100.0, 1)

            h_code, h_ms, h_err = health_results.get(sid, (None, None, "probe timeout"))
            up = pid is not None and (h_code is not None and 200 <= h_code < 400)
            status = "up" if up else ("degraded" if pid is not None else "down")
            restart_cfg = s.get("restart")
            stop_cfg = s.get("stop")
            wd_match = stop_cfg.get("watchdog_match", "") if isinstance(stop_cfg, dict) else ""
            wd_paused = bool(wd_match and any(wd_match in ln for ln in paused_watchdogs))
            out.append({
                "id": sid,
                "name": s["name"],
                "port": port,
                "proto": s.get("proto", "http"),
                "health_url": s.get("health_url", ""),
                "status": status,
                "pid": pid,
                "uptime_sec": uptime_sec,
                "mem_mb": mem_mb,
                "cpu_pct": cpu_pct,
                "cpu_sec": cpu_sec,
                "health_code": h_code,
                "health_ms": h_ms,
                "health_error": h_err,
                "can_restart": restart_cfg is not None,
                "can_stop": stop_cfg is not None,
                "watchdog_paused": wd_paused,
                "restart_warning": s.get("restart_warning", ""),
                "logs": [{"id": l["id"], "label": l["label"]} for l in s.get("logs", [])],
            })
        return out

    def get_overview(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cached_ts, cached_val = self._overview_cache
            if cached_val and (now - cached_ts) < 3.0:
                return cached_val

        systems = self._collect_systems()
        with self._lock:
            payload = {
                "host": dict(self._latest_host),
                "history": list(self.history),
                "systems": systems,
                "top_procs": list(self._top_procs),
            }
            self._overview_cache = (time.monotonic(), payload)
            return payload

    def invalidate_cache(self) -> None:
        with self._lock:
            self._overview_cache = (0.0, {})
