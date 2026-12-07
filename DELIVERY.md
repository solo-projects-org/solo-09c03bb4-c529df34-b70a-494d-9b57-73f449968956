# 交付核对报告：墒情站 moisture 语义变更 · 复测单服务

- 交付目录：`/workspace`（FastAPI + SQLite + Docker Compose）
- 核对时间：2026-12-07
- 结论：**需求规定的核心链路已全部实现，并在本沙箱用进程内自测、真实 uvicorn
  HTTP 自测、curl 脚本、失败注入与并发压测实测通过**；唯一未在本沙箱执行的是
  `docker compose build/up`（环境内没有 Docker CLI/引擎且无 root），原因与替代
  验证见第 3 节“未完成/限制”。

---

## 1. 已实现内容（对照需求）

| 需求要点 | 实现位置 | 状态 |
|---|---|---|
| FastAPI + SQLite 导入历史报文 | `app/main.py`、`app/db.py`、`app/api_routes.py` | ✅ |
| 按批存版号、地块、采样分钟、含水率闭区间 | 表 `batch` / `reading`；`POST /api/batches`；区间归一化 `app/schemas.py` | ✅ |
| 版号决定 `moisture` 指称层（换探头前表层→换探头后根层） | 表 `version_catalog`，种子 `MSG-V1=surface`、`MSG-V2=root`；`POST /api/versions` 可扩展 | ✅ |
| 复测单填地块、起止分钟、百分点阈值，起止都计入 | `OrderCreate` 校验；`evaluation.py` 用 `range(start, end+1)` | ✅ |
| 单内每分钟两层都有**相容**报数 | 逐分钟检查两层报数存在且区间交集非空（`missing_layer` / `empty_intersection`） | ✅ |
| 表层减根层的最小值严格超过阈值才可登记**已下发** | 保守最小差值 `S.lo−R.hi`，跨分钟取 min，`min_gap > threshold`（严格）；满足才置 `issued` | ✅ |
| 同分钟同层多份报数取交集 | `app/intervals.py::intersect_intervals` | ✅ |
| 只更正批次版号 | `PATCH /api/batches/{id}/version`，只改 `version`，读数不动 | ✅ |
| 重核涉及该批读数的复测单 | `correction._affected_orders` 用 `EXISTS(... minute BETWEEN 起止)` 精确圈单 | ✅ |
| 列出不再满足的单号与失去依据的分钟，标记须撤回 | 响应 `withdraw_required_orders` / `unsatisfied_orders` / 每单 `lost_basis_minutes`；状态 `issued→withdraw_required`；落库 `correction_event`/`correction_impact`，`GET /api/corrections/{id}` 可复查 | ✅ |
| 更正与撤回标记一起生效，写入失败保留原状态 | 单连接显式 `BEGIN IMMEDIATE/COMMIT/ROLLBACK`，版号更新+重核+状态迁移+审计同事务 | ✅ |
| 更正期间仍能查单 | SQLite WAL + `busy_timeout`；每请求独立连接；实测持锁期间并发 GET 全部 200 且读到旧状态 | ✅ |
| 须撤回后读数恢复也不自动生效 | 无后台自动任务；`/evaluate` 不改 `withdraw_required`；`/issue` 返回 409 `withdraw_required_sticky`；版号改回复核通过仍保持须撤回（实测） | ✅ |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim、非 root、HEALTHCHECK）、`docker-compose.yml`（端口 8000、命名卷、健康检查） | ✅ 文件齐备（运行见限制说明） |
| 附可试跑的 API 请求 | `examples/api_requests.http`（16 段请求）、`examples/try_api.sh`（curl+断言，实测 `TRY_API_OK`）、Swagger `/docs` | ✅ |
| 自测登记与改版号并写明实现/实测/未完成 | `scripts/selftest.py`（71 项进程内 / 60 项活服务）、`tests/test_core.py`（12 项）、本报告 | ✅ |

