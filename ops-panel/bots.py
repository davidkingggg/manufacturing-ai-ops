"""Read-only collector for DingTalk bot configs, rules, recent dispatches, and test-send."""
from __future__ import annotations

import ast
import base64
import datetime as dt
import hashlib
import hmac
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

# 部署根目录（脱敏后统一为 /home/deploy，实际部署请按需调整）
PICKUP_DIR = Path("/home/deploy/pickup-system")
DELIVERY_DIR = Path("/home/deploy/delivery-system")
COCKPIT_DIR = Path("/home/deploy/apps/sales-cockpit")
FORECAST_DIR = Path("/home/deploy/apps/forecast-watcher")


def mask_webhook_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    return re.sub(
        r"(access_token=)([A-Za-z0-9_-]+)",
        lambda m: m.group(1) + m.group(2)[:6] + "***",
        u,
    )


def redact_secrets(text: str) -> str:
    if not text:
        return text
    s = re.sub(
        r"(access_token=)([A-Za-z0-9_-]+)",
        lambda m: m.group(1) + m.group(2)[:6] + "***",
        text,
    )
    s = re.sub(r"(sign=)([^&\s\"']+)", r"\1***", s)
    s = re.sub(
        r'((?:"|\')?(?:secret|DINGTALK_SECRET|WEBHOOK_SECRET_[A-Z0-9_]+|OPS_SESSION_SECRET|OPS_PASSWORD_HASH)(?:"|\')?\s*[:=]\s*(?:"|\')?)([^\s"\',}]+)',
        r"\1***",
        s,
        flags=re.IGNORECASE,
    )
    return s


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                v = v[1:-1]
            if k:
                out[k] = v
    except OSError:
        pass
    return out


def _load_env_with_fallback(app_dir: Path) -> dict[str, str]:
    vars_map = _parse_env_file(app_dir / ".env")
    fb = (vars_map.get("DINGTALK_ENV_FALLBACK") or "").strip()
    if fb:
        fb_vars = _parse_env_file(Path(fb))
        for k, v in fb_vars.items():
            if k not in vars_map and v:
                vars_map[k] = v
    return vars_map


def _parse_webhook_event_defs(security_py: Path) -> list[dict[str, str]]:
    if not security_py.is_file():
        return []
    try:
        tree = ast.parse(security_py.read_text(encoding="utf-8", errors="replace"))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "WEBHOOK_EVENT_DEFS":
                        val = ast.literal_eval(node.value)
                        if isinstance(val, list):
                            return [item for item in val if isinstance(item, dict)]
    except Exception:
        pass
    return []


