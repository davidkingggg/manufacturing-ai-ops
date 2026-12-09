# manufacturing-ai-ops

> 制造型企业辅助部门「AI 智能化落地」实践记录 · 脱敏个人存档
>
> 一套在单台 Linux 服务器上自建、自运维的内部 AI 业务系统群，以及为其配套的统一网关与自研运维面板。

本仓库是一份**脱敏后的个人技术记录**，用于回顾与展示我在企业内部推进 AI 落地的完整过程：从业务痛点识别、系统设计、AI 能力接入、到上线后的运维治理。仓库已移除真实企业名称、内网地址、账号凭据与业务数据，**仅保留可复用的架构思路与工程实现**。脱敏范围与逐项处理见 [docs/05-sanitization.md](docs/05-sanitization.md)。

---

## 一、项目背景

制造型企业的辅助部门（销售支持、物流跟单、单证、计划）长期被三类问题占据大量人力：

| 痛点 | 具体表现 | 我的判断 |
| --- | --- | --- |
| **单据靠人眼录入** | 提货函、发货单以 PDF/照片形式在微信群流转，跟单员逐张抄录车牌、吨位、合同号 | 这是 OCR + LLM 最成熟的落地场景，ROI 最高 |
| **进度靠人问** | 客户反复来电询问「我的货发了没有」，销售只能去问物流 | 信息不对称，用免登录链接即可消除 80% 询问 |
| **数据靠人汇总** | 日报、报价、预测分散在聊天记录与个人表格，管理层拿不到及时口径 | 需要一个能自动回写、自动督办的轻量驾驶舱 |

这四套系统不是「为了用 AI 而用 AI」，每一个都对应一条可量化的重复劳动。**共同约束**：部门没有专职研发、没有云预算、没有 DBA，服务器只有一台。

这条约束直接决定了全部技术选型，也是本仓库最值得看的部分。

---

## 二、我的角色与工作内容

作为辅助部门的业务骨干兼唯一的系统建设者，我承担了完整闭环：

- **需求侧**：梳理 4 条业务线的现有纸质/聊天流程，定义数据口径（合同—提货单—运单—过磅的吨位核算规则），说服业务方接受流程改造
- **设计侧**：确定「单机 + SQLite + 纯标准库 + 统一网关」的整体架构，划分系统边界与共享数据表
- **实现侧**：独立完成 5 套业务系统 + 1 套运维面板的后端、前端与部署脚本
- **AI 侧**：设计 OCR 三级降级链路、多模态识章、LLM 结构化抽取的提示词与校验兜底
- **运维侧**：自建监控面板、审计日志、白名单权限、灰度与回滚流程，独自承担 7×24 线上稳定性

---

## 三、系统全景

单台服务器（4C/8G，Ubuntu 24.04）上并列运行 6 个受管实例 + 1 个面板，全部绑定 `127.0.0.1`，由 Caddy 统一网关按子路径反代对外。

| # | 系统 | 形态 | 核心能力 | AI 介入点 |
| --- | --- | --- | --- | --- |
| 1 | **统一网关** | Caddy | 子路径反代、TLS 终止、单点入口 | — |
| 2 | **客户自提系统** | FastAPI + SQLite + 原生 SPA | 提货函识别、销售审核、物流开单/装车/过磅离厂、客户免登链接 | 多模态识章、车牌/牌号抽取 |
| 3 | **发货跟踪系统** | FastAPI + SQLite + PWA | 司机扫码建单、运单流转、GPS 落区县、客户进度查询 | 发货单 OCR、地址→行政区划解析 |
| 4 | **营销驾驶舱** | 纯 stdlib + 原生 JS + ECharts | 销售日报 5 大板块、报价闭环、预测完成度、规则提醒 | 钉钉多维表同步、规则引擎督办 |
| 5 | **外贸单证 AI** | FastAPI | 单证要素抽取与校验 | 文档结构化抽取 |
| 6 | **发货预测提醒** | 纯 stdlib + 定时任务 | 按规则扫描发货缺口并推送预警 | 规则计算 + 群机器人路由 |
| 7 | **运维面板**（本仓库含完整源码） | 纯 stdlib + 原生前端 | 主机监控、系统启停、定时任务、机器人配置、审计 | — |