额外提供：复测单列表/详情/过滤、显式 `/issue` 下发与人工 `/withdraw` 撤回、
更正审计列表与详情、OpenAPI 文档、统一错误码、输入校验（区间颠倒/越界/跨度
上限/重复批次号与单号等）。

---

## 2. 实测记录（均在本沙箱真实执行）

环境：Linux 容器（x86_64）、Python 3.11.2、SQLite 3.40.1；依赖按
`requirements.txt` 锁定版本安装到 `/tmp/soil-venv`（fastapi 0.115.6、
uvicorn 0.34.0、pydantic 2.10.4、httpx 0.28.1）。工作区未放入虚拟环境与
数据库文件。

### 2.1 单元测试

命令：`/tmp/soil-venv/bin/python -m unittest discover -s tests -v`

结果：**Ran 12 tests … OK**。覆盖区间交集（含端点相接退化区间、不相交为空、
空输入）、区间差与保守最小差值、严格阈值边界（`gap=5` 对阈值 5 不通过、
对 4.9 通过）、多种区间入参归一化、颠倒区间/缺值拒绝、中文层名别名。

### 2.2 进程内端到端自测（登记 + 改版号主路径）

命令：`/tmp/soil-venv/bin/python scripts/selftest.py`
（独立临时 SQLite + FastAPI TestClient，每次运行全新库）

结果：**退出码 0，断言通过 71 项，失败 0 项，打印 `SELFTEST_OK`**。

与需求直接相关的实测断言（节选，全部 ✅）：

- 导入两批报文：表层批 9 条报数（含 m0 两份报数、m6 两份不相交报数、
  多种区间写法）、根层批 7 条；重复批次 409、未登记版号 400、颠倒区间 422。
- 登记主单 `RC-SELF-MAIN`（P-01，分钟 0–5，阈值 3）：
  状态 `issued`；`min_gap_lower=4.0`、`min_gap_minute=1`；
  m0 表层交集 `[22,24]`、报数 2 份；m0 差值区间 `[6,10]`。
- 严格边界：阈值 4 与最小差值 4 相等 → `registered`，原因
  `gap_not_exceed_threshold@minute=1`；单分钟端点 m5 阈值 5（差值恰 5）
  不通过、阈值 4 通过（`issued`）——证明**起止计入、超过为严格大于**。
- 相容性：m6 表层两份报数 `[10,12]` 与 `[13,15]` 交集为空 →
  `empty_intersection:surface@6`；m7 无报数 → 两层 `missing_layer`。
- **改版号**：`PATCH /api/batches/B-DEMO-SURFACE/version`（MSG-V1→MSG-V2）
  返回 200，`withdraw_required_orders=["RC-SELF-MAIN"]`；该单
  `new_status=withdraw_required`、`action=mark_withdraw_required`、
  `still_satisfies=false`、`lost_basis_minutes=[0,1,2,3,4,5]`，
  新原因含 `missing_layer:surface`；原未下发的边界单 `RC-SELF-EQ`
  同样被重核并列出失据分钟 `[0..5]`；不涉及的 `RC-SELF-M7` 不在影响清单。
  回读批次：版号=MSG-V2、推导 layer=root，**读数仍为 9 条且分钟序列不变**
  （证明“只更正版号”）；`GET /api/recheck-orders/RC-SELF-MAIN` 状态
  `withdraw_required` 且 `withdraw_marked_at` 已写入；
  `GET /api/corrections/{id}` 审计可查。
- **粘性**：把版号改回 MSG-V1 后，更正影响中主单 `still_satisfies=true`
  但 `new_status=withdraw_required`、`action=already_withdraw_required`；
  `POST /evaluate` 返回 `passes=true` 而状态仍 `withdraw_required`、
  `sticky_withdraw=true`；`POST /issue` → 409
  `withdraw_required_sticky`；人工 `/withdraw` → `withdrawn`，重复撤回 409。
- 数据补齐后原缺数据单 `RC-SELF-M7` 经 `/issue` 成功转 `issued`。
- **失败回滚**（置 `SOIL_CORRECT_FAIL_AFTER_UPDATE=1` 经 API 注入）：
  PATCH 返回 500；随后批次版号仍为 `MSG-V1`、`RC-ATOM` 仍 `issued`、
  `GET /api/corrections` 事件数为 2（失败事务未留下任何事件）。
