"""FastAPI 路由：版号字典、历史报文导入、复测单登记与版号更正。"""

from __future__ import annotations

import logging
import sqlite3
from typing import Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from . import correction as correction_service
from .db import connect
from .errors import ApiError
from .schemas import (
    BatchCreate,
    OrderCreate,
    VersionCorrection,
    VersionUpsert,
    WithdrawRequest,
)
from . import services

logger = logging.getLogger("soil_recheck")

router = APIRouter(prefix="/api")


def get_conn():
    """每个请求一个 SQLite 连接，请求结束关闭。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 健康检查与根信息
# ---------------------------------------------------------------------------

@router.get("/health", tags=["meta"])
def health(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    sqlite_version = conn.execute("SELECT sqlite_version() AS v").fetchone()["v"]
    return {
        "status": "ok",
        "service": "soil-moisture-recheck",
        "storage": "sqlite",
        "sqlite_version": sqlite_version,
        "rule_summary": "同分钟同层多报取交集；每分钟表层减根层最小保守差值须严格大于阈值；起止分钟计入。",
    }


@router.get("/", tags=["meta"], include_in_schema=False)
def root_info() -> dict:
    return {
        "service": "墒情站 moisture 语义变更复测系统",
        "docs": "/docs",
        "health": "/api/health",
        "examples": "examples/api_requests.http 与 examples/try_api.sh",
    }


# ---------------------------------------------------------------------------
# 版号字典
# ---------------------------------------------------------------------------

@router.get("/versions", tags=["version"], summary="列出版号及其 moisture 指称土层")
def get_versions(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
    return services.list_versions(conn)


@router.post("/versions", tags=["version"], status_code=201, summary="登记/更正版号的土层语义")
def post_version(
    payload: VersionUpsert, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    return services.upsert_version(conn, payload)


# ---------------------------------------------------------------------------
# 批次报文导入
# ---------------------------------------------------------------------------

@router.post("/batches", tags=["batch"], status_code=201, summary="按批导入历史报文")
def post_batch(
    payload: BatchCreate, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    """按批保存版号、地块、采样分钟与含水率闭区间。

    同一批内的全部报数在一个事务里写入；版号必须先在版号字典中登记土层语义。
    """
    return services.create_batch(conn, payload)


@router.get("/batches", tags=["batch"], summary="列出导入批次")
def get_batches(
    plot: Optional[str] = Query(default=None),
    version: Optional[str] = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[dict]:
    return services.list_batches(conn, plot=plot, version=version)


@router.get("/batches/{batch_id}", tags=["batch"], summary="查看批次及其全部报数")
def get_batch(batch_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return services.batch_to_detail(conn, batch_id)


@router.patch(
    "/batches/{batch_id}/version",
    tags=["batch"],
    summary="只更正批次版号，并原子重核受影响复测单、标记须撤回",
)
def patch_batch_version(
    batch_id: str,
    payload: VersionCorrection,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    """更正与撤回标记在同一 SQLite 事务内一起提交；失败整体回滚。

    响应中的 ``orders`` 给出每张涉及复测单的新状态、是否仍满足条件、
    ``lost_basis_minutes``（失去依据的分钟）与逐分钟核算。
    """
    return correction_service.correct_batch_version(
        conn, batch_id, payload.version, payload.reason
    )


# ---------------------------------------------------------------------------
# 复测单
# ---------------------------------------------------------------------------

@router.post("/recheck-orders", tags=["order"], status_code=201, summary="登记复测单并尝试下发")
def post_order(
    payload: OrderCreate, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    """登记地块、起止分钟（均计入）与百分点阈值。

    若当前数据满足全部条件，直接登记为 ``issued``（已下发）；
    否则状态为 ``registered``（已登记未下发），响应附带原因与核算明细，
    数据补齐后可调用 ``/issue`` 再次核验下发。
    """
    return services.create_order(conn, payload)


@router.get("/recheck-orders", tags=["order"], summary="列出复测单")
def get_orders(
    plot: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None, description="registered/issued/withdraw_required/withdrawn"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[dict]:
    return services.list_orders(conn, plot=plot, status=status)


@router.get("/recheck-orders/{order_no}", tags=["order"], summary="查看复测单与最新核算")
def get_order(order_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return services.get_order(conn, order_no)


@router.post(
    "/recheck-orders/{order_no}/evaluate",
    tags=["order"],
    summary="按当前读数重新核算（不改状态；须撤回标记保持粘性）",
)
def evaluate_order(
    order_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    order = services.refresh_evaluation(conn, order_no)
    return {
        "order_no": order["order_no"],
        "status": order["status"],
        "status_label": order["status_label"],
        "sticky_withdraw": order["status"] == "withdraw_required",
        "evaluation": order["evaluation"],
    }


@router.post(
    "/recheck-orders/{order_no}/issue",
    tags=["order"],
    summary="核验并登记为已下发（条件不满足返回 409 与核算明细）",
)
def issue_order(order_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return services.issue_order(conn, order_no)


@router.post(
    "/recheck-orders/{order_no}/withdraw",
    tags=["order"],
    summary="人工确认撤回（须撤回 -> 已撤回）",
)
def withdraw_order(
    order_no: str,
    payload: WithdrawRequest,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    return services.withdraw_order(conn, order_no, payload.reason)


# ---------------------------------------------------------------------------
# 更正审计
# ---------------------------------------------------------------------------

@router.get("/corrections", tags=["correction"], summary="列出版号更正记录")
def get_corrections(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
    return correction_service.list_corrections(conn)


@router.get(
    "/corrections/{correction_id}",
    tags=["correction"],
    summary="查看某次更正的影响清单（单号、失据分钟）",
)
def get_correction(correction_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return correction_service.get_correction(conn, correction_id)
