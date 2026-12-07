#!/usr/bin/env python3
"""墒情复测服务端到端自测（无需 pytest）。

两种运行方式：

1. 进程内自测（默认，使用临时 SQLite + FastAPI TestClient），
   覆盖全部业务规则，包括更正失败回滚与更正期间并发读：

       /tmp/soil-venv/bin/python scripts/selftest.py
       或在装好依赖的环境： python3 scripts/selftest.py

2. 对已启动的服务跑同一套主流程（Docker Compose / uvicorn 均可）：

       python3 scripts/selftest.py --base-url http://127.0.0.1:8000

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 进程内模式必须在导入 app 之前指定独立临时库；
# 强制覆盖环境变量，保证自测绝不触碰 SOIL_DB_PATH 指向的真实数据库
# （例如在 Compose 容器内执行 `python scripts/selftest.py` 时）。
_TMP_DB = Path(tempfile.mkdtemp(prefix="soil-selftest-")) / "selftest.db"
os.environ["SOIL_DB_PATH"] = str(_TMP_DB)
# 安静一点：失败注入会触发 500 日志，自测里忽略应用/HTTP 库日志。
import logging  # noqa: E402

logging.getLogger("soil_recheck").setLevel(logging.CRITICAL)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} :: {detail}")
        print(f"  ❌ {name}  {detail}")


class Api:
    """统一 TestClient / httpx 活服务的调用接口。"""

    def __init__(self, base_url: str | None = None):
        self.base_url = base_url
        self._client = None
        if base_url:
            import httpx

            self._client = httpx.Client(base_url=base_url, timeout=10)
        else:
            from fastapi.testclient import TestClient
            from app.main import app

            # raise_server_exceptions=False：失败注入的 500 走异常处理器返回 JSON，
            # 而不是让 TestClient 直接抛出。
            self._client = TestClient(app, raise_server_exceptions=False)
            self._client.__enter__()

    def close(self) -> None:
        if self._client is not None and not self.base_url:
            self._client.__exit__(None, None, None)
        elif self._client is not None:
            self._client.close()

    def req(self, method: str, path: str, payload=None):
        if payload is None:
            resp = self._client.request(method, path)
        else:
            resp = self._client.request(method, path, json=payload)
        try:
            body = resp.json()
        except Exception:
            body = {"_raw": resp.text}
        return resp.status_code, body


def jget(body: dict, *keys, default=None):
    cur = body
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


# ---------------------------------------------------------------------------
# 场景数据
# ---------------------------------------------------------------------------

PLOT = "P-01"
B_S = "B-DEMO-SURFACE"   # MSG-V1 -> 表层
B_R = "B-DEMO-ROOT"      # MSG-V2 -> 根层

SURFACE_READINGS = [
    # m0 两份报数相交：[20,24] ∩ [22,25] = [22,24]
    {"minute": 0, "moisture_low": 20, "moisture_high": 24, "ref": "S0-a"},
    {"minute": 0, "moisture_range": [22, 25], "ref": "S0-b"},
    {"minute": 1, "moisture_interval": [21, 23], "ref": "S1"},
    {"minute": 2, "interval": {"low": 20, "high": 22}, "ref": "S2"},
    {"minute": 3, "moisture": 24, "moisture_low": 23, "moisture_high": 25, "ref": "S3"},
    {"minute": 4, "low": 21, "high": 23, "ref": "S4"},
    {"minute": 5, "moisture_range": [20, 22], "ref": "S5"},
    # m6 两份报数不相交 -> 交集为空（不相容）
    {"minute": 6, "moisture_low": 10, "moisture_high": 12, "ref": "S6-a"},
    {"minute": 6, "moisture_high": 15, "moisture_low": 13, "ref": "S6-b"},
]

ROOT_READINGS = [
    {"minute": 0, "moisture_range": [14, 16], "ref": "R0"},
    {"minute": 1, "moisture_range": [15, 17], "ref": "R1"},
    {"minute": 2, "moisture_range": [13, 15], "ref": "R2"},
    {"minute": 3, "moisture_range": [16, 18], "ref": "R3"},
    {"minute": 4, "moisture_range": [14, 16], "ref": "R4"},
    {"minute": 5, "moisture_range": [13, 15], "ref": "R5"},
    {"minute": 6, "moisture_range": [20, 22], "ref": "R6"},
]


def run_main_flow(api: Api, inprocess: bool) -> None:
    print("\n=== 0. 健康检查与内置版号 ===")
    status, body = api.req("GET", "/api/health")
    check("health 200", status == 200 and body.get("status") == "ok", f"{status} {body}")

    status, versions = api.req("GET", "/api/versions")
    vmap = {v["version"]: v["layer"] for v in versions}
    check("内置 MSG-V1=surface", vmap.get("MSG-V1") == "surface", str(vmap))
    check("内置 MSG-V2=root", vmap.get("MSG-V2") == "root", str(vmap))

    status, body = api.req(
        "POST",
        "/api/versions",
        {"version": "MSG-V3", "layer": "表层", "label": "自测登记版号", "note": "别名中文 layer"},
    )
    check("登记新版号(中文层名) 201", status == 201 and body.get("layer") == "surface", f"{status} {body}")

    print("\n=== 1. 按批导入历史报文（闭区间 + 多种字段写法） ===")
    status, bs = api.req(
        "POST",
        "/api/batches",
        {
            "batch_id": B_S,
            "version": "MSG-V1",
            "plot": PLOT,
            "note": "换探头前表层报文",
            "readings": SURFACE_READINGS,
        },
    )
    check("导入表层批 201", status == 201, f"{status} {bs}")
    check("表层批读数 9 条", bs.get("reading_count") == 9, str(bs.get("reading_count")))
    check("表层批推导 layer=surface", bs.get("layer") == "surface", str(bs.get("layer")))

    status, br = api.req(
        "POST",
        "/api/batches",
        {"batch_id": B_R, "version": "MSG-V2", "plot": PLOT, "note": "换探头后根层报文",
         "readings": ROOT_READINGS},
    )
    check("导入根层批 201", status == 201, f"{status} {br}")
    check("根层批读数 7 条", br.get("reading_count") == 7, str(br.get("reading_count")))

    status, dup = api.req("POST", "/api/batches", {
        "batch_id": B_S, "version": "MSG-V1", "plot": PLOT,
        "readings": [{"minute": 0, "moisture": 1.0}],
    })
    check("重复批次号 409", status == 409 and dup.get("error") == "batch_exists", f"{status} {dup}")

    status, bad = api.req("POST", "/api/batches", {
        "batch_id": "B-BAD-VER", "version": "MSG-NOPE", "plot": PLOT,
        "readings": [{"minute": 0, "moisture": 1.0}],
    })
    check("未登记版号 400", status == 400 and bad.get("error") == "unknown_version", f"{status} {bad}")

    status, invalid = api.req("POST", "/api/batches", {
        "batch_id": "B-BAD-INTERVAL", "version": "MSG-V1", "plot": PLOT,
        "readings": [{"minute": 0, "moisture_low": 30, "moisture_high": 10}],
    })
    check("颠倒闭区间 422", status == 422, f"{status} {invalid}")

    print("\n=== 2. 登记复测单：交集 / 闭端点 / 严格大于 ===")
    # 主单 [0,5] T=3：最小保守差值=4（m1: 21-17），4>3 通过 -> 已下发
    status, main_order = api.req("POST", "/api/recheck-orders", {
        "order_no": "RC-SELF-MAIN", "plot": PLOT,
        "minute_start": 0, "minute_end": 5, "threshold_pp": 3,
    })
    ev = main_order.get("evaluation", {})
    check("主单登记 201", status == 201, f"{status} {main_order}")
    check("主单状态=issued(已下发)", main_order.get("status") == "issued", main_order.get("status"))
    check("主单核算 passes", ev.get("passes") is True, json.dumps(ev.get("reasons"), ensure_ascii=False))
    check("跨分钟最小差值=4.0", ev.get("min_gap_lower") == 4.0, str(ev.get("min_gap_lower")))
    check("最小值出现在第 1 分钟", ev.get("min_gap_minute") == 1, str(ev.get("min_gap_minute")))
    m0 = ev["minutes"][0]
    check("m0 表层多报交集=[22,24]", m0["surface"]["intersection"] == [22.0, 24.0],
          str(m0["surface"]["intersection"]))
    check("m0 表层报数 2 份", m0["surface"]["report_count"] == 2, str(m0["surface"]["report_count"]))
    check("m0 差值区间=[6,10]", m0["gap_interval"] == [6.0, 10.0], str(m0["gap_interval"]))

    # 边界：阈值=4 而最小差值恰为 4 -> 不满足“超过” -> 已登记未下发
    status, eq_order = api.req("POST", "/api/recheck-orders", {
        "order_no": "RC-SELF-EQ", "plot": PLOT,
        "minute_start": 0, "minute_end": 5, "threshold_pp": 4,
    })
    eq_ev = eq_order.get("evaluation", {})
    check("等值阈值单状态=registered", eq_order.get("status") == "registered", eq_order.get("status"))
    check("等值阈值不通过", eq_ev.get("passes") is False)
    codes = {(r["code"], r["minute"]) for r in eq_ev.get("reasons", [])}
    check("在第1分钟报 gap_not_exceed_threshold",
          ("gap_not_exceed_threshold", 1) in codes, str(codes))

    # 端点计入：仅第 5 分钟，差值下界=5，阈值=5 等值不通过；阈值=4 通过
    status, m5eq = api.req("POST", "/api/recheck-orders", {
        "order_no": "RC-SELF-M5EQ", "plot": PLOT,
        "minute_start": 5, "minute_end": 5, "threshold_pp": 5,
    })
    check("闭端点 m5 等值不通过 -> registered",
          m5eq.get("status") == "registered" and m5eq["evaluation"]["min_gap_lower"] == 5.0,
          f"{m5eq.get('status')} {m5eq.get('evaluation', {}).get('min_gap_lower')}")

    status, m5ok = api.req("POST", "/api/recheck-orders", {
        "order_no": "RC-SELF-M5OK", "plot": PLOT,
        "minute_start": 5, "minute_end": 5, "threshold_pp": 4,
    })
    check("闭端点 m5 差值5>4 -> issued", m5ok.get("status") == "issued", m5ok.get("status"))

    # 不相容交集：m6 表层两份报数不相交
    status, compat = api.req("POST", "/api/recheck-orders", {
        "order_no": "RC-SELF-M6", "plot": PLOT,
        "minute_start": 6, "minute_end": 6, "threshold_pp": 0,
    })
    c_ev = compat.get("evaluation", {})
    check("m6 不相容 -> registered", compat.get("status") == "registered", compat.get("status"))
    check("m6 原因含 empty_intersection:surface@6",
          any(r["code"] == "empty_intersection" and r["minute"] == 6 and r["layer"] == "surface"
              for r in c_ev.get("reasons", [])),
          json.dumps(c_ev.get("reasons"), ensure_ascii=False))

    # 完全无报数分钟
    status, missing = api.req("POST", "/api/recheck-orders", {
        "order_no": "RC-SELF-M7", "plot": PLOT,
        "minute_start": 7, "minute_end": 7, "threshold_pp": 0,
    })
    check("m7 缺两层 -> registered", missing.get("status") == "registered")
    check("m7 两条 missing_layer",
          {r["layer"] for r in missing["evaluation"]["reasons"] if r["code"] == "missing_layer"}
          == {"surface", "root"},
          json.dumps(missing["evaluation"]["reasons"], ensure_ascii=False))

    # 起止颠倒 / 跨度过大 422
    status, bad_span = api.req("POST", "/api/recheck-orders", {
        "order_no": "RC-BAD-SPAN", "plot": PLOT, "minute_start": 9, "minute_end": 1, "threshold_pp": 1})
    check("起止颠倒 422", status == 422, f"{status}")

    print("\n=== 3. 只更正批次版号 -> 原子重核 + 须撤回 ===")
    status, corr = api.req("PATCH", f"/api/batches/{B_S}/version",
                           {"version": "MSG-V2", "reason": "版号录入错误：该批实为换探头后根层报文"})
    first_corr_id = corr.get("correction_id")
    check("更正请求 200", status == 200, f"{status} {corr}")
    check("correction_id 已生成", isinstance(first_corr_id, int) and first_corr_id >= 1,
          str(first_corr_id))
    check("changed=true", corr.get("changed") is True)
    check("新标记须撤回含 RC-SELF-MAIN",
          "RC-SELF-MAIN" in corr.get("withdraw_required_orders", []),
          str(corr.get("withdraw_required_orders")))

    impacts = {o["order_no"]: o for o in corr.get("orders", [])}
    main_imp = impacts.get("RC-SELF-MAIN")
    check("主单影响存在", main_imp is not None, str(impacts.keys()))
    if main_imp:
        check("主单 new_status=withdraw_required", main_imp["new_status"] == "withdraw_required",
              main_imp["new_status"])
        check("主单 action=mark_withdraw_required",
              main_imp["action"] == "mark_withdraw_required", main_imp["action"])
        check("主单不再满足条件", main_imp["still_satisfies"] is False)
        check("失去依据分钟=[0..5]", main_imp["lost_basis_minutes"] == [0, 1, 2, 3, 4, 5],
              str(main_imp["lost_basis_minutes"]))
        check("新核算含 missing_layer surface",
              any(r["code"] == "missing_layer" and r["layer"] == "surface"
                  for r in main_imp["reasons"]),
              json.dumps(main_imp["reasons"], ensure_ascii=False))

    eq_imp = impacts.get("RC-SELF-EQ")
    check("原未下发单 RC-SELF-EQ 仍列在影响清单且失据[0..5]",
          eq_imp is not None and eq_imp["lost_basis_minutes"] == [0, 1, 2, 3, 4, 5]
          and eq_imp["new_status"] == "registered",
          json.dumps(eq_imp, ensure_ascii=False)[:400])

    check("不涉及的 RC-SELF-M7 不在影响清单", "RC-SELF-M7" not in impacts, str(impacts.keys()))

    status, order_after = api.req("GET", "/api/recheck-orders/RC-SELF-MAIN")
    check("查单：主单状态须撤回", order_after.get("status") == "withdraw_required",
          order_after.get("status"))
    check("查单：withdraw_marked_at 已写入", bool(order_after.get("withdraw_marked_at")),
          str(order_after.get("withdraw_marked_at")))

    status, lst = api.req("GET", "/api/recheck-orders?status=withdraw_required")
    check("按状态过滤须撤回列表含主单",
          any(o["order_no"] == "RC-SELF-MAIN" for o in lst), str([o["order_no"] for o in lst]))

    status, corr1 = api.req("GET", f"/api/corrections/{first_corr_id}")
    check(f"更正审计 GET /api/corrections/{first_corr_id} 可查",
          status == 200 and any(o["order_no"] == "RC-SELF-MAIN" for o in corr1.get("orders", [])),
          f"{status}")

    status, batch_after = api.req("GET", f"/api/batches/{B_S}")
    check("批次版号已更正为 MSG-V2 且 layer=root",
          batch_after.get("version") == "MSG-V2" and batch_after.get("layer") == "root",
          f"{batch_after.get('version')}/{batch_after.get('layer')}")
    check("更正只动版号：读数仍为 9 条且分钟不变",
          batch_after.get("reading_count") == 9 and
          [r["minute"] for r in batch_after["readings"]] == [0, 0, 1, 2, 3, 4, 5, 6, 6],
          str([(r["minute"], r["moisture_interval"]) for r in batch_after["readings"]]))

    print("\n=== 4. 粘性：版号改回、依据恢复，也不自动恢复下发 ===")
    status, revert = api.req("PATCH", f"/api/batches/{B_S}/version",
                             {"version": "MSG-V1", "reason": "复核后改回原版号"})
    revert_corr_id = revert.get("correction_id")
    check("改回更正 200 且生成新事件 ID",
          status == 200 and isinstance(revert_corr_id, int) and revert_corr_id > first_corr_id,
          f"{status} id={revert_corr_id} first={first_corr_id}")
    rev_imp = {o["order_no"]: o for o in revert.get("orders", {})}.get("RC-SELF-MAIN")
    check("改回后当前核算重新满足", rev_imp is not None and rev_imp["still_satisfies"] is True,
          json.dumps(rev_imp and rev_imp["evaluation"].get("reasons"), ensure_ascii=False))
    check("但主单仍为 withdraw_required（粘性）",
          rev_imp is not None and rev_imp["new_status"] == "withdraw_required"
          and rev_imp["action"] == "already_withdraw_required",
          json.dumps({k: rev_imp and rev_imp[k] for k in ("new_status", "action")}, ensure_ascii=False))
    check("改回更正没有新标记任何须撤回单",
          revert.get("withdraw_required_orders") == [], str(revert.get("withdraw_required_orders")))

    status, ev_again = api.req("POST", "/api/recheck-orders/RC-SELF-MAIN/evaluate")
    check("手动 evaluate：当前 facts 已恢复 passes=true",
          ev_again.get("evaluation", {}).get("passes") is True,
          json.dumps(ev_again.get("evaluation", {}).get("reasons"), ensure_ascii=False))
    check("手动 evaluate：状态仍 withdraw_required 且 sticky=true",
          ev_again.get("status") == "withdraw_required" and ev_again.get("sticky_withdraw") is True,
          f"{ev_again.get('status')}/{ev_again.get('sticky_withdraw')}")

    status, issue_sticky = api.req("POST", "/api/recheck-orders/RC-SELF-MAIN/issue")
    check("对须撤回单调用 issue 返回 409 sticky",
          status == 409 and issue_sticky.get("error") == "withdraw_required_sticky",
          f"{status} {issue_sticky.get('error')}")

    status, withdrawn = api.req("POST", "/api/recheck-orders/RC-SELF-MAIN/withdraw",
                                 {"reason": "测试确认撤回"})
    check("人工撤回 -> withdrawn", status == 200 and withdrawn.get("status") == "withdrawn",
          f"{status} {withdrawn.get('status')}")
    status, withdraw_again = api.req("POST", "/api/recheck-orders/RC-SELF-MAIN/withdraw", {})
    check("重复撤回 409", status == 409 and withdraw_again.get("error") == "already_withdrawn",
          f"{status} {withdraw_again.get('error')}")

    print("\n=== 5. 数据补齐后 draft 单可显式 issue 下发 ===")
    # RC-SELF-M7 缺数据；补一批 P-01 的 m7 两层报数后再 issue
    status, b7s = api.req("POST", "/api/batches", {
        "batch_id": "B-DEMO-SURFACE-M7", "version": "MSG-V1", "plot": PLOT,
        "readings": [{"minute": 7, "moisture_range": [24, 26]}]})
    check("补 m7 表层批", status == 201, f"{status} {b7s}")
    status, b7r = api.req("POST", "/api/batches", {
        "batch_id": "B-DEMO-ROOT-M7", "version": "MSG-V2", "plot": PLOT,
        "readings": [{"minute": 7, "moisture_range": [15, 17]}]})
    check("补 m7 根层批", status == 201, f"{status} {b7r}")
    status, issued_m7 = api.req("POST", "/api/recheck-orders/RC-SELF-M7/issue")
    check("补齐后 issue RC-SELF-M7 -> issued",
          status == 200 and issued_m7.get("status") == "issued",
          f"{status} {issued_m7.get('error')} {json.dumps(issued_m7.get('order', {}).get('evaluation', {}).get('reasons'), ensure_ascii=False)}")

    return corr


def run_atomicity_and_concurrency() -> None:
    print("\n=== 6. 写入失败回滚：版号与单子状态保持原样 ===")
    api = Api()
    try:
        api.req("POST", "/api/batches", {
            "batch_id": "B-ATOM-S", "version": "MSG-V1", "plot": "P-ATOM",
            "readings": [{"minute": 0, "moisture_range": [20, 22]}]})
        api.req("POST", "/api/batches", {
            "batch_id": "B-ATOM-R", "version": "MSG-V2", "plot": "P-ATOM",
            "readings": [{"minute": 0, "moisture_range": [10, 12]}]})
        status, order = api.req("POST", "/api/recheck-orders", {
            "order_no": "RC-ATOM", "plot": "P-ATOM",
            "minute_start": 0, "minute_end": 0, "threshold_pp": 3})
        check("原子性前置：RC-ATOM 已下发", order.get("status") == "issued", f"{status} {order}")

        os.environ["SOIL_CORRECT_FAIL_AFTER_UPDATE"] = "1"
        status, failed = api.req("PATCH", "/api/batches/B-ATOM-S/version",
                                 {"version": "MSG-V2", "reason": "注入失败"})
        os.environ.pop("SOIL_CORRECT_FAIL_AFTER_UPDATE", None)
        check("注入失败时 API 返回 500", status == 500, f"{status} {failed.get('error')}")

        status, bs = api.req("GET", "/api/batches/B-ATOM-S")
        check("回滚后批次版号仍是 MSG-V1", bs.get("version") == "MSG-V1", bs.get("version"))
        status, ro = api.req("GET", "/api/recheck-orders/RC-ATOM")
        check("回滚后复测单仍是 issued", ro.get("status") == "issued", ro.get("status"))
        status, corrs = api.req("GET", "/api/corrections")
        check("失败事务未留下更正事件（主流程已有 2 条）",
              isinstance(corrs, list) and len(corrs) == 2,
              f"corrections={[c['correction_id'] for c in corrs] if isinstance(corrs, list) else corrs}")
    finally:
        os.environ.pop("SOIL_CORRECT_FAIL_AFTER_UPDATE", None)
        api.close()

    print("\n=== 7. 更正事务进行中仍可查单（WAL 并发读） ===")
    from app.db import connect as db_connect
    from app import correction as corr_service

    reader = db_connect()
    try:
        # 准备 P-CONC 数据与已下发单（走 API 提交）。
        api = Api()
        try:
            api.req("POST", "/api/batches", {
                "batch_id": "B-CONC-S", "version": "MSG-V1", "plot": "P-CONC",
                "readings": [{"minute": 0, "moisture_range": [22, 24]}]})
            api.req("POST", "/api/batches", {
                "batch_id": "B-CONC-R", "version": "MSG-V2", "plot": "P-CONC",
                "readings": [{"minute": 0, "moisture_range": [14, 16]}]})
            _, o = api.req("POST", "/api/recheck-orders", {
                "order_no": "RC-CONC", "plot": "P-CONC",
                "minute_start": 0, "minute_end": 0, "threshold_pp": 3})
            check("并发前置：RC-CONC issued", o.get("status") == "issued", o.get("status"))
        finally:
            api.close()

        os.environ["SOIL_CORRECT_HOLD_MS"] = "1200"
        errors: list[BaseException] = []

        def worker():
            # 写连接在工作线程内创建与使用，符合 sqlite 线程约束与真实请求路径。
            writer = db_connect()
            try:
                corr_service.correct_batch_version(writer, "B-CONC-S", "MSG-V2", "并发持锁测试")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                writer.close()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.4)  # 确保写事务已开始并停在提交前
        try:
            ver = reader.execute(
                "SELECT version FROM batch WHERE batch_id='B-CONC-S'"
            ).fetchone()[0]
            st = reader.execute(
                "SELECT status FROM recheck_order WHERE order_no='RC-CONC'"
            ).fetchone()[0]
            check("更正未提交时读者读到旧版号 MSG-V1", ver == "MSG-V1", ver)
            check("更正未提交时查单读到旧状态 issued（更正期间仍能查单）",
                  st == "issued", st)
        finally:
            thread.join(timeout=10)
            os.environ.pop("SOIL_CORRECT_HOLD_MS", None)
        check("持锁更正最终成功提交且无异常", not errors and not thread.is_alive(),
              repr(errors))
        final_ver = reader.execute(
            "SELECT version FROM batch WHERE batch_id='B-CONC-S'"
        ).fetchone()[0]
        final_st = reader.execute(
            "SELECT status FROM recheck_order WHERE order_no='RC-CONC'"
        ).fetchone()[0]
        check("提交后版号=MSG-V2", final_ver == "MSG-V2", final_ver)
        check("提交后单子=withdraw_required", final_st == "withdraw_required", final_st)
    finally:
        os.environ.pop("SOIL_CORRECT_HOLD_MS", None)
        reader.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None, help="对已运行的服务做 HTTP 自测")
    args = parser.parse_args()

    if args.base_url:
        print(f"对活服务执行主流程自测：{args.base_url}")
        api = Api(base_url=args.base_url)
        try:
            run_main_flow(api, inprocess=False)
        finally:
            api.close()
    else:
        print(f"进程内自测，临时数据库：{_TMP_DB}")
        api = Api()
        try:
            run_main_flow(api, inprocess=True)
        finally:
            api.close()
        run_atomicity_and_concurrency()

    print("\n" + "=" * 64)
    print(f"断言通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        print("失败明细：")
        for item in FAILURES:
            print(" -", item)
        return 1
    print("SELFTEST_OK")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        raise SystemExit(2)
