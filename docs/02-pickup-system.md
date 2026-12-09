# 02 · 客户自提系统 设计说明

> 系统定位：客户自行到厂提货的履约管理。客户上传提货函 → AI 识别 → 销售审核 → 物流开单/装车/过磅离厂 → 客户凭免登链接查进度。

---

## 1. 运行形态

| 项 | 内容 |
| --- | --- |
| 部署目录 | `/home/deploy/pickup-system` |
| 技术栈 | FastAPI + SQLAlchemy + SQLite（WAL） |
| 启动 | `.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 19320 --workers 1` |
| 前端 | 原生 HTML/CSS/JS 单页，无打包步骤，由后端静态挂载 `/assets/` |
| 网关 | Caddy 将 `/pickup/*` 反代到 `127.0.0.1:19320` |
| 进程托管 | `start.sh`（`.start.lock` 互斥 + 端口/pid 优雅停止）+ `watchdog.sh`（crontab 每 2 分钟探活） |

### 定时任务

| 脚本 | 频率 | 职责 |
| --- | --- | --- |
| `scripts/cron_jobs.py` | 每分钟 | 汇总待审批/无章提醒、临期预警、超期作废并释放合同预占 |
| `scripts/backup.py` | 每日 02:30 | 加密备份 SQLite 到 `data/backups/` |
| `scripts/purge_recycle.py` | 每日 02:45 | 清理回收站过期数据 |

`cron_jobs.py` 支持 `--dry-run`：只检测、不写库、不发消息，用于变更后的安全验证。

### 数据路径

```
data/pickup.db            主库（含 -wal / -shm）
data/uploads/             上传附件
data/uploads/.preview_cache/   PDF 预览图缓存
.env                      密钥与 Webhook（0600，严禁外泄）
server.log / cron_jobs.log / backup.log / purge.log
```

---

## 2. 代码结构

### 核心 (`backend/app/`)

| 模块 | 职责 |
| --- | --- |
| `main.py` | 应用初始化、静态挂载、`run_migrations()` 幂等列迁移与一次性数据迁移 |
| `models.py` | `User` / `Customer` / `Contract` / `PickupOrder` / `LetterUpload` / `SystemSetting` / `AuditLog` / `LoginDevice` / `WeighbridgeRecord` / `CancelRequest` / `CancelRequestItem` |
| `security.py` | 可信代理与真实 IP、内网准入、限流、脱敏、**钉钉多群 Webhook 路由引擎** |
| `recognizer.py` | 矢量 PDF 文本提取 + 多模态大模型提货函识别（含公章检出、车牌/牌号解析） |
| `utils.py` | 牌号归一字典、区域推断、车牌清洗、有效期计算、文件签名、`SystemSetting` 读写 |
| `permissions.py` / `auth.py` / `audit.py` | JWT 鉴权、四级角色 + `perm_mask`、`log_audit()` |

### 路由 (`backend/app/routers/`)

| 路由 | 前缀 | 职责 |
| --- | --- | --- |
| `customer_router.py` | `/c/<token>` | 客户免登：识单、提报、撤回、**补传盖章件**、取消申请 |
| `sales_router.py` | `/api/*` | 销售审核、整批审批/驳回、消无章、合同与客户管理、取消管理、导出 |
| `logistics_router.py` | `/api/*` | 物流开单 `ticket` → 装车 `start-loading` → 过磅离厂 `complete`、补传磅单 |
| `settings_router.py` | `/api/settings*` | AI 与风控配置、角色权限矩阵、钉钉 Webhook 与发送规则 |
| `auth_router.py` | `/api/auth/*` | 登录、改密、内部账号 CRUD |
| `files_router.py` | `/api/files/*` | 签名附件下载、PDF 分页渲染预览（带缓存） |
| `weighbridge_router.py` / `recycle_router.py` / `audit_router.py` | — | 地磅对接、回收站、审计查询 |