> 说明：本仓库仅包含 **#7 运维面板** 的完整源码。其余系统因源码体量大且与业务数据强耦合，以设计文档形式收录于 `docs/`，保留架构、数据模型与关键算法说明。

### 架构图

```mermaid
flowchart TB
    subgraph Client["访问端"]
        C1["员工浏览器<br/>内网准入"]
        C2["客户手机<br/>免登 Token 链接"]
        C3["司机手机<br/>扫码 / PWA"]
    end

    subgraph Edge["统一网关层"]
        GW["Caddy<br/>TLS 终止 · 子路径反代<br/>/ops /pickup /d /cockpit"]
    end

    subgraph Apps["业务系统层 · 均绑定 127.0.0.1"]
        A2["客户自提<br/>:19320"]
        A3["发货跟踪<br/>:19321"]
        A4["营销驾驶舱<br/>:9321"]
        A5["外贸单证 AI<br/>:8000"]
        A6["发货预测提醒<br/>:19322"]
        A7["运维面板<br/>:19323"]
    end

    subgraph Data["数据层"]
        D1[("pickup.db<br/>自提 + 发货共用<br/>customers / contracts")]
        D2[("cockpit.db<br/>日报 / 报价 / 规则")]
        D3["文件存储<br/>上传附件 · 预览缓存"]
    end

    subgraph Ext["外部服务"]
        E1["LLM / 多模态模型<br/>OCR · 识章 · 抽取"]
        E2["钉钉群机器人<br/>Webhook + 加签"]
        E3["钉钉多维表<br/>只读同步"]
        E4["地磅系统"]
    end

    C1 --> GW
    C2 --> GW
    C3 --> GW
    GW --> A2 & A3 & A4 & A5 & A6 & A7

    A2 --> D1 & D3
    A3 --> D1 & D3
    A4 --> D2
    A6 --> D2

    A2 --> E1 & E2 & E4
    A3 --> E1 & E2
    A4 --> E2 & E3
    A6 --> E2

    A7 -.监控/启停.-> A2 & A3 & A4 & A5 & A6
```

---

## 四、关键技术决策

### 1. 零依赖优先：能在 stdlib 里写完的，不引框架

运维面板与营销驾驶舱**不使用任何第三方 Python 包**，前端不引 CDN，ECharts 本地离线内联。原因不是技术洁癖：

- 服务器无外网出站，`pip install` 不可用，一旦引入依赖就必须离线维护 wheel 包
- 无专职运维，依赖越少，两年后还能跑起来的概率越高
- 面板自身是「监控者」，它不能成为最脆弱的一环

代价是手写了 HTTP 服务、cron 表达式解析器、进程 CPU 采样等基础件——这些恰好构成了本仓库最有技术密度的部分。

### 2. 一库两系统：用 `fulfillment_mode` 做业务隔离

自提与发货本质是同一套「合同→运单→吨位」模型的两个履约分支。没有拆两个库，而是：

- 共享 `customers` / `contracts` 表，用 `fulfillment_mode = "self" | "delivery"` 区分
- 发货侧独立路由前缀 `/api/dl/*`、独立前端入口 `/d/*`、独立登录 Cookie（JWT `scope="dl"`）
- **硬约束**：改发货版不得破坏自提表结构与接口

收益是客户与合同主数据唯一，避免两个系统对同一客户重复建档；代价是所有改动都要做跨系统回归，这条纪律后来写进了维护红线。

### 3. OCR 三级降级：先便宜、后昂贵，先确定、后概率

单据识别不直接丢给视觉大模型，而是按成本与确定性排序：

```mermaid
flowchart LR
    P["上传 PDF/图片"] --> V{"矢量 PDF?"}
    V -- 是 --> R["① 文本规则直提<br/>命中关键字段即返回<br/>~毫秒级 · 零成本"]
    V -- 否 --> L["② 纯文本 LLM 兜底<br/>只发提取文本"]
    R -- 未命中 --> L
    L -- 失败/图片 --> M["③ 视觉 LLM<br/>多模态识章 · 抽字段"]
    M --> S["字段校验 + 人工复核队列"]
    L --> S
    R --> S
```

工程细节（踩过的坑）：

- 解析明细表时**只能取单一表块**，同时读 `extract_text()` 和 `extract_tables()` 会导致吨位翻倍
- 电子签章属于 PDF 表单/注释层，`pypdfium2` 默认不渲染，必须 `doc.init_forms()` + `may_draw_forms=True`，否则 AI 永远识别不到公章
- **红线**：OCR 绝不猜测或输出司机本人姓名与手机号，宁可留空让人填

