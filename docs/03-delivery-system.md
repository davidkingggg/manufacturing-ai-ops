# 03 · 发货跟踪系统 设计说明

> 系统定位：司机到厂装货后，发货进度对客户可见。司机扫码建单 → 运单流转 → 客户凭链接看逐车进度。
>
> 与自提系统共用 `pickup.db`，通过 `fulfillment_mode="delivery"` 做业务隔离（见 [01-architecture.md](01-architecture.md#3-共享数据模型)）。

---

## 1. 运行形态

| 项 | 内容 |
| --- | --- |
| 部署目录 | `/home/deploy/delivery-system` |
| 技术栈 | FastAPI + SQLAlchemy + SQLite + 原生 JS / PWA |
| 启动 | `./start.sh` → uvicorn 单进程 `127.0.0.1:19321`，`watchdog.sh` 保活 |
| 健康检查 | `GET /api/health` → `{"status":"ok"}` |
| 特殊启动开销 | `delivery_geo.warmup()` 加载约 4.6MB 行政区划边界，耗时 4~5 秒——**重启后需等数秒再探活**，否则会误判为失败 |

### 入口划分

| 路径 | 面向 | 说明 |
| --- | --- | --- |
| `/d/scan` | 司机 | 扫码建单页 |
| `/d/s/<token>` | 司机 | 运单详情、拍照、送达打卡 |
| `/d/c/<token>` | 客户 | 自助查询进度 |
| `/d/` | 跟单员 | 跟单工作台 |

---

## 2. 合同台账：极简归属主档

这是本系统最重要的设计决定。

**传统做法**：合同上填产品、规格、总量、供应商、地址、收货人，下单时校验余量。结果是——司机到厂扫码时合同还没建档，直接卡死；跟单员要一边接电话一边补录十几个字段。

**现在的做法**：发货合同退化为「归属主档」，只保留两个必填字段：

| 字段 | 说明 |
| --- | --- |
| `contract_no` | 合同号，**唯一键** |
| `customer_id` | 客户 |

其余信息一律以**发货单（运单）**为准。固定 `grade=""`、`fulfillment_mode="delivery"`，实现 **1 个合同号 = 1 条发货合同**。

Excel 批量导入模板因此精简为 2 列：`["合同号", "客户名称"]`。

### 吨位核算：只累计，不拦截

取消了发货侧的余量拦截守卫（`reserve_contract_tonnage` 对 `delivery` 模式直接原子累加）。系统只做在途/已发累计：

| 事件 | 动作 |
| --- | --- |
| 建单预占 | `reserved_tonnage += plan_tonnage` |
| 司机送达暂结 | `reserved -= plan`，`actual += plan` |
| 跟单复核称重 | `adjust_on_verify` 按实发差额冲正 `actual` |
| 跟单作废 | `release_on_void` 释放 `reserved` |

**权衡**：放弃事前拦截，换取流程不阻塞。风险是超发，用「复核称重冲正 + 作废释放」事后收敛，并把超发作为跟单看板的告警项而非硬错误。

### 待核对合同与一键确认

司机扫到的合同号在后台没建档时，不拒绝建单：

1. 自动创建合同，`remark` 前缀 `[待核对] 司机扫码自动创建`，API 返回 `pending_review: true`
2. 待核对合同**即使已有在途运单**，仍允许跟单修改 `contract_no` / `customer_id`（并同步关联的 `DlShipment`）
3. 保存即清除 `[待核对]` 标记；也可调 `POST /api/dl/clerk/contracts/{id}/confirm` 一键确认

---

## 3. 发货单 OCR 与地址解析

### 3.1 OCR 三级降级

| 优先级 | 引擎 | 触发条件 | 标记 |
| --- | --- | --- | --- |
| ① | 矢量 PDF 规则直提 | 提取文本命中 `shipment_no`、`contract_no`、`plan_tonnage > 0` | `engine="vector_pdf_rules"` |
| ② | 纯文本 LLM 兜底 | 矢量 PDF 但规则未命中 | 只发提取文本，不渲染图片 |
| ③ | 视觉 LLM | 图片或扫描件 PDF | 多模态 |

**踩坑**：解析明细表时优先取**单个 `|` 分隔表块**。同时读取 `extract_text()` 和 `extract_tables()` 会把同一张表算两遍，导致**吨位翻倍**。

**红线**：OCR 绝不猜测或输出司机本人姓名与手机号——这两项必须司机手填。

### 3.2 地址 → 行政区划

依赖 `backend/data/china_districts.geojson.gz` + `divisions.json`（缺失时用 `scripts/build_geo_data.py` 从公开数据源构建）。

`parse_address_division(address)` 同时兼容：

- 连字符结构化地址：`中国-华东-XX市-XX区-XX镇-XX路`
- 常规自由文本中文地址

输出 `province` / `city` / `district` / `adcode`。

---

## 4. 司机端交互设计

### 扫码页 `/d/scan`

刻意做**减法**。表单只保留核心核对项：

- 发货单号、销售合同号、规格/牌号、计划吨位、车牌号、送货地址（含自动解析的区县提示）
- 司机手填：姓名、11 位手机号

其余（购货单位、产品名称、开票日期、发货单位、件数、收货联系人/电话、物流公司/单号）折叠进 `<details>`。**司机在车上单手操作，字段越少完成率越高**。

建单逻辑：

1. 按 `contract_no` 匹配启用中的发货合同
2. 未找到则按 `buyer_name` 找 `Customer`，仍无则自动新建（**注意补齐非空唯一字段** `access_token=generate_token("c")`）
3. 创建 `[待核对]` 合同并放行建单
4. 购货单位与既有合同客户不一致时**不拦截**，仅在 `DlEvent.note` 记录

### 运单页 `/d/s/<token>`

- 签收码输入默认隐藏，仅当系统配置 `dl_sign_code_required="true"` 时强制
- `DriverDeliverReq` 的 `lat` / `lng` 可选；前端尝试取定位，**失败或区县不一致都不硬拦截**，只写 `DlEvent.note`
- 异常上报折叠为次级入口

> 设计原则：线下环境的定位漂移、信号盲区、老旧机型太常见，任何「硬拦截」最终都会变成打给跟单员的电话。

---

## 5. 客户自助查询

- `GET /api/dl/clerk/customers` 对 `delivery_enabled=True` 的客户返回完整 `delivery_token`（同时保留 `delivery_token_masked`）
- 客户列表操作栏直接给「复制链接」主按钮，复制 `/d/c/{token}`，并在顶部展开可手动复制的链接条（兼容非 HTTPS 环境无法自动写剪贴板的情况）
- 合同卡片只展示「在途(吨) / 已发(吨) / 累计车次」，**不再展示总量/余量/单规格**——客户不关心，展示反而引发追问
- 合同详情接口额外返回按车次拆分的 `shipments`（发货单号、产品、规格、吨位、车牌、状态、位置文字、签名送达照片链接）

---

## 6. 前端缓存与版本控制

这是改前端最容易翻车的地方。

`main.py` 在返回 `/d/*` HTML 时，会把 `/d/assets/app.js` 自动替换为 `/d/assets/app.js?v={ASSET_VER_D}`（内容哈希）。

- **切勿**在 `index.html` 里手动拼 `?v=...`，否则出现双重 `?v=` 参数
- 每次修改 `frontend-delivery/assets/app.js` 后，必须递增 `sw.js` 里的 `DL_SW_VERSION`，否则 PWA 客户端长期吃旧缓存

---

## 7. 维护红线

1. 不得破坏自提业务表结构与接口（共用 `customers` / `contracts`）
2. 重启后必须等 4~5 秒（geo warmup）再探活
3. 联调产生的临时记录（`dl_shipments` / `contracts` / `customers` / `audit_logs`）与上传文件（`data/uploads/`）必须清理干净
4. 语法检查：`.venv/bin/python -m py_compile <files>`；JS 用 `~/.bun/bin/bun build frontend-delivery/assets/app.js --outfile=/tmp/app_check.js`
5. 独立脚本连库必须加载 `.env` 并设置 `DATA_DIR="$PWD/data" PYTHONPATH=backend`

---

## 8. 关键文件索引

| 模块 | 路径（相对部署根） | 职责 |
| --- | --- | --- |
| 领域核算 | `backend/app/delivery_service.py` | 吨位预占、暂结、复核冲正、解锁回滚、作废释放 |
| 区划地理 | `backend/app/delivery_geo.py` | GPS 落区县、地址解析 |
| 发货单 OCR | `backend/app/delivery_ocr.py` | 矢量规则直提、LLM 兜底、规格与地址解析 |
| 合同 CRUD | `backend/app/routers/delivery_clerk_contract_router.py` | 2 字段合同、确认、2 列 Excel 导入 |
| 跟单基础 | `backend/app/routers/delivery_clerk_router.py` | 客户开关/链接、合同列表、工作台看板 |
| 跟单运单 | `backend/app/routers/delivery_clerk_shipment_router.py` | 运单列表/详情、手工建单、复核/解锁/作废/异常 |
| 司机扫码 | `backend/app/routers/delivery_scan_router.py` | OCR、扫码幂等建单、全厂固定二维码 SVG |
| 司机端 | `backend/app/routers/delivery_driver_router.py` | 运单首屏、拍照上传、打卡、免拦截送达、异常上报 |
| 客户查询 | `backend/app/routers/delivery_customer_router.py` | 尾号验证会话、进度卡片、逐车明细与时间线 |
| 前端 SPA | `frontend-delivery/assets/app.js` | 跟单台 / 扫码页 / 司机页 / 客户页 |
| PWA 壳 | `frontend-delivery/index.html`、`sw.js` | 入口与 Service Worker 缓存控制 |
| 入口与模型 | `backend/app/main.py`、`models.py` | 静态注入、资源哈希、数据模型 |
