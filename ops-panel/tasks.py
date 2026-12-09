"""Scheduled tasks collector & actions: crontab + user/system systemd timers."""
from __future__ import annotations

import calendar
import datetime as dt
import fnmatch
import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
OPS_PAUSED_PREFIX = "# [ops-paused] "
_CRONTAB_LOCK = threading.Lock()

MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
DOW_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}

SPECIAL_MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_CRON_LAST_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])


def _parse_field(expr: str, lo: int, hi: int, names: dict[str, int] | None = None, is_dow: bool = False) -> set[int]:
    out: set[int] = set()
    for part in expr.split(","):
        part = part.strip().lower()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise ValueError(f"invalid step: {part}")
        else:
            base = part

        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a_s, b_s = base.split("-", 1)
            start = _parse_atom(a_s, lo, hi, names, is_dow)
            end = _parse_atom(b_s, lo, hi, names, is_dow)
            if start > end:
                raise ValueError(f"range inverted: {part}")
        else:
            v = _parse_atom(base, lo, hi, names, is_dow)
            if "/" in part:
                start, end = v, hi
            else:
                out.add(0 if (is_dow and v == 7) else v)
                continue

        for val in range(start, end + 1, step):
            out.add(0 if (is_dow and val == 7) else val)
    return out


def _parse_atom(token: str, lo: int, hi: int, names: dict[str, int] | None, is_dow: bool) -> int:
    t = token.strip().lower()
    if names and t in names:
        return names[t]
    v = int(t)
    if is_dow and v == 7:
        return 7
    if v < lo or v > hi:
        raise ValueError(f"out of range {v} not in [{lo},{hi}]")
    return v


def next_cron_run(expr: str, now: dt.datetime | None = None) -> dt.datetime | None:
    """Compute next run datetime (Asia/Shanghai) for a 5-field cron expression or macro."""
    s = expr.strip()
    if not s or s.startswith("@reboot"):
        return None
    if s.lower() in SPECIAL_MACROS:
        s = SPECIAL_MACROS[s.lower()]

    fields = s.split()
    if len(fields) != 5:
        return None
    f_min, f_hour, f_dom, f_mon, f_dow = fields
    try:
        mins = sorted(_parse_field(f_min, 0, 59))
        hours = sorted(_parse_field(f_hour, 0, 23))
        dom_star = f_dom.strip() == "*"
        dow_star = f_dow.strip() == "*"
        doms = _parse_field(f_dom, 1, 31)
        months = _parse_field(f_mon, 1, 12, MONTH_NAMES)
        dows = _parse_field(f_dow, 0, 7, DOW_NAMES, is_dow=True)
    except Exception:
        return None

    if not mins or not hours or not months or not doms or not dows:
        return None

    if now is None:
        now = dt.datetime.now(TZ)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    else:
        now = now.astimezone(TZ)

    # Start searching from next minute
    cur_min = (now + dt.timedelta(minutes=1)).replace(second=0, microsecond=0)
    start_date = cur_min.date()

    for day_offset in range(0, 367):
        d = start_date + dt.timedelta(days=day_offset)
        if d.month not in months:
            continue
        # Python weekday(): Mon=0..Sun=6 -> cron dow: Sun=0, Mon=1..Sat=6
        cron_dow = (d.weekday() + 1) % 7
        if dom_star and dow_star:
            day_ok = True
        elif dom_star:
            day_ok = cron_dow in dows
        elif dow_star:
            day_ok = d.day in doms
        else:
            # Standard Vixie cron OR semantics when both dom and dow are restricted
            day_ok = (d.day in doms) or (cron_dow in dows)
        if not day_ok:
            continue

        min_hour = cur_min.hour if day_offset == 0 else 0
        for h in hours:
            if h < min_hour:
                continue
            min_m = cur_min.minute if (day_offset == 0 and h == cur_min.hour) else 0
            for m in mins:
                if m < min_m:
                    continue
                candidate = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
                if candidate >= cur_min:
                    return candidate
    return None


