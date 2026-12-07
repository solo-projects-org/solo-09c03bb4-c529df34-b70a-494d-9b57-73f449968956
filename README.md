# 墒情站换探头后 moisture 语义变更 · 复测单服务

FastAPI + SQLite 实现的墒情复测单后端。背景：墒情站更换探头后，报文里的
`moisture` 字段由**表层含水率**改指**根层含水率**。历史报文按导入批次保存
**版号、地块、采样分钟、含水率闭区间**；复测单按“地块 + 起止分钟（均计入）
+ 百分点阈值”核验两层报数；更正批次版号会在同一事务内重核受影响复测单，
把不再满足条件的已下发单标记为**须撤回**，且该标记具有粘性。

- 交互式 API 文档：服务启动后打开 <http://localhost:8000/docs>
- 可试跑请求集合：[`examples/api_requests.http`](examples/api_requests.http)（REST Client / JetBrains HTTP Client）
- 一键 curl 端到端脚本：[`examples/try_api.sh`](examples/try_api.sh)
- 交付核对与实测记录：[`DELIVERY.md`](DELIVERY.md)

---

## 1. 业务规则（与需求逐条对应）

1. **版号决定土层指称**。版号字典 `version_catalog` 把每个版号映射到
   `surface`（表层）或 `root`（根层）。内置两个种子版号（启动幂等写入）：
   - `MSG-V1` → `surface`：换探头前旧报文，`moisture` 指表层含水率；
   - `MSG-V2` → `root`：换探头后新报文，`moisture` 改指根层含水率。
   可通过 `POST /api/versions` 扩展任意版号（`layer` 接受 `surface/表层`、
   `root/根层` 等别名）。
2. **按批存储**。`POST /api/batches` 一次导入一个批次：批次级保存
   `batch_id`、`version`（版号）、`plot`（地块）；每条报数保存
   `minute`（采样分钟，整数坐标）与含水率**闭区间** `[low, high]`
   （单位：百分点，`low <= high`，限定 0–100）。导入整批在一个事务内完成。
3. **同分钟同层多份报数取交集**。对同一 `(plot, minute, layer)` 的全部
   报数区间求交集 `[max(low), min(high)]`；交集为空即报数**不相容**，
   该分钟该层视为没有有效依据。
4. **复测单登记条件**（`POST /api/recheck-orders`）：
   - 字段：`plot`、`minute_start`、`minute_end`、`threshold_pp`；
     **起止分钟都计入**（闭区间 `range(start, end+1)`）；
   - 单内**每一分钟**表层、根层都必须有报数且交集非空；
   - 每分钟“表层减根层”的最小可能差值取保守下界
     `surface.intersection.low - root.intersection.high`；
     跨分钟取最小值 `min_m(...)`，且必须**严格大于**阈值
     （等于阈值不算“超过”）。
   - 全部满足 → 登记为 `issued`（已下发）；否则落为 `registered`
     （已登记未下发），响应与 `evaluation` 中给出逐分钟明细和结构化原因。
5. **只更正批次版号**（`PATCH /api/batches/{batch_id}/version`）：
   - 仅更新该批 `version`，读数/地块等不动；目标版号必须已登记土层语义；
   - 在**一个 SQLite 事务**内：更新版号 → 找出所有“同地块且分钟区间与
     该批任一读数相交”的复测单 → 用更正后的映射逐单重核 →
     原状态为 `issued` 且新结果不满足的，置为 `withdraw_required`
     （须撤回）→ 写入更正事件与逐单影响清单 → 提交。
   - 响应直接列出：受影响单号、每张单的新状态/动作、是否仍满足、
     **`lost_basis_minutes`（失去依据的分钟）**、原因与逐分钟核算；
     审计可经 `GET /api/corrections/{id}` 复查。
6. **原子性与可查性**：更正与撤回标记同事务提交；任何写入异常都
   `ROLLBACK`，批次版号、单子状态、更正事件全部保持原状。数据库启用
   WAL + `busy_timeout`，更正事务未提交期间，其他连接仍可查到上一个
   已提交版本的单子（实测 42 个并发 GET 全部 200）。
7. **须撤回的粘性**：单子一旦为 `withdraw_required`，后续读数/版号恢复
   都**不会自动**回到 `issued`；`POST .../evaluate` 只刷新事实与核算，
   状态不变（响应 `sticky_withdraw=true`）；`POST .../issue` 返回
   `409 withdraw_required_sticky`。人工 `POST .../withdraw` 后进入
   终态 `withdrawn`。需要恢复下发应新开复测单（或按现场流程处理）。