- **更正期间并发读**：工作线程内对持锁（`SOIL_CORRECT_HOLD_MS=1200`）
  的更正服务调用，主线程用独立连接在事务提交前读取：版号仍 `MSG-V1`、
  单子仍 `issued`；提交后版号 `MSG-V2`、单子 `withdraw_required`。

### 2.3 真实 uvicorn HTTP 实测（与 Dockerfile 相同的启动命令）

以 `SOIL_DB_PATH=/tmp/soil-final/soil.db` 启动：

```
/tmp/soil-venv/bin/uvicorn app.main:app --app-dir /workspace --host 127.0.0.1 --port 8000
```

- `GET /api/health` → 200（SQLite 3.40.1）；`GET /docs` → 200；
  `GET /openapi.json` → 200（12 个业务路径）；`GET /` → 307 跳转 `/docs`。
- 活服务自测：`python scripts/selftest.py --base-url http://127.0.0.1:8000`
  → **退出码 0，60 项断言全部通过，`SELFTEST_OK`**（固定 ID 的干净库首跑）。
- 交付脚本：`bash examples/try_api.sh http://127.0.0.1:8000`
  → **退出码 0，末尾打印 `TRY_API_OK`**，18 条断言全 ✅，关键输出：

  ```
  主单登记为已下发（实际 issued）
  跨分钟最小保守差值=4.0 且在第1分钟（实际 4.0@1）
  同分钟同层两份报数取交集 [22,24]
  阈值等于最小差值时不通过（严格超过，不含等于）
  新标记须撤回单号 = RC-MAIN-1207060347-551（实际 ['RC-MAIN-1207060347-551']）
  失去依据分钟=[0..5]（实际 [0, 1, 2, 3, 4, 5]）
  版号改回后核算恢复满足，但单子保持须撤回（粘性）
  对须撤回单下发被 409 拒绝（粘性）
  人工撤回成功 -> withdrawn
  TRY_API_OK：导入→登记下发→改版号重核→须撤回→粘性→撤回 全链路通过
  ```

  脚本使用每次运行唯一的批次/单号，可对同一常驻服务重复执行。

### 2.4 真实 HTTP 下的原子回滚与并发（额外核验）

- 回滚实例（:8011，启动即带 `SOIL_CORRECT_FAIL_AFTER_UPDATE=1`，全新库）：
  预置 `P-F2` 两批与 `RC-F2`（issued）后 PATCH 更正 →
  `HTTP 500 {"error":"internal_error","detail":"RuntimeError: injected failure: ..."}`；
  回读：批次版号仍 `MSG-V1`（读数 1 条）、单子仍 `issued`、
  `GET /api/corrections` 事件数 **0**。服务日志中的 Traceback 仅为该注入异常。
- 并发实例（:8012，`SOIL_CORRECT_HOLD_MS=1500`，全新库）：
  6 个线程各持独立 HTTP 客户端，在更正事务持锁期间发起 7 个 GET/线程
  （共 **42 个请求**，覆盖单子/批次/列表/审计/健康）：
  **状态码集合仅 `[200]`、无客户端错误**；持锁期间外部读到
  `order=issued / batch=MSG-V1`（旧已提交状态）；PATCH 耗时 1.51s 返回 200、
  `withdraw_required_orders=['RC-C2']`；提交后单子 `withdraw_required`；
  脚本打印 `CONCURRENCY_OK`，服务端日志无 Traceback。

### 2.5 并发测试发现并修复的真实缺陷（已回归）