def _strip_cron_comment(cmd: str) -> str:
    in_s = False
    in_d = False
    escaped = False
    for idx, ch in enumerate(cmd):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            if idx == 0 or cmd[idx - 1].isspace():
                return cmd[:idx].strip()
    return cmd.strip()


def _attribute_system(text: str, config: dict[str, Any]) -> tuple[str, str]:
    for s in config.get("systems", []):
        for p in s.get("prefixes", []):
            if p in text:
                return s["id"], s["name"]
    return "system", "系统"


def _get_cron_last_runs() -> list[tuple[str, str]]:
    """Return [(iso_ts, cmd_text), ...] from journalctl -u cron (cached 60s)."""
    global _CRON_LAST_CACHE
    now = time.monotonic()
    if now - _CRON_LAST_CACHE[0] < 60.0 and _CRON_LAST_CACHE[1]:
        return _CRON_LAST_CACHE[1]
    entries: list[tuple[str, str]] = []
    try:
        out = subprocess.check_output(
            ["journalctl", "-u", "cron", "--since", "-1 day", "-o", "short-iso", "--no-pager"],
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
        pat = re.compile(r"^(\S+)\s+\S+\s+CRON\[\d+\]:\s+\(op\)\s+CMD\s+\((.*)\)\s*$")
        for line in out.splitlines():
            m = pat.match(line)
            if m:
                entries.append((m.group(1), m.group(2).strip()))
    except Exception:
        pass
    _CRON_LAST_CACHE = (now, entries)
    return entries


def _match_cron_last_run(cmd: str, entries: list[tuple[str, str]]) -> str | None:
    clean = _strip_cron_comment(cmd)
    for ts, logged_cmd in reversed(entries):
        if logged_cmd == clean or logged_cmd == cmd:
            return ts
        # Fallback: match script path if journal truncates or differs slightly
        if clean and len(clean) > 12 and clean[:40] in logged_cmd:
            return ts
    return None


def get_paused_watchdogs() -> list[str]:
    """Return crontab lines currently paused by ops-panel."""
    with _CRONTAB_LOCK:
        try:
            raw = subprocess.check_output(["crontab", "-l"], text=True, timeout=3, stderr=subprocess.DEVNULL)
        except Exception:
            return []
    return [ln for ln in raw.splitlines() if ln.strip().startswith(OPS_PAUSED_PREFIX)]


def set_watchdog_paused(watchdog_match: str, paused: bool) -> tuple[bool, bool]:
    """Pause or resume matching watchdog.sh line in op's crontab.
    Returns (ok, changed).
    """
    if not watchdog_match:
        return True, False
    with _CRONTAB_LOCK:
        try:
            raw = subprocess.check_output(["crontab", "-l"], text=True, timeout=3, stderr=subprocess.DEVNULL)
        except Exception:
            return False, False

        lines = raw.splitlines()
        new_lines: list[str] = []
        changed = False
        for ln in lines:
            s = ln.strip()
            if paused:
                if s and not s.startswith("#") and watchdog_match in s:
                    new_lines.append(f"{OPS_PAUSED_PREFIX}{ln}")
                    changed = True
                else:
                    new_lines.append(ln)
            else:
                if s.startswith(OPS_PAUSED_PREFIX) and watchdog_match in s:
                    new_lines.append(ln.replace(OPS_PAUSED_PREFIX, "", 1))
                    changed = True
                else:
                    new_lines.append(ln)

        if not changed:
            return True, False

        new_raw = "\n".join(new_lines) + "\n"
        res = subprocess.run(["crontab", "-"], input=new_raw, text=True, capture_output=True, timeout=5)
        if res.returncode != 0:
            return False, False
        return True, True


def _parse_crontab_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        raw = subprocess.check_output(["crontab", "-l"], text=True, timeout=3, stderr=subprocess.DEVNULL)
    except Exception:
        return []

    last_entries = _get_cron_last_runs()
    now = dt.datetime.now(TZ)
    tasks: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(raw.splitlines(), start=1):
        stripped = raw_line.strip()
        is_paused = stripped.startswith(OPS_PAUSED_PREFIX)
        if is_paused:
            stripped = stripped[len(OPS_PAUSED_PREFIX):].strip()
        elif not stripped or stripped.startswith("#"):
            continue
        # Skip env assignments like SHELL=/bin/bash
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", stripped):
            continue

        line_hash = hashlib.sha1(raw_line.encode("utf-8")).hexdigest()[:12]
        if stripped.startswith("@"):
            parts = stripped.split(None, 1)
            if len(parts) < 2:
                continue
            schedule, cmd = parts[0], parts[1].strip()
        else:
            parts = stripped.split(None, 5)
            if len(parts) < 6:
                continue
            schedule = " ".join(parts[:5])
            cmd = parts[5].strip()

        is_reboot = schedule.lower() == "@reboot"
        nxt = next_cron_run(schedule, now)
        last_ts = _match_cron_last_run(cmd, last_entries)
        sys_id, sys_name = _attribute_system(cmd, config)

        # Extract human-friendly short name
        clean_cmd = _strip_cron_comment(cmd)
        first_tok = clean_cmd.split()[-1] if clean_cmd else cmd
        for tok in clean_cmd.split():
            if tok.startswith("/") and (tok.endswith(".sh") or tok.endswith(".py")):
                first_tok = tok
                if tok.endswith(".py"):
                    break
        short_name = Path(first_tok).name if "/" in first_tok else clean_cmd[:40]
        if is_reboot:
            short_name = f"@reboot {short_name}"

        tasks.append({
            "id": f"cron:{line_no}:{line_hash}",
            "source": "cron",
            "line_no": line_no,
            "sha1": line_hash,
            "system_id": sys_id,
            "system_name": sys_name,
            "name": short_name,
            "command": cmd,
            "schedule": schedule,
            "next_run": None if is_paused else (nxt.isoformat() if nxt else None),
            "next_in_sec": None if is_paused else (int((nxt - now).total_seconds()) if nxt else None),
            "last_run": last_ts,
            "last_result": "已暂停(系统关闭)" if is_paused else ("重启触发" if is_reboot else ("已执行" if last_ts else "未知")),
            "enabled": not is_paused,
            "active_state": "paused" if is_paused else "active",
            "can_run": (not is_reboot) and (not is_paused),
            "run_disabled_reason": "对应系统已手动关闭并暂停探活" if is_paused else ("开机自启任务请通过系统重启按钮触发" if is_reboot else ""),
            "can_toggle": False,
        })
    return tasks


def _parse_systemd_ts(val: str) -> dt.datetime | None:
    v = (val or "").strip()
    if not v or v in ("n/a", "-", "0"):
        return None
    # Typical format: "Fri 2026-12-04 13:50:00 CST"
    m = re.match(r"^(?:[A-Za-z]{3}\s+)?(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:\s+(\S+))?$", v)
    if m:
        try:
            naive = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            return naive.replace(tzinfo=TZ)
        except Exception:
            return None
    try:
        parsed = dt.datetime.fromisoformat(v)
        return parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)
    except Exception:
        return None