### 核算口径示例（自测与试跑脚本使用的数据）

| 分钟 | 表层交集 S | 根层交集 R | S.lo − R.hi（该分钟最小差值） |
|---|---|---|---|
| 0 | [22,24]（两份报数 [20,24]∩[22,25]） | [14,16] | 22−16 = **6** |
| 1 | [21,23] | [15,17] | 21−17 = **4** ← 跨分钟最小 |
| 2 | [20,22] | [13,15] | 20−15 = 5 |
| 3 | [23,25] | [16,18] | 23−18 = 5 |
| 4 | [21,23] | [14,16] | 21−16 = 5 |
| 5 | [20,22] | [13,15] | 20−15 = 5 |

因此 `[0,5]`、阈值 `3` 的单子最小差值 4 > 3 → **已下发**；阈值 `4`
时最小差值恰为 4，不满足严格超过 → **未下发**。把表层批 `MSG-V1`
更正为 `MSG-V2` 后，0–5 分钟全部失去表层依据 → 主单转**须撤回**，
`lost_basis_minutes = [0,1,2,3,4,5]`。

---

## 2. 快速开始（Docker Compose，推荐）

```bash
# 在 /workspace（本目录）下
docker compose up --build -d

# 等待健康检查
curl -fsS http://127.0.0.1:8000/api/health

# 方式 A：运行附带的可试跑请求脚本（唯一 ID，可重复执行）
bash examples/try_api.sh

# 方式 B：打开 Swagger UI 手工点选
#   http://127.0.0.1:8000/docs
# 或用 IDE 打开 examples/api_requests.http 逐条发送
```

- 数据保存在 Compose 命名卷 `soil-recheck-data`（容器内 `/app/data/soil.db`），
  重启容器数据不丢。
- 想重置演示数据：`docker compose down -v` 后重新 `docker compose up --build -d`。
- 服务端口固定映射到宿主 `8000`；如端口被占，改 `docker-compose.yml` 的
  `"8000:8000"` 左侧即可。

`try_api.sh` 只依赖 `curl` 与 `python3` 标准库；它会自动等待服务就绪，
跑完 18 项关键断言并打印 `TRY_API_OK`。

---

## 3. 本地直接运行（不用 Docker）

需要 Python 3.11+ 与依赖（`requirements.txt`）：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 启动（数据库默认 ./data/soil.db，可用 SOIL_DB_PATH 覆盖）
SOIL_DB_PATH=./data/soil.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> 某些精简系统的 `python3-venv` 不带 ensurepip；可改用
> `python3 -m pip install -r requirements.txt`（必要时加 `--user`），
> 或先安装 `python3-venv`。Docker 路径不受影响。

---

## 4. API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 重定向到 `/docs` |
| GET | `/api/health` | 健康检查与规则摘要 |
| GET | `/api/versions` | 版号字典（版号 → 土层语义） |
| POST | `/api/versions` | 登记/更新版号语义 `{version, layer, label?, note?}` |
| POST | `/api/batches` | 按批导入历史报文（201） |
| GET | `/api/batches?plot=&version=` | 批次列表（含读数数、分钟范围、推导层） |
| GET | `/api/batches/{batch_id}` | 批次详情与全部报数 |
| PATCH | `/api/batches/{batch_id}/version` | **只更正版号**，原子重核 + 撤回标记 + 影响清单 |
| POST | `/api/recheck-orders` | 登记复测单；条件满足直接 `issued`，否则 `registered` |
| GET | `/api/recheck-orders?plot=&status=` | 复测单列表 |
| GET | `/api/recheck-orders/{order_no}` | 单子详情 + 最新核算 |
| POST | `/api/recheck-orders/{order_no}/evaluate` | 按当前读数重新核算（不改状态，粘性保留） |
| POST | `/api/recheck-orders/{order_no}/issue` | 核验并登记下发；不满足返回 409 + 明细 |
| POST | `/api/recheck-orders/{order_no}/withdraw` | 人工撤回 `{reason?}` → `withdrawn` |
| GET | `/api/corrections` | 版号更正事件列表 |
| GET | `/api/corrections/{id}` | 某次更正的逐单影响（单号/失据分钟/核算） |

状态机：

