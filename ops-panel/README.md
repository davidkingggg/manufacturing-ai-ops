# ops-panel · 轻量级服务器运维面板

为单台 Linux 服务器提供的 Web 运维监控与管理面板。**纯 Python 3.12 标准库**实现，前端原生 HTML/CSS/JS，无任何外部 CDN 依赖，可完全离线运行；通过 Caddy 统一网关暴露在 `/ops/` 子路径下。

## 访问地址

- 经网关访问：`https://<网关地址>/ops/`
- 为减少暴露面，**未在网关导航首页公开入口**，请直接收藏或手动输入 `/ops/` 访问。

## 功能概览

1. **总览** — CPU / 内存 / 磁盘 / 系统负载 / 网络吞吐实时卡片与近 1 小时折线图；6 个受管实例的运行状态、PID、运行时长、端口与健康探测；进程 Top 10。
2. **系统与日志** — 各业务系统安全重启（自动识别 `start.sh` 或 `systemctl --user`；**不支持在界面内重启面板自身**）、多日志源尾部查看、5 秒自动刷新、关键字高亮过滤。
3. **定时任务** — 汇总 `crontab`、用户级 `systemd timer`（可操作白名单内）与系统级 `systemd timer`（只读），显示下次执行倒计时、上次执行时间与结果，支持白名单任务立即执行与启停。
4. **机器人** — 统一查看 4 个业务系统的钉钉 Webhook 群（Token 脱敏）、事件订阅矩阵、规则配置、调度时间、最近推送记录，并支持向指定群发送连通性测试消息。
5. **操作记录** — 持久化审计日志 `data/audit.log`（登录、系统重启、任务触发/启停、机器人测试发送）。

## 目录与文件

| 文件 | 职责 |
| --- | --- |
| `server.py` | HTTP 服务、路由、会话签名、登录限流、审计、系统启停编排 |
| `collectors.py` | 主机指标采集、进程采样、端口/PID 映射、并发健康探测 |
| `tasks.py` | cron 表达式解析与下次执行推算、systemd timer 采集、白名单执行 |
| `bots.py` | 钉钉多群配置聚合、密钥脱敏、加签发送、连通性测试 |
| `set_password.py` | PBKDF2 密码哈希与 `.env` 写入（0600） |
| `config.json` | 受管系统清单（端口、健康地址、日志源、重启方式） |
| `ops-panel.service` | systemd 用户级 unit |
| `deploy.ps1` | Windows PowerShell 一键部署（scp + 远端初始化） |
| `static/` | 单页前端（5 个标签页、Canvas 折线图、无框架） |

## 安装与启动

```bash
# 1. 部署到目标目录
mkdir -p /home/deploy/apps/ops-panel/{static,data,logs}

# 2. 生成密码（写入 .env，权限 0600）
cp .env.example .env
python3 set_password.py                 # 随机 16 位密码
python3 set_password.py --password '自定义密码'

# 3. 安装 systemd 用户级服务
cp ops-panel.service ~/.config/systemd/user/
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload
systemctl --user enable --now ops-panel.service

# 4. 验证
systemctl --user status ops-panel.service --no-pager
curl -fsS http://127.0.0.1:19323/ -o /dev/null -w '%{http_code}\n'
```

也可直接前台运行调试：

```bash
python3 server.py --host 127.0.0.1 --port 19323
```

## 修改或重置密码

```bash
cd /home/deploy/apps/ops-panel
python3 set_password.py                    # 生成新的 16 位随机密码
python3 set_password.py --password '新密码'  # 或指定自定义密码
systemctl --user restart ops-panel.service  # 重启生效
```

## 配置说明

`config.json` 定义受管系统。每个系统条目：

| 字段 | 说明 |
| --- | --- |
| `id` / `name` | 系统标识与显示名 |
| `port` / `proto` / `health_url` | 端口、协议、健康探测地址 |
| `insecure_tls` | 自签证书时跳过校验 |
| `restart` / `stop` | 启停方式：`script`（执行启动脚本）/ `systemd_user`（白名单 unit）/ `forecast`（pid 文件模式）/ `null`（不允许） |
| `prefixes` | 用于把 cron 命令归属到系统的路径前缀 |
| `logs` | 日志源：`path`（文件 tail）或 `journal_unit`（journalctl） |

顶层白名单（**安全核心，勿随意放宽**）：

```json
"allowed_timer_globs": ["sales-cockpit-*.timer"],
"allowed_service_globs": ["sales-cockpit-*.service", "foreign-trade-web.service"]
```

> 本仓库中 `config.json` 的路径已脱敏为 `/home/deploy/...`。若目标路径不存在，对应卡片会显示「未运行」，不会抛错。

## 安全设计

| 机制 | 实现 |
| --- | --- |
| 会话 | `HMAC-SHA256(secret, "{exp}.{nonce}")`，Cookie `HttpOnly; Secure; SameSite=Strict; Path=/ops`，12h TTL |
| 密码 | PBKDF2-SHA256 / 260,000 迭代，校验时拒绝低迭代降级 |
| 限流 | 10 分钟 5 次失败 → 锁定 15 分钟，按 IP 隔离 |
| CSRF | 所有 POST 要求 `X-Requested-With: ops-panel` + `Content-Type: application/json` |
| 请求体 | 上限 64KB |
| 白名单 | 启停 systemd unit 前 `fnmatch` 校验；面板不允许重启自身 |
| 并发 | 同一目标操作加非阻塞锁，重复提交返回 409 |
| crontab 竞态 | 任务 ID 携带该行 sha1 前 12 位，执行前比对 |
| watchdog 冲突 | 关闭前把探活行注释为 `# [ops-paused]`，失败则取消整个关闭 |
| 密钥脱敏 | 所有输出统一过 `redact_secrets()`；更新配置用 `"__KEEP__"` 哨兵保留原值 |

## 部署与更新

在 Windows PowerShell 中执行：

```powershell
.\deploy.ps1
```

脚本会：创建远端目录 → `scp` 上传（排除 `.env` / `data` / `logs`）→ 统一换行符为 LF → 安装并重启 systemd 服务。

## 网关回滚

修改 Caddy 配置前请先备份（`Caddyfile.bak_<时间戳>`）。如需回滚 `/ops/` 路由：

```bash
cd /home/deploy/gateway
cp Caddyfile.bak_<时间戳> Caddyfile
./caddy validate --config Caddyfile --adapter caddyfile
./caddy reload --config Caddyfile --adapter caddyfile --address 127.0.0.1:2019
systemctl --user disable --now ops-panel.service
```

## 运行要求

- Linux（依赖 `/proc`、`ss`、`journalctl`、`crontab`）
- Python 3.11+（使用 `zoneinfo` 与 `X | Y` 类型语法）
- 无第三方依赖
