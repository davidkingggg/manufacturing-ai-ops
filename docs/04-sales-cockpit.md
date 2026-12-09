# 04 · 营销驾驶舱 设计说明

> 系统定位：销售团队的日常作业台与数据驾驶舱。把「日报、报价、预测、应收」从聊天记录搬进结构化系统，并自动回写钉钉、自动督办。

---

## 1. 运行形态

| 项 | 内容 |
| --- | --- |
| 部署目录 | `/home/deploy/apps/sales-cockpit` |
| 运行栈 | Ubuntu 24.04 / Python 3.12 / **仅标准库**（无 `requirements.txt`、无 `.venv`）/ SQLite / 原生 HTML + ES5 JS |
| 服务托管 | 用户级 systemd `sales-cockpit.service` |
| 监听 | `https://0.0.0.0:9321/`（TLS 1.2+，证书由运维统一签发） |

> 纯标准库是刻意选择：服务器无外网出站，装不了包；且这套系统要长期无人维护，依赖越少活得越久。代价是手写了 HTTPS 服务、静态白名单、SQLite 事务封装、规则引擎。

### 目录结构

```text
apps/sales-cockpit/
├── app/
│   ├── main.py          # HTTPS 服务入口、STATIC_WHITELIST（daily-app.js 走 NO_STORE）
│   ├── daily.py         # 销售日报、报价 CRUD、未确认跟进与合并查询、计划顺延
│   ├── writeback.py     # 报价/日报异步与 23:59 钉钉写回、历史报价导入
│   ├── repository.py    # SQLite 查询与权限范围（Scope）封装
│   ├── db.py            # 表结构初始化与事务（write_tx）
│   ├── api/             # auth.py / cockpit.py / settings.py
│   ├── sync/            # 钉钉多维表只读同步：openapi / engine / normalize / derive
│   ├── rules/           # 规则提醒引擎（含 daily_quote_unconfirmed 督办）
│   └── alerts/          # 提醒确认与处置（ack.py）
├── static/              # dashboard.html / daily.html / daily-app.js / echarts.min.js
├── config/              # mapping.json / rules.json / routes.json / catalog.json / users.json
├── data/                # cockpit.db 与历史备份
├── deploy_backup/       # 改动前备份归档（*.tgz）
├── tests/               # unittest
└── CONTRACTS.md         # 系统契约文档（改动前必读）
```

---

## 2. 数据链路

```mermaid
flowchart LR
    subgraph Src["数据来源"]
        S1["钉钉多维表<br/>（只读同步）"]
        S2["业务员填报<br/>日报 / 报价"]
    end

    subgraph Core["驾驶舱"]
        N["normalize<br/>字段归一"]
        DV["derive<br/>派生指标"]
        DB[("cockpit.db")]
        R["规则引擎<br/>rules/engine.py"]
    end

    subgraph Out["输出"]
        O1["驾驶舱页面<br/>5 大板块"]
        O2["钉钉群提醒<br/>rules.json 路由"]
        O3["钉钉写回<br/>23:59 定时"]
    end

    S1 --> N --> DV --> DB
    S2 --> DB
    DB --> O1
    DB --> R --> O2
    DB --> O3
```

关键设计：**同步只读、写回单向**。驾驶舱不反向写钉钉多维表（避免双向同步冲突），只在固定时点把日报/报价结果推送回群。

---

## 3. 日报页面的 5 大板块

| # | 板块 | 说明 |
| --- | --- | --- |
| ① | 当日客户跟进（报价记录） | 核心板块，见下文合并口径 |
| ② | 重点市场情况 | 由报价行的市场反馈汇总，但**必须跳过历史挂起记录** |
| ③ | 工作计划 | 结构化条目 + 工作日自动顺延 |
| ④ | 周 / 月 / 年销售预测完成情况 | 主业品类：工业原材料 |
| ⑤ | 名下应收款情况 | 仅展示逾期明细 |

> 迭代过程中「未确认客户结案汇总」与「待跟进未确认客户」两个独立板块被取消，合并进 ①，减少页面跳转。

### ① 的合并口径（最复杂，迭代勿破坏）

包含三类记录（`_quotes_for_date`）：

| 类型 | 条件 |
| --- | --- |
| 当日新增报价 | `quote_date = target_date`（含是/否/未确认） |
| 历史挂起未确认 | `quote_date < target_date AND deal_status = '未确认'`（除非结案，否则一直挂出） |
| 历史今日结案 | `quote_date < target_date AND deal_status IN ('是','否') AND substr(closed_at,1,10) = target_date` |

**排序**：当日新增 → 历史今日结案 → 历史挂起未确认（其中超 7 天的排在 7 天内之前，按 `days_pending` 降序）。

**视觉与角标**：

- 顶部合并统计：`共 X 条 · 已成交 Y 单（Z 吨）· 未确认 W`；有超 7 天未闭环时追加红色角标 `超7天未闭环 M`
- 历史挂起行在状态下方标 `MM-DD · 滞留N天`（橙）/ `MM-DD · 超期N天`（红，整行 `.overdue-row`）
- 历史今日结案行标 `MM-DD报价 · 今日结案`（蓝）