### 4. 吨位核算：原子累加 + 四段式状态机

制造场景里「合同余量」是最容易算错的地方。最终放弃了「合同上填总量、下单时校验余量」的传统做法，改为**合同只做归属主档，吨位以运单为准**：

| 阶段 | 动作 | 效果 |
| --- | --- | --- |
| 建单 | 预占 | `reserved_tonnage += plan_tonnage` |
| 司机送达 | 暂结 | `reserved -= plan`，`actual += plan` |
| 跟单复核 | 按实发冲正 | `adjust_on_verify` 修正 `actual` |
| 作废 | 释放 | `release_on_void` 回退 `reserved` |

好处是彻底消除了「余量拦截」带来的业务阻塞——司机扫码时后台没建档也能放行建单，事后由跟单确认，用 `[待核对]` 标记兜住数据质量。

### 5. 地址 → 行政区划：本地 GeoJSON，不调外部 API

司机填的地址是自由文本（甚至带连字符的结构化串）。用本地 4.6MB 行政区划边界数据 + `divisions.json` 词典，实现 `parse_address_division(address)`，输出 `province / city / district / adcode`。

- 启动时 `warmup()` 预加载，耗时 4~5 秒（所以重启后要等几秒再探活）
- GPS 落区县与填报区县不一致时**不硬拦截**，只写事件备注——线下场景里定位漂移太常见，硬拦会直接卡死司机

### 6. 运维面板：不做数据库的监控系统

面板自己不存任何时序数据，全部现读现算：

| 指标 | 数据来源 |
| --- | --- |
| CPU / 内存 / 负载 / 网络 | `/proc/stat`、`/proc/meminfo`、`/proc/loadavg`、`/proc/net/dev` |
| 磁盘 | `os.statvfs("/")` |
| 进程 Top10 | 遍历 `/proc/<pid>/stat` + `cmdline`，两次采样差算 CPU% |
| 端口 → PID | `ss -ltnpH` 解析 |
| 服务健康 | 多线程并发 HTTP 探活，3s 超时 |
| 日志 | 文件 tail 或 `journalctl --user -u` |
| 定时任务 | `crontab -l` 解析 + `systemctl list-units --type=timer` |

内存里只保留 720 个采样点（5s 间隔 = 1 小时）的环形缓冲，重启即清零。**没有数据库就没有迁移、没有备份、没有膨胀**——这是它能在无人维护的情况下稳定跑下去的根本原因。

---

## 五、运维面板详解（含完整源码）

代码在 [`ops-panel/`](ops-panel/)，五个 Python 模块共约 1900 行 + 原生前端三件套。

| 模块 | 行数 | 职责 |
| --- | --- | --- |
| `server.py` | ~750 | HTTP 服务、路由、会话签名、限流、审计、系统启停编排 |
| `collectors.py` | ~390 | 主机指标采集、进程采样、端口/PID 映射、并发健康探测 |
| `tasks.py` | ~580 | cron 表达式解析与下次执行推算、systemd timer 采集、白名单执行 |
| `bots.py` | ~520 | 钉钉多群聊 Webhook 配置聚合、密钥脱敏、加签发送、连通性测试 |
| `set_password.py` | ~86 | PBKDF2 密码哈希生成与 `.env` 写入（0600） |
| `static/*` | ~1150 | 单页前端：5 个标签页、Canvas 手绘折线图、无框架 |

### 功能

1. **总览** — CPU/内存/磁盘/负载/网络实时卡片 + 近 1 小时折线；6 个受管实例的 PID、运行时长、端口与健康状态；进程 Top10
2. **系统与日志** — 按系统安全重启/关闭（自动识别 `start.sh` / `systemctl --user` / 自定义 pid 模式）、多日志源 tail、5s 自动刷新、关键字高亮
3. **定时任务** — 汇总 crontab + 用户级/系统级 systemd timer，显示下次执行倒计时、上次执行结果，支持白名单任务立即执行与启停
4. **机器人** — 聚合 4 个系统的钉钉群配置（Token 脱敏）、事件订阅矩阵、规则与调度、最近推送记录，支持向指定群发测试消息
5. **操作记录** — 持久化审计日志 `data/audit.log`