def _query_ro_sqlite(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _collect_pickup_like(
    sys_id: str,
    sys_name: str,
    app_dir: Path,
    event_defs: list[dict[str, str]],
) -> tuple[dict[str, Any], dict[str, tuple[str, str, str]]]:
    """Collect pickup or delivery bot configuration and recent records.
    Returns (public_payload, secret_targets_map).
    """
    db_path = app_dir / "data" / "pickup.db"
    env_map = _load_env_with_fallback(app_dir)
    targets: dict[str, tuple[str, str, str]] = {}

    rows = _query_ro_sqlite(db_path, "SELECT value FROM system_settings WHERE key='dingtalk_webhooks_json'")
    groups_public: list[dict[str, Any]] = []
    env_fallback_active = False

    if rows:
        try:
            parsed = json.loads(rows[0].get("value") or "[]")
            if isinstance(parsed, list):
                for idx, g in enumerate(parsed):
                    if not isinstance(g, dict):
                        continue
                    gid = str(g.get("id") or f"wh_{idx + 1}")
                    name = str(g.get("name") or gid)
                    url = str(g.get("webhook_url") or "").strip()
                    secret = str(g.get("secret") or "").strip()
                    target_id = f"{sys_id}:group:{gid}"
                    if url:
                        targets[target_id] = (url, secret, f"{sys_name} - {name}")
                    groups_public.append({
                        "target_id": target_id,
                        "id": gid,
                        "name": name,
                        "enabled": bool(g.get("enabled", True)),
                        "webhook_masked": mask_webhook_url(url),
                        "secret_configured": bool(secret),
                        "keyword": str(g.get("keyword") or ""),
                        "region_filter": str(g.get("region_filter") or "all"),
                        "at_mode": str(g.get("at_mode") or "none"),
                        "events": [str(e) for e in (g.get("events") or [])],
                        "source": "db",
                        "can_test": bool(url),
                    })
        except Exception:
            pass
    else:
        env_url = (env_map.get("DINGTALK_BIZ_WEBHOOK") or env_map.get("DINGTALK_WEBHOOK") or "").strip()
        env_sec = (env_map.get("DINGTALK_SECRET") or "").strip()
        if env_url:
            env_fallback_active = True
            target_id = f"{sys_id}:env"
            targets[target_id] = (env_url, env_sec, f"{sys_name} - 环境变量默认群")
            groups_public.append({
                "target_id": target_id,
                "id": "env_default",
                "name": "环境变量默认群 (DINGTALK_WEBHOOK)",
                "enabled": True,
                "webhook_masked": mask_webhook_url(env_url),
                "secret_configured": bool(env_sec),
                "keyword": "",
                "region_filter": "all",
                "at_mode": "none",
                "events": [e["key"] for e in event_defs],
                "source": "env",
                "can_test": True,
            })

    # Recent notification records
    recent: list[dict[str, Any]] = []
    notif_rows = _query_ro_sqlite(
        db_path,
        "SELECT id, shipment_id, channel, event, target, sent_at, result, created_at "
        "FROM dl_notifications ORDER BY id DESC LIMIT 50",
    )
    for r in notif_rows:
        recent.append({
            "time": r.get("sent_at") or r.get("created_at") or "",
            "event": r.get("event") or "",
            "channel": r.get("channel") or "",
            "target": redact_secrets(str(r.get("target") or "")),
            "result": r.get("result") or "",
            "detail": f"运单 #{r.get('shipment_id')}",
        })

    if not recent and sys_id == "pickup":
        # Check cron_jobs.log tail for pickup scheduled notifications
        cron_log = app_dir / "cron_jobs.log"
        if cron_log.is_file():
            try:
                lines = cron_log.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]
                for ln in reversed(lines):
                    if ln.strip():
                        recent.append({
                            "time": "",
                            "event": "cron_jobs",
                            "channel": "dingtalk",
                            "target": "-",
                            "result": "log",
                            "detail": redact_secrets(ln[:200]),
                        })
            except OSError:
                pass

    return {
        "system_id": sys_id,
        "system_name": sys_name,
        "env_fallback_active": env_fallback_active,
        "groups": groups_public,
        "event_defs": event_defs,
        "recent": recent[:50],
    }, targets