def _systemctl_show_batch(units: list[str], props: list[str], user: bool) -> dict[str, dict[str, str]]:
    if not units:
        return {}
    cmd = ["systemctl"]
    if user:
        cmd.append("--user")
    cmd.extend(["show", *units, "-p", ",".join(props)])
    try:
        out = subprocess.check_output(cmd, text=True, timeout=5, stderr=subprocess.DEVNULL)
    except Exception:
        return {}

    result: dict[str, dict[str, str]] = {}
    for block in out.strip().split("\n\n"):
        kv: dict[str, str] = {}
        for line in block.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        uid = kv.get("Id")
        if uid:
            result[uid] = kv
    return result


def _collect_systemd_timers(config: dict[str, Any], user: bool) -> list[dict[str, Any]]:
    cmd = ["systemctl"]
    if user:
        cmd.append("--user")
    cmd.extend(["list-units", "--type=timer", "--all", "--no-legend", "--plain"])
    try:
        out = subprocess.check_output(cmd, text=True, timeout=5, stderr=subprocess.DEVNULL)
    except Exception:
        return []

    timer_names: list[str] = []
    for line in out.splitlines():
        cols = line.split()
        if cols and cols[0].endswith(".timer"):
            timer_names.append(cols[0])
    if not timer_names:
        return []

    timer_props = [
        "Id", "Description", "Unit", "NextElapseUSecRealtime",
        "LastTriggerUSec", "ActiveState", "UnitFileState", "TimersCalendar",
    ]
    timers_info = _systemctl_show_batch(timer_names, timer_props, user=user)
    svc_names = [info.get("Unit", "") for info in timers_info.values() if info.get("Unit")]
    svc_info = _systemctl_show_batch(
        svc_names,
        ["Id", "Result", "ExecMainStatus", "ExecMainExitTimestamp", "ActiveState"],
        user=user,
    )

    allowed_globs = config.get("allowed_timer_globs", [])
    now = dt.datetime.now(TZ)
    tasks: list[dict[str, Any]] = []
    for tname in timer_names:
        t = timers_info.get(tname, {})
        svc_unit = t.get("Unit", "")
        s = svc_info.get(svc_unit, {})
        nxt = _parse_systemd_ts(t.get("NextElapseUSecRealtime", ""))
        lst = _parse_systemd_ts(t.get("LastTriggerUSec", ""))
        sys_id, sys_name = _attribute_system(tname, config)

        cal = t.get("TimersCalendar", "")
        m_cal = re.search(r"OnCalendar=([^;}]+)", cal)
        schedule_str = m_cal.group(1).strip() if m_cal else (cal[:60] if cal else "systemd timer")

        res = s.get("Result", "")
        exit_code = s.get("ExecMainStatus", "")
        last_res = res
        if res == "success" or exit_code == "0":
            last_res = "成功 (0)"
        elif res:
            last_res = f"{res} ({exit_code})"

        unit_file_state = t.get("UnitFileState", "")
        active_state = t.get("ActiveState", "")
        enabled = unit_file_state == "enabled" or active_state == "active"

        is_allowed = user and any(fnmatch.fnmatch(tname, g) for g in allowed_globs)
        tasks.append({
            "id": f"{'user_timer' if user else 'sys_timer'}:{tname}",
            "source": "user_timer" if user else "sys_timer",
            "unit": tname,
            "service_unit": svc_unit,
            "system_id": sys_id,
            "system_name": sys_name,
            "name": tname.removesuffix(".timer"),
            "description": t.get("Description", ""),
            "command": svc_unit,
            "schedule": schedule_str,
            "next_run": nxt.isoformat() if nxt else None,
            "next_in_sec": int((nxt - now).total_seconds()) if nxt else None,
            "last_run": lst.isoformat() if lst else None,
            "last_result": last_res or "-",
            "service_state": s.get("ActiveState", ""),
            "enabled": enabled,
            "unit_file_state": unit_file_state,
            "active_state": active_state,
            "can_run": is_allowed,
            "can_toggle": is_allowed,
        })
    return tasks