### 值得说明的工程实现

**① 无数据库的会话签名**

不用 JWT 库，手写 `HMAC-SHA256(secret, "{exp}.{nonce}")`，Cookie 带 `HttpOnly; Secure; SameSite=Strict; Path=/ops`，12 小时 TTL。密码用 PBKDF2-SHA256 / 260,000 迭代，`verify_password` 里还做了迭代次数下限校验，防止被降级攻击。

**② 登录限流**

滑动窗口：10 分钟内失败 5 次 → 锁定 15 分钟。锁定状态与失败时间戳都放内存字典，按 IP 隔离。

**③ 操作白名单（防误操作的核心）**

面板能启停生产服务，这是最大的风险面。三层收口：

```python
allowed_service_globs = ["sales-cockpit-*.service", "foreign-trade-web.service"]
allowed_timer_globs   = ["sales-cockpit-*.timer"]
```

- 重启/关闭 systemd 服务前 `fnmatch` 校验白名单，不在名单直接拒绝
- 面板**不允许重启自己**（`restart: null`），避免自杀式断连
- 同一目标的操作加 `TargetLocks` 非阻塞锁，重复点击返回 409

**④ crontab 行级 SHA1 校验（防竞态）**

面板按「行号」定位要执行的任务，但 crontab 随时可能被改。所以任务 ID 编码为 `cron:<行号>:<该行 sha1 前12位>`，执行前重新计算并比对，不匹配就要求刷新：

```python
if actual_sha != expected_sha:
    return False, "crontab 内容已变更，校验未通过，请刷新后重试", {}
```

**⑤ watchdog 暂停/恢复（防「关不掉」）**

业务系统都有 `watchdog.sh` 每 2 分钟探活拉起。如果面板只是 kill 进程，2 分钟后就会被拉回来。所以关闭前先把 crontab 里对应的 watchdog 行注释成 `# [ops-paused] ...`，重启时再恢复。这一步失败则**取消整个关闭操作**：

```python
if not ok_wd:
    return False, "暂停 crontab 探活任务失败，已取消关闭以防误重启"
```

**⑥ 密钥脱敏中间层**

所有对外输出（日志 tail、审计详情、Webhook 列表、异常消息）统一过一遍 `redact_secrets()`，正则覆盖 `access_token`、`sign`、`secret`、`OPS_SESSION_SECRET`、`OPS_PASSWORD_HASH`。更新配置时用哨兵值 `"__KEEP__"` 表示「保留原密钥」，避免前端拿到掩码后把真密钥覆盖掉。

**⑦ 钉钉加签发送**

```python
string_to_sign = f"{ts}\n{secret}"
sign = urllib.parse.quote_plus(base64.b64encode(hmac.new(secret, string_to_sign, sha256).digest()))
```

**⑧ cron 表达式解析**

支持 5 字段、`@daily` 等宏、`a-b/step`、`a,b`、月/星期英文缩写，正确处理「dom 与 dow 同时受限时取 OR」的 Vixie 语义，以及 `7 == 0`（周日）的边界。

---

## 六、安全与治理实践

| 层面 | 措施 |
| --- | --- |
| 网络 | 全部应用绑 `127.0.0.1`，仅网关对外；管理端接口叠加内网准入校验 `is_admin_network` |
| 认证 | JWT（业务系统）/ HMAC 签名会话（面板）；四级角色 + `perm_mask` 位运算权限 |
| 密钥 | 全部走 `.env`（0600），禁止打印/提交；输出侧强制脱敏；文档中仅出现变量名 |
| 审计 | 所有写操作落 `audit_logs`，含 `before/after` 快照（敏感字段脱敏后存储） |
| 变更 | 改前必须打时间戳备份包；改后 `py_compile` + `bun build` 语法检查 + 单测；异常立即回滚 |
| 测试 | 用 `tempfile.mkdtemp()` + `DATA_DIR` 隔离，**禁止向生产库或生产群推测试数据** |

### 发布流程（已固化为纪律）