def _collect_cockpit() -> tuple[dict[str, Any], dict[str, tuple[str, str, str]]]:
    cfg_dir = COCKPIT_DIR / "config"
    env_map = _load_env_with_fallback(COCKPIT_DIR)
    targets: dict[str, tuple[str, str, str]] = {}

    routes_raw: dict[str, Any] = {}
    try:
        routes_raw = json.loads((cfg_dir / "routes.json").read_text(encoding="utf-8"))
    except Exception:
        pass

    groups_public: list[dict[str, Any]] = []
    for rk, rv in routes_raw.items():
        if not isinstance(rv, dict):
            continue
        w_env = str(rv.get("webhook_env") or "")
        s_env = str(rv.get("secret_env") or "")
        url = (env_map.get(w_env) or "").strip()
        sec = (env_map.get(s_env) or "").strip()
        target_id = f"cockpit:route:{rk}"
        if url:
            targets[target_id] = (url, sec, f"营销驾驶舱 - {rk} ({rv.get('description', '')})")
        groups_public.append({
            "target_id": target_id,
            "id": rk,
            "name": f"{rk} · {rv.get('description', '')}",
            "webhook_env": w_env,
            "secret_env": s_env,
            "webhook_masked": mask_webhook_url(url),
            "secret_configured": bool(sec),
            "can_test": bool(url),
        })

    rules_raw: dict[str, Any] = {}
    try:
        rules_raw = json.loads((cfg_dir / "rules.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    rules_list: list[dict[str, Any]] = []
    for rid, r in rules_raw.items():
        if not isinstance(r, dict):
            continue
        rules_list.append({
            "id": rid,
            "name": r.get("name", rid),
            "enabled": bool(r.get("enabled", False)),
            "severity": r.get("severity", ""),
            "group": r.get("group", ""),
            "sources": r.get("sources", []),
            "pending_reason": r.get("pending_reason", ""),
        })

    db_path = COCKPIT_DIR / "data" / "cockpit.db"
    dispatch_rows = _query_ro_sqlite(
        db_path,
        "SELECT dedup_key, alert_no, slot, sent_at, channel, result "
        "FROM dispatch_log ORDER BY sent_at DESC LIMIT 50",
    )
    rule_runs = _query_ro_sqlite(
        db_path,
        "SELECT run_id, slot, run_date, started_at, finished_at, collected, dispatched, failed, status "
        "FROM rule_run ORDER BY run_id DESC LIMIT 20",
    )
    recent = [
        {
            "time": r.get("sent_at") or "",
            "event": f"slot:{r.get('slot', '')}",
            "channel": r.get("channel") or "",
            "target": r.get("alert_no") or r.get("dedup_key") or "",
            "result": r.get("result") or "",
            "detail": r.get("dedup_key") or "",
        }
        for r in dispatch_rows
    ]

    return {
        "system_id": "cockpit",
        "system_name": "营销驾驶舱",
        "groups": groups_public,
        "rules": rules_list,
        "rule_runs": rule_runs,
        "recent": recent,
    }, targets


def _collect_forecast() -> tuple[dict[str, Any], dict[str, tuple[str, str, str]]]:
    cfg_dir = FORECAST_DIR / "config"
    env_map = _load_env_with_fallback(FORECAST_DIR)
    targets: dict[str, tuple[str, str, str]] = {}

    schedule: dict[str, Any] = {}
    try:
        schedule = json.loads((cfg_dir / "schedule.json").read_text(encoding="utf-8"))
    except Exception:
        pass

    webhooks_raw: list[dict[str, Any]] = []
    try:
        data = json.loads((cfg_dir / "webhooks.json").read_text(encoding="utf-8"))
        webhooks_raw = data.get("webhooks", []) if isinstance(data, dict) else []
    except Exception:
        pass

    groups_public: list[dict[str, Any]] = []
    for w in webhooks_raw:
        if not isinstance(w, dict):
            continue
        wid = str(w.get("id") or "")
        name = str(w.get("name") or wid)
        url = str(w.get("webhook_url") or "").strip()
        sec = str(w.get("secret") or "").strip()
        env_w = str(w.get("env_webhook") or "").strip()
        env_s = str(w.get("env_secret") or "").strip()
        if not url and env_w:
            url = (env_map.get(env_w) or "").strip()
        if not sec and env_s:
            sec = (env_map.get(env_s) or "").strip()
        target_id = f"forecast:webhook:{wid}"
        if url:
            targets[target_id] = (url, sec, f"发货预测提醒 - {name}")
        groups_public.append({
            "target_id": target_id,
            "id": wid,
            "name": name,
            "description": w.get("description", ""),
            "env_webhook": env_w,
            "webhook_masked": mask_webhook_url(url),
            "secret_configured": bool(sec),
            "can_test": bool(url),
        })

    rules_list: list[dict[str, Any]] = []
    try:
        rdata = json.loads((cfg_dir / "rules.json").read_text(encoding="utf-8"))
        for r in (rdata.get("rules", []) if isinstance(rdata, dict) else []):
            if isinstance(r, dict):
                rules_list.append({
                    "id": r.get("id", ""),
                    "name": r.get("name", ""),
                    "enabled": bool(r.get("enabled", False)),
                    "group_id": r.get("group_id", ""),
                    "metric": r.get("metric", ""),
                    "group_by": r.get("group_by", ""),
                    "min_gap": r.get("min_gap", 0),
                })
    except Exception:
        pass

    recent: list[dict[str, Any]] = []
    reports_dir = FORECAST_DIR / "data" / "reports"
    if reports_dir.is_dir():
        files = sorted(reports_dir.glob("*.json"), key=lambda p: p.name, reverse=True)[:15]
        for fp in files:
            try:
                rep = json.loads(fp.read_text(encoding="utf-8"))
                run_at = rep.get("run_at", "")
                dry = bool(rep.get("dry_run", False))
                for item in rep.get("results", []):
                    sr = item.get("send_result")
                    sr_str = json.dumps(sr, ensure_ascii=False) if isinstance(sr, dict) else str(sr or "")
                    status = "dry_run" if dry else ("已发送" if item.get("notified") else ("未触发" if not item.get("triggered") else "未发送"))
                    recent.append({
                        "time": run_at,
                        "event": item.get("name") or item.get("rule_id") or "",
                        "channel": "dingtalk",
                        "target": item.get("group_name") or item.get("group_id") or "",
                        "result": status if not sr_str else f"{status} ({sr_str[:60]})",
                        "detail": item.get("title") or "",
                    })
                    if len(recent) >= 50:
                        break
            except Exception:
                continue
            if len(recent) >= 50:
                break

    return {
        "system_id": "forecast",
        "system_name": "发货预测提醒",
        "schedule": schedule,
        "groups": groups_public,
        "rules": rules_list,
        "recent": recent[:50],
    }, targets


def collect_bots_overview(tasks_data: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, tuple[str, str, str]]]:
    event_defs = _parse_webhook_event_defs(PICKUP_DIR / "backend" / "app" / "security.py")
    if not event_defs:
        event_defs = _parse_webhook_event_defs(DELIVERY_DIR / "backend" / "app" / "security.py")

    pickup_data, pickup_targets = _collect_pickup_like("pickup", "客户自提系统", PICKUP_DIR, event_defs)
    delivery_data, delivery_targets = _collect_pickup_like("delivery", "发货跟踪系统", DELIVERY_DIR, event_defs)
    cockpit_data, cockpit_targets = _collect_cockpit()
    forecast_data, forecast_targets = _collect_forecast()

    # Attach related scheduled tasks per system
    if tasks_data and isinstance(tasks_data.get("tasks"), list):
        by_sys: dict[str, list[dict[str, Any]]] = {}
        for t in tasks_data["tasks"]:
            sid = t.get("system_id", "")
            by_sys.setdefault(sid, []).append({
                "id": t.get("id"),
                "name": t.get("name"),
                "schedule": t.get("schedule"),
                "next_run": t.get("next_run"),
                "last_run": t.get("last_run"),
                "enabled": t.get("enabled"),
            })
        pickup_data["related_tasks"] = by_sys.get("pickup", [])
        delivery_data["related_tasks"] = by_sys.get("delivery", [])
        cockpit_data["related_tasks"] = by_sys.get("cockpit", [])
        forecast_data["related_tasks"] = by_sys.get("forecast", [])

    all_targets = {}
    all_targets.update(pickup_targets)
    all_targets.update(delivery_targets)
    all_targets.update(cockpit_targets)
    all_targets.update(forecast_targets)

    return {
        "systems": [pickup_data, delivery_data, cockpit_data, forecast_data],
        "generated_at": dt.datetime.now(TZ).isoformat(),
    }, all_targets


def _build_signed_url(webhook_url: str, secret: str) -> str:
    if not secret:
        return webhook_url
    ts = str(int(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}"
    hmac_code = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code).decode("utf-8"))
    sep = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{sep}timestamp={ts}&sign={sign}"


def test_send_bot(target_id: str) -> tuple[bool, str, dict[str, Any]]:
    _, targets = collect_bots_overview()
    if target_id not in targets:
        return False, f"未找到可测试的机器人目标: {target_id}", {}

    webhook_url, secret, label = targets[target_id]
    signed_url = _build_signed_url(webhook_url, secret)
    now_str = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "msgtype": "text",
        "text": {"content": f"【运维面板】机器人连通性测试 {now_str}"},
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        signed_url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw": redact_secrets(raw)}
            errcode = parsed.get("errcode")
            errmsg = parsed.get("errmsg", "")
            ok = errcode == 0
            msg = f"钉钉返回 errcode={errcode}, errmsg={errmsg}" if errcode is not None else redact_secrets(raw[:200])
            return ok, msg, {"target_label": label, "response": parsed}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:200]
        return False, f"HTTP {e.code}: {redact_secrets(err_body)}", {"target_label": label}
    except Exception as e:
        return False, f"请求异常: {redact_secrets(str(e))}", {"target_label": label}
