# 01 · 整体架构与跨系统约束

本文说明这套系统群为什么这样分层、共享什么、以及在哪些地方必须保持一致。

---

## 1. 部署拓扑

单台 Linux 服务器（4C / 8G / Ubuntu 24.04），无容器、无编排、无云服务。所有应用以 systemd 用户级 unit 或 `start.sh` + `watchdog.sh` 两种方式托管，全部监听 `127.0.0.1`，由 Caddy 在 `0.0.0.0` 上做 TLS 终止与子路径反代。

```mermaid
flowchart TB
    U["外部访问"] -->|":443 TLS"| GW["Caddy 网关"]

    GW -->|"/pickup/*"| P["客户自提<br/>127.0.0.1:19320"]
    GW -->|"/d/*"| D["发货跟踪<br/>127.0.0.1:19321"]
    GW -->|"/cockpit/*"| S["营销驾驶舱<br/>127.0.0.1:9321"]
    GW -->|"/ops/*"| O["运维面板<br/>127.0.0.1:19323"]
    GW -->|"/trade/*"| T["外贸单证 AI<br/>127.0.0.1:8000"]
    GW -->|"/forecast/*"| F["发货预测提醒<br/>127.0.0.1:19322"]

    P -.共用.-> DB[("pickup.db")]
    D -.共用.-> DB
    S --> DB2[("cockpit.db")]
    F --> DB2
    O -.只读.-> DB
    O -.只读.-> DB2
```

### 为什么用子路径而不是子域名

- 只有一张证书、一个 443 端口，不依赖 DNS 泛解析
- 内网环境里 `https://10.0.0.10/pickup/` 比记六个域名现实
- 代价：**所有前端必须能正确处理非根路径**——静态资源用相对路径，SPA 路由用 hash 或前缀注入，Cookie 的 `Path` 必须显式设为 `/ops`、`/pickup` 这类子路径

运维面板的入口刻意**没有**放在网关导航首页，只保留直接地址，减少暴露面。

### 端口规划

| 段 | 用途 |
| --- | --- |
| `9320` | 网关自身 |
| `9321` | 需要 HTTPS 的业务系统（自签/TLS 直连） |
| `19320`–`19323` | HTTP 业务系统与面板，便于区分与批量防火墙规则 |
| `8000` | 早期接入的独立服务，保持兼容未迁移 |

---

## 2. 进程托管：两种模式的取舍

| 模式 | 适用 | 实现 | 优点 | 缺点 |
| --- | --- | --- | --- | --- |
| **systemd --user** | 后期系统（驾驶舱、单证 AI） | `~/.config/systemd/user/*.service` | 自动重启、日志进 journal、`Restart=always` | 需要 `loginctl enable-linger` 才能在无登录时存活 |
| **start.sh + watchdog.sh** | 早期系统（自提、发货、预测） | 脚本内用端口 + `server.pid` 优雅停止，crontab 每 2 分钟探活 | 完全可控、不依赖 systemd 行为、便于热更 | 探活有最长 2 分钟空窗；必须处理「手动关闭 vs 自动拉起」冲突 |

**watchdog 与手动关闭的冲突**是这套架构里最容易出事故的点，解法见运维面板的「暂停/恢复 crontab 行」机制（`# [ops-paused]` 前缀注释）。

---

## 3. 共享数据模型

自提与发货共用 `pickup.db`，这是全系统唯一的强耦合点。

```mermaid
erDiagram
    CUSTOMER ||--o{ CONTRACT : "拥有"
    CONTRACT ||--o{ PICKUP_ORDER : "自提履约"
    CONTRACT ||--o{ DL_SHIPMENT : "发货履约"
    CUSTOMER ||--o{ LETTER_UPLOAD : "上传"

    CUSTOMER {
        int id PK
        string name
        string access_token "免登链接令牌"
        bool delivery_enabled
        string delivery_token
    }
    CONTRACT {
        int id PK
        string contract_no "发货侧唯一键"
        int customer_id FK
        string fulfillment_mode "self | delivery"
        string grade "发货侧固定为空"
        float reserved_tonnage "在途预占"
        float actual_tonnage "已发累计"
    }
    PICKUP_ORDER {
        int id PK
        int contract_id FK
        string plate_no
        bool ai_has_stamp
        bool unsealed_pending
    }
    DL_SHIPMENT {
        int id PK
        int contract_id FK
        string shipment_no
        float plan_tonnage
        string status
        float lat
        float lng
    }
```

### 隔离规则