**操作按钮**：

| 行类型 | 按钮 |
| --- | --- |
| 历史挂起未确认 | 「跟进 / 结案」（弹跟进窗） |
| 当日新增 | 「编辑」「删」 |
| 历史今日结案 | 「编辑」「删」 |

不提供「撤回重开」——误结案直接点「编辑」把状态改回「未确认」，保留原 `quote_date` 并清空 `closed_at`。

**市场反馈隔离**：领导全员汇总的 `quote_market_notes` 需跳过 `is_carryover` 记录，否则老报价的 `market_info` 会每天重复灌进当日「重点市场情况」。

---

## 4. 规则提醒引擎

`config/rules.json` 定义规则，`app/rules/engine.py` 按时间槽执行，命中即通过 `routes.json` 路由到对应钉钉群。

典型规则：

| 规则 | 触发 | 处置 |
| --- | --- | --- |
| `daily_quote_unconfirmed` | 报价超 N 天未确认 | 督办提醒 → 业务员跟进 → `ack.py` 记录处置 |
| 预测缺口 | 周/月预测完成度低于阈值 | 提醒负责人 |
| 应收逾期 | 逾期天数分档 | 分档提醒 |

规则执行产生 `rule_run`（run_id / slot / 时间 / collected / dispatched / failed / status）与 `dispatch_log`（dedup_key / alert_no / slot / result），运维面板的「机器人」页就是读这两张表展示最近推送。

**去重**：`dedup_key` 保证同一告警同一时间槽只发一次，避免定时任务重跑导致刷屏。

---

## 5. 安全红线

1. **禁止泄露或覆盖敏感文件**
   - `.env` 与 `config/users.json` 为 `600`，严禁在日志、终端输出、提交物中打印内容
   - 严禁直接覆盖或删改生产库 `data/cockpit.db`
2. **改前必备份**
   - 改 `app/` `static/` `config/` 前，先在 `deploy_backup/` 打带时间戳的 `tar.gz`
   - 涉及库结构或数据修补，先在 `data/` 拷贝带时间戳的 `.bak`
3. **保持向后兼容**
   - 即使前端已合并板块，`daily.py` 的 `get_daily_page()` 返回体仍须保留 `closed_pool`、`unconfirmed_pool` 字段，以及 `/api/daily/quote/followup`、`/api/daily/quote/reopen` 接口——现有测试、`writeback.py`（钉钉写回）、`rules/engine.py`（`daily_quote_unconfirmed` 规则源）都依赖它们
   - 保留 `main.py` 的 `STATIC_WHITELIST` 与 `daily-app.js` 的 `NO_STORE` 缓存头，确保前端热更即时生效
4. **权限隔离**
   - 日报/报价写接口必须沿用 `_require_sales_actor` + 本人归属校验，禁止破坏业务员行级隔离与只读角色限制

---

## 6. 发布流程

```bash
# ① 备份
cd ~/apps/sales-cockpit && ts=$(date +%Y%m%d%H%M%S) \
  && tar -czf deploy_backup/pre-update-${ts}.tgz app/ static/ tests/

# ② 语法检查
python3 -m py_compile app/daily.py app/main.py
~/.bun/bin/bun build static/daily-app.js --outfile=/dev/null

# ③ 单测（重点三件套）
python3 -m unittest tests/test_daily_and_settings.py tests/test_api.py tests/test_sync.py -v

# ④ 重启与验证
systemctl --user restart sales-cockpit.service
systemctl --user status sales-cockpit.service --no-pager
journalctl --user -u sales-cockpit.service -n 50 --no-pager
```

发布成功判据：状态 `active (running)`，日志出现启动行且无 traceback。

> `tests/test_rules.py` 含日期敏感的测试夹具，非夹具日期可能失败；改 `app/rules/` 时需结合时间 mock 单独排查。

---

## 7. 跨平台运维踩坑

在 Windows PowerShell 5.1 上通过 SSH 维护 Linux 服务，有三个必踩的坑：

| 坑 | 现象 | 解法 |
| --- | --- | --- |
| **编码** | `Get-Content` 默认按 ANSI/GBK 读取无 BOM 文件，管道传给远端后中文（`未确认`/`是`/`否`）乱码、断言失败 | 脚本存为 UTF-8 后转 Base64 传输：`[Convert]::ToBase64String([IO.File]::ReadAllBytes($p)) \| ssh host 'base64 -d \| python3 -'` |
| **预解析** | `ssh host "..."` 里的 `<`、`>`、`$()`、`$var` 被本地 PowerShell 提前展开 | 用单引号包裹远端命令，或走 Base64 管道 |
| **换行** | 多行脚本经管道进入远端 `bash` 时报语法错 | `ssh host "tr -d '\r' \| bash -s"`，或先 `scp` 再远端执行 |

这套约定后来被沉淀进每个系统的维护文档，成为固定的操作范式。