def collect_all_tasks(config: dict[str, Any]) -> dict[str, Any]:
    cron_tasks = _parse_crontab_entries(config)
    user_timers = _collect_systemd_timers(config, user=True)
    sys_timers = _collect_systemd_timers(config, user=False)
    return {
        "tasks": cron_tasks + user_timers + sys_timers,
        "counts": {
            "cron": len(cron_tasks),
            "user_timer": len(user_timers),
            "sys_timer": len(sys_timers),
        },
        "generated_at": dt.datetime.now(TZ).isoformat(),
    }


def run_task_action(task_id: str, config: dict[str, Any], base_dir: Path) -> tuple[bool, str, dict[str, Any]]:
    """Execute a cron entry or user systemd timer immediately."""
    if task_id.startswith("user_timer:"):
        unit = task_id.split(":", 1)[1]
        allowed_globs = config.get("allowed_timer_globs", [])
        if not any(fnmatch.fnmatch(unit, g) for g in allowed_globs):
            return False, f"不允许操作该定时器: {unit}", {}
        info = _systemctl_show_batch([unit], ["Id", "Unit"], user=True).get(unit)
        if not info or not info.get("Unit"):
            return False, f"未找到定时器对应的服务: {unit}", {}
        svc = info["Unit"]
        res = subprocess.run(
            ["systemctl", "--user", "start", "--no-block", svc],
            capture_output=True, text=True, timeout=8,
        )
        if res.returncode != 0:
            return False, res.stderr.strip() or f"systemctl 返回码 {res.returncode}", {}
        return True, f"已触发 {svc}", {"service_unit": svc}

    if task_id.startswith("cron:"):
        parts = task_id.split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            return False, "无效的 cron 任务标识", {}
        target_line = int(parts[1])
        expected_sha = parts[2]

        raw = subprocess.check_output(["crontab", "-l"], text=True, timeout=3)
        lines = raw.splitlines()
        if target_line < 1 or target_line > len(lines):
            return False, "crontab 行号已变更，请刷新任务列表后重试", {}
        raw_line = lines[target_line - 1]
        actual_sha = hashlib.sha1(raw_line.encode("utf-8")).hexdigest()[:12]
        if actual_sha != expected_sha:
            return False, "crontab 内容已变更，校验未通过，请刷新后重试", {}

        stripped = raw_line.strip()
        if stripped.startswith("@"):
            sp = stripped.split(None, 1)
            sched, cmd = sp[0], sp[1].strip() if len(sp) > 1 else ""
        else:
            sp = stripped.split(None, 5)
            sched = " ".join(sp[:5])
            cmd = sp[5].strip() if len(sp) >= 6 else ""

        if sched.lower() == "@reboot":
            return False, "@reboot 任务不支持直接触发，请使用对应系统的重启功能", {}
        if not cmd:
            return False, "空命令", {}

        clean_cmd = _strip_cron_comment(cmd)
        logs_dir = base_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
        out_log = logs_dir / f"run-{target_line}-{stamp}.log"
        # Always write invocation header; if command has own redirection, stdout still goes there
        if ">" in clean_cmd:
            fh = open(os.devnull, "ab")
            log_note = "输出遵循原命令重定向"
        else:
            fh = open(out_log, "ab")
            log_note = f"输出已写入 {out_log.name}"
        try:
            proc = subprocess.Popen(
                ["bash", "-c", cmd],
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            fh.close()
        return True, f"已启动后台执行 (PID {proc.pid})，{log_note}", {"pid": proc.pid, "log": str(out_log)}

    return False, "不支持执行该类型任务", {}


def toggle_timer_action(task_id: str, enable: bool, config: dict[str, Any]) -> tuple[bool, str]:
    if not task_id.startswith("user_timer:"):
        return False, "仅允许启停用户级白名单定时器"
    unit = task_id.split(":", 1)[1]
    allowed_globs = config.get("allowed_timer_globs", [])
    if not any(fnmatch.fnmatch(unit, g) for g in allowed_globs):
        return False, f"定时器不在白名单中: {unit}"
    verb = "enable" if enable else "disable"
    res = subprocess.run(
        ["systemctl", "--user", verb, "--now", unit],
        capture_output=True, text=True, timeout=10,
    )
    if res.returncode != 0:
        return False, res.stderr.strip() or f"systemctl {verb} 失败 ({res.returncode})"
    return True, f"已{'启用' if enable else '停用'} {unit}"