| 维度 | 自提 | 发货 |
| --- | --- | --- |
| `fulfillment_mode` | `self` | `delivery` |
| 路由前缀 | `/api/*` | `/api/dl/*` |
| 前端入口 | `/`、`/c/<token>` | `/d/*`、`/d/c/<token>` |
| 登录 Cookie | `session` | `dl_session`（JWT `scope="dl"`） |
| 合同 `grade` | 有值（规格等级） | 固定 `""`，实现「1 合同号 = 1 发货合同」 |

**红线**：修改发货侧时不得改动自提的表结构与接口；反之亦然。两侧共享 `customers` / `contracts`，任何列变更必须走 `run_migrations()` 的幂等迁移。

---

## 4. 幂等迁移机制

没有 Alembic。`main.py` 里的 `run_migrations()` 在每次启动时执行，靠两种手段保证幂等：

```python
# ① 列级迁移：不存在才 ALTER
MIGRATIONS = [
    ("contracts", ("delivery_token", "TEXT")),
    ("pickup_orders", ("resealed_letter_file", "TEXT")),
    # ...
]

# ② 数据级迁移：用 system_settings 的 mig_* 键做一次性开关
if not get_setting("mig_2024_backfill_fulfillment_mode"):
    conn.execute("UPDATE contracts SET fulfillment_mode='self' WHERE ...")
    set_setting("mig_2024_backfill_fulfillment_mode", "1")
```

好处是重启任意次都安全，坏处是**迁移逻辑会随时间堆积**——所以每次新增列必须同时改 `models.py` 与 `MIGRATIONS`，否则重启后 ORM 查询会因缺列直接 500。

---

## 5. 统一通知层：钉钉多群路由

四个系统各自往不同群推消息（分厂区、分业务线）。早期是每个系统读自己的 `.env` 里一个 `DINGTALK_WEBHOOK`，后来收敛为**统一事件路由引擎**（位于自提系统的 `security.py`）：

```python
WEBHOOK_EVENT_DEFS = [  # 16 个事件，分 biz / sec 两类
    {"key": "order_created", "type": "biz", "label": "新提货单"},
    {"key": "unsealed_alert", "type": "biz", "label": "无章提货函"},
    {"key": "login_anomaly", "type": "sec", "label": "异地登录"},
    # ...
]
```

- 配置存 `system_settings.dingtalk_webhooks_json`（多群列表：id / name / url / secret / keyword / region_filter / at_mode / events）
- 兼容策略：DB 中**无该键**时回退读 `.env` 的 `DINGTALK_BIZ_WEBHOOK`；一旦在设置界面保存过（哪怕空列表），即以 DB 为准
- `region`（`east` / `west` / `""`）用于分厂区过滤
- `@指定人员` 从 `users.phone` + `users.dingtalk_id` 解析，在 markdown 末尾拼 `@手机号`
- **加签密钥在读取接口与审计日志中必须脱敏**，更新时用 `"__KEEP__"` 哨兵保留原值

> 实现约束：`security.py` 被 `main.py`、`auth.py`、`utils.py` 顶层导入，因此其内部访问 `SessionLocal` / `SystemSetting` / `User` **必须延迟导入**，否则循环导入直接启动失败。

---

## 6. 安全分层

| 层 | 措施 | 说明 |
| --- | --- | --- |
| 网络 | 全绑 `127.0.0.1` + 网关反代 | 外部只能经 Caddy 进入 |
| 内网准入 | `is_admin_network(ip)` | 管理端敏感接口（账号、权限、设置、Webhook）双重校验 |
| 真实 IP | 可信代理头解析 | 仅信任网关注入的 `X-Real-IP`，防止伪造绕过限流与准入 |
| 认证 | JWT（业务）/ HMAC 签名会话（面板） | — |
| 授权 | 四级角色 + `perm_mask` 位运算 | 行级数据隔离：业务员只能看本人归属 |
| 限流 | 滑动窗口 + 锁定 | 面板：10 分钟 5 次失败锁 15 分钟 |
| 审计 | `audit_logs` 全量写操作 | `before/after` 快照，敏感字段脱敏后入库 |
| 密钥 | `.env` 0600 + 输出侧脱敏 | 禁止打印、禁止提交、文档只写变量名 |

---

## 7. 这套架构的已知代价

诚实记录，便于日后判断是否该重构：

1. **单点**：一台机器挂了全挂。缓解手段是每日 02:30 加密备份 SQLite，但恢复是手动的
2. **SQLite 写锁**：自提与发货共用一库，高峰期写入会短暂排队。当前业务量（日均数百单）无感，量级再上一个数量级必须换 PG
3. **无 CI**：语法检查与单测靠人工按流程执行，存在遗漏风险
4. **前端无构建**：原生 JS 单文件已到数千行，靠 `bun build` 做语法校验，可维护性在下降
5. **迁移堆积**：`run_migrations()` 已积累数十条，缺乏版本化管理