---

## 3. 核心业务设计

### 3.1 提货函识别与识章

```mermaid
flowchart LR
    A["客户上传<br/>PDF / 照片"] --> B{"矢量 PDF?"}
    B -- 是 --> C["文本直提<br/>车牌 · 牌号 · 吨位 · 有效期"]
    B -- 否 --> D["多模态识别<br/>字段 + 公章"]
    C --> E["字段校验<br/>车牌多重集比对"]
    D --> E
    E --> F{"检出公章?"}
    F -- 是 --> G["进入销售审核"]
    F -- 否 --> H["标记 unsealed_pending<br/>进入待补章队列"]
```

**PDF 电子签章的坑（重要）**

电子签章属于 PDF 的表单/签章注释层（Form / Signature Widget），`pypdfium2` 默认渲染**不会绘制该层**，结果是 AI 永远识别不到公章、预览图里也没有章。凡是渲染 PDF 必须：

```python
doc.init_forms()                      # 可加 try/except 兜底
page.render(..., may_draw_forms=True) # 关键参数
```

改过渲染逻辑后必须清理 `data/uploads/.preview_cache/*.jpg`，否则会命中旧缓存继续看到无章的图。

### 3.2 无章提货函的补传闭环

相关字段：`ai_has_stamp`（AI 原始识章结果）、`unsealed_pending`（是否待补章）、`resealed_letter_file`（补传件路径）、`unsealed_cleared_by`（人工消标人）。

- 客户链接 `/c/<token>` 顶部常驻「未检公章」横幅（超 3 批折叠）
- 补传接口 `POST /api/customer/{token}/orders/reseal` **严格校验补传函件的车牌多重集与原批次一致**，防止拿别的函件蒙混
- AI 检出公章则自动消标；未检出则留档，由销售人工核验（`clear-unsealed`）
- **一致性要求**：任何新增订单创建路径或状态流转，都不能遗漏维护 `unsealed_pending`

### 3.3 物流三段式流转

| 阶段 | 动作 | 校验 |
| --- | --- | --- |
| 开单 | `ticket` 生成装车单 | 提货单已审批、合同预占可用 |
| 装车 | `start-loading` | 车牌与提货函一致 |
| 离厂 | `complete` 过磅 | 地磅读数回填，实发吨位冲正合同累计 |

### 3.4 客户免登链接

`/c/<token>`，token 为不可枚举随机串，按客户维度签发。设计取舍：**不做尾号验证**（自提侧），换取客户零操作成本；代价是链接泄露风险，因此链接仅在启用状态下返回完整值，列表默认掩码。

---

## 4. 维护红线

1. **改前必备份**：新建 `.bak_YYYYMMDD_<主题>` 目录，`cp -p` 数据库与所有待改文件
2. **表结构变更**：`models.py` 加字段的同时必须在 `run_migrations()` 的迁移元组里加 `("table", ("col", "SQL_TYPE"))`
3. **数据清洗**：用 `system_settings` 的 `mig_*` 键做幂等控制，确保重复重启不重复执行
4. **重启前必做**：`py_compile` 全量待改文件 + `bun build frontend/app.js` 语法检查
5. **重启后必做**：`/api/health` 探活 + `ss -ltnp` 确认端口 + `tail server.log` 看有无 traceback
6. **测试隔离**：用 `tempfile.mkdtemp()` + `DATA_DIR=<tmp>` 跑 `TestClient`，**禁止向生产库或生产钉钉群写入测试数据**
7. **禁止回显密钥**：不得读取、打印、提交 `.env` 与备份密码文件
8. **循环导入**：`security.py` 内的 `SessionLocal` / `SystemSetting` / `User` 必须函数内延迟导入

---

## 5. 回滚

从 `.bak_YYYYMMDD_<主题>` 还原对应文件（涉及结构变更时同步还原 `pickup.db`），再执行 `start.sh`。