```mermaid
flowchart LR
    B["① 备份<br/>.bak_日期_主题<br/>含 SQLite"] --> M["② 改代码<br/>+ 幂等迁移<br/>mig_* 键控"]
    M --> C["③ 语法检查<br/>py_compile<br/>bun build"]
    C --> T["④ 干跑验证<br/>cron --dry-run<br/>隔离目录测试"]
    T --> R["⑤ 重启<br/>+ 健康探测<br/>+ 日志确认"]
    R -->|失败| K["⑥ 回滚<br/>还原文件与库"]
```

---

## 七、技术栈

| 类别 | 选型 |
| --- | --- |
| 语言 | Python 3.12 |
| Web 框架 | FastAPI + Uvicorn（业务系统）／`http.server.ThreadingHTTPServer`（面板与驾驶舱，零依赖） |
| 数据 | SQLite（WAL 模式）、SQLAlchemy ORM、`run_migrations()` 幂等列迁移 |
| 前端 | 原生 HTML/CSS/JS、PWA + Service Worker、Canvas 手绘图表、ECharts（本地离线） |
| AI | 多模态大模型（识章/识单）、纯文本 LLM 结构化抽取、矢量 PDF 文本规则直提 |
| 文档解析 | `pypdfium2`（需开 form 渲染层）、PDF 文本/表格提取 |
| 地理 | 本地行政区划 GeoJSON + 词典，GPS 落区县 |
| 网关 | Caddy（子路径反代 + TLS） |
| 集成 | 钉钉群机器人 Webhook（加签）、钉钉多维表只读同步、地磅系统对接 |
| 部署 | systemd（用户级 unit）、crontab、PowerShell 一键部署脚本 |
| 工具 | `bun`（仅用于 JS 语法校验，服务器无 Node） |

---

## 八、目录结构

```
manufacturing-ai-ops/
├── README.md                    # 本文件：背景 / 全景 / 技术决策
├── .gitignore
├── docs/
│   ├── 01-architecture.md       # 整体架构、共享数据模型、跨系统约束
│   ├── 02-pickup-system.md      # 客户自提系统设计说明
│   ├── 03-delivery-system.md    # 发货跟踪系统设计说明
│   ├── 04-sales-cockpit.md      # 营销驾驶舱设计说明
│   └── 05-sanitization.md       # 脱敏范围与保留内容逐项对照
└── ops-panel/                   # 运维面板完整源码（唯一含代码的子系统）
    ├── README.md                # 面板使用与部署说明
    ├── server.py                # HTTP 服务 / 路由 / 会话 / 限流 / 审计 / 启停
    ├── collectors.py            # 主机指标 / 进程 / 端口 / 健康探测
    ├── tasks.py                 # cron 解析 / systemd timer / 白名单执行
    ├── bots.py                  # 钉钉多群配置聚合 / 脱敏 / 加签发送
    ├── set_password.py          # PBKDF2 密码与密钥生成
    ├── config.json              # 受管系统清单（脱敏后路径）
    ├── ops-panel.service        # systemd 用户级 unit
    ├── deploy.ps1               # PowerShell 一键部署
    ├── .env.example             # 环境变量模板（无真实值）
    └── static/
        ├── index.html
        ├── app.js
        └── style.css
```

---

## 九、本地试跑运维面板

面板设计为在 Linux 上读取 `/proc`、`ss`、`journalctl`、`crontab`，**在 Windows/macOS 上无法完整运行**。若只想看代码或验证接口，可在 WSL/Linux 上：

```bash
cd ops-panel
cp .env.example .env
python3 set_password.py                 # 生成随机密码，写入 .env（0600）
python3 server.py --host 127.0.0.1 --port 19323
# 浏览器打开 http://127.0.0.1:19323/
```

`config.json` 中的路径均为脱敏后的 `/home/deploy/...`，请按实际部署位置调整；不存在对应文件时，相关卡片会显示「未运行」而不会报错。

---

## 十、脱敏声明

本仓库为**个人技术存档**，非任何企业的官方开源项目。

- 已移除：真实企业名称与域名、内网 IP、主机名、系统用户名、绝对部署路径、本地用户名、账号凭据、密钥、Webhook Token、业务数据与客户信息、真实行政区划示例、主营品类
- 已保留：架构设计、数据模型、算法与状态机、工程约束与踩坑结论、脱敏后的完整可运行代码
- 逐项对照见 [docs/05-sanitization.md](docs/05-sanitization.md)

代码按「参考实现」提供，不含生产环境配置。若需在真实环境使用，请自行完成安全评估、凭据轮换与合规审查。