```
POST /api/recheck-orders
        │ 条件满足                │ 条件不满足
        ▼                         ▼
     issued ──版号更正后不满足──▶ withdraw_required ──人工 withdraw──▶ withdrawn
        ▲                              │
        │ （仅 registered 可经 /issue 进入）
   registered ──数据补齐 + /issue 通过──┘
withdraw_required 的粘性：/evaluate、读数恢复、版号改回都不会自动回到 issued；
/issue 对该状态返回 409。
```

### 导入报文的区间写法（任取一种）

```json
{ "minute": 1, "moisture": 20.5 }
{ "minute": 1, "moisture_low": 18, "moisture_high": 22 }
{ "minute": 1, "low": 18, "high": 22 }
{ "minute": 1, "moisture_range": [18, 22] }
{ "minute": 1, "interval": { "low": 18, "high": 22 } }
```

### 更正响应关键字段（节选）

```json
{
  "correction_id": 1,
  "batch_id": "B-DEMO-SURFACE",
  "old_version": "MSG-V1",
  "new_version": "MSG-V2",
  "changed": true,
  "committed": true,
  "withdraw_required_orders": ["RC-DEMO-MAIN"],
  "unsatisfied_orders": [ { "order_no": "...", "lost_basis_minutes": [0,1,2,3,4,5], ... } ],
  "orders": [
    {
      "order_no": "RC-DEMO-MAIN",
      "previous_status": "issued",
      "new_status": "withdraw_required",
      "action": "mark_withdraw_required",
      "still_satisfies": false,
      "lost_basis_minutes": [0,1,2,3,4,5],
      "reasons": [ { "code": "missing_layer", "minute": 0, "layer": "surface", ... } ],
      "evaluation": { "passes": false, "minutes": [ ... ] }
    }
  ]
}
```

错误响应统一为 `{"error": "<code>", "detail": "..."}`，常见码：
`unknown_version`(400)、`batch_exists`/`order_exists`(409)、
`batch_not_found`/`order_not_found`/`correction_not_found`(404)、
`not_issuable`(409)、`withdraw_required_sticky`(409)、
`order_withdrawn`/`already_withdrawn`/`invalid_transition`(409)、
参数校验失败 422、未预期异常 500（事务已回滚）。

---

## 5. 自测

```bash
# 进程内端到端自测：临时 SQLite + FastAPI TestClient，71 项断言
# （含交集、严格阈值、闭端点、登记下发、改版号、失据分钟、粘性、回滚、并发读）
python scripts/selftest.py

# 对已启动的服务跑同一套主流程（60 项断言）
python scripts/selftest.py --base-url http://127.0.0.1:8000

# 纯逻辑/入参单元测试（12 项）
python -m unittest discover -s tests -v
```

> 自测脚本与 `/tmp` 下的并发/回滚核验脚本使用了两个**仅自测生效**的环境钩子
> （生产默认关闭）：`SOIL_CORRECT_HOLD_MS` 在更正事务提交前持锁指定毫秒；
> `SOIL_CORRECT_FAIL_AFTER_UPDATE=1` 在版本更新后主动抛错以验证回滚。

---

## 6. 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `SOIL_DB_PATH` | `./data/soil.db`（容器内 `/app/data/soil.db`） | SQLite 文件路径 |
| `SOIL_HOST` | `0.0.0.0` | 仅供本地脚本参考；容器 CMD 固定绑定 `0.0.0.0` |
| `SOIL_PORT` | `8000` | 仅供本地脚本参考；容器端口由 Compose 映射 |

## 7. 目录结构

```
workspace/
├── app/
│   ├── main.py            # FastAPI 入口、异常处理、启动建表
│   ├── config.py          # 环境配置与常量
│   ├── db.py              # SQLite 连接/WAL/建表/种子版号
│   ├── schemas.py         # Pydantic 模型与闭区间入参归一化
│   ├── intervals.py       # 闭区间交集与差值数学（纯函数）
│   ├── evaluation.py      # 复测单核算引擎
│   ├── services.py        # 版号/批次/复测单服务
│   ├── correction.py      # 版号更正原子事务与影响清单
│   ├── api_routes.py      # HTTP 路由
│   └── errors.py          # 业务异常
├── examples/
│   ├── api_requests.http  # 可试跑请求集合
│   └── try_api.sh         # curl 端到端脚本（带断言）
├── scripts/
│   └── selftest.py        # 71/60 项端到端自测
├── tests/
│   └── test_core.py       # 12 项单元测试
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── README.md
└── DELIVERY.md            # 已实现 / 实测 / 未完成
```