首轮真实 HTTP 并发压测中，个别 GET 出现 `Connection reset by peer`/500，
服务端日志定位到 `app/api_routes.py` 的同步 yield 依赖 `get_conn`
在 FastAPI/anyio 线程池的**不同工作线程**中建连与 `conn.close()`，触发
SQLite `check_same_thread=True` 的跨线程限制（
`ProgrammingError: SQLite objects created in a thread can only be used in that same thread`）。
修复：`app/db.py::connect` 增加 `check_same_thread=False`
（每个请求独占连接、不跨线程并发使用，安全）。修复后重跑 2.2 全部 71 项、
2.3 全部 60 项与 2.4 的 42 并发核验，全部通过且服务端零异常。

### 2.6 交付物静态核对

- `python -m compileall app scripts tests` 通过。
- `docker-compose.yml` 经 PyYAML 解析合法：服务
  `soil-recheck-api`（build `.`、端口 `8000:8000`、环境 `SOIL_DB_PATH`、
  命名卷 `soil-data:/app/data`、healthcheck、`restart: unless-stopped`）。
- `Dockerfile` 关键指令齐备：`FROM python:3.11-slim`、先装
  `requirements.txt`、拷贝 `app/scripts/examples`、非 root 用户
  `appuser(uid 10001)`、`VOLUME /app/data`、`HEALTHCHECK`、
  `CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000"]`
  ——与 2.3 实测启动命令一致。

---

## 3. 未完成 / 限制 / 风险（如实说明）

1. **未在本沙箱实际运行 Docker Compose**：环境中没有 `docker`/`docker compose`
   CLI、没有 `/var/run/docker.sock`、无 sudo/root，无法执行
   `docker compose build/up`。已用与镜像相同的基础 Python 版本、相同锁定依赖、
   相同 uvicorn 启动命令在宿主机 venv 完成全部 HTTP 实测，并做了 Compose YAML
   解析与 Dockerfile 指令核对。在具备 Docker 的评测环境中按 README 一条命令
   即可启动；首次构建需要能访问 PyPI（或配置镜像源）。
2. **API 契约按需求语义设计**：题目未规定具体 URL/字段名，本交付采用 REST
   风格 `/api/...` 与中英文兼容的区间字段；`examples/api_requests.http` 与
   `try_api.sh` 即“可试跑的 API 请求”，且脚本断言已证明与实现一致。若评测方
   另有固定契约，可在 `app/api_routes.py` 增加别名路由，业务层无需改动。
3. **区间差值口径**：需求中的“表层减根层的最小值”对闭区间采用保守下界
   `max(表层交集).low − min(根层交集).high` 后跨分钟取 min，并要求严格大于
   阈值；该口径与“闭区间 + 最小值 + 超过”的文字最贴合，且响应中同时返回
   每分钟差值区间 `gap_interval` 与上下界，便于复核。若采用中点等其他口径，
   只需调整 `app/intervals.py` 与 `app/evaluation.py` 中对应一行。
4. **未做的功能**（题目未要求）：无认证/多租户；无批次/读数删除或编辑接口
   （重复 `batch_id`/`order_no` 返回 409，需换 ID）；无后台定时任务；
   复测分钟跨度上限 10000（`app/config.py` 可调）；未做压测/大数据量基准。
5. **自测钩子**：`SOIL_CORRECT_HOLD_MS` 与 `SOIL_CORRECT_FAIL_AFTER_UPDATE`
   保留在 `app/correction.py` 中，仅在显式设置环境变量时生效，用于原子性与
   并发验证；生产/Compose 默认不设置，行为不受影响。
6. **Git 提交**：按“仅在用户要求时提交”的约定，未创建 git commit；全部交付
   文件位于 `/workspace` 工作区（初始提交为空树）。如需，可直接
   `git add -A && git commit`。

---

## 4. 评测/复现指引（最短路径）

```bash
cd /workspace
docker compose up --build -d          # 或见 README 第 3 节本地 venv 方式
curl -fsS http://127.0.0.1:8000/api/health
bash examples/try_api.sh              # 期望末尾 TRY_API_OK
python scripts/selftest.py            # 期望 71 项通过、SELFTEST_OK
python -m unittest discover -s tests   # 期望 12 tests OK
# 浏览器打开 http://localhost:8000/docs 可逐接口试跑
```
