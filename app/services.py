"""版号字典、批次导入与复测单登记/查询的服务层。

路由层只做参数绑定与 HTTP 映射，所有业务规则集中在这里，
便于用 ``scripts/selftest.py`` 与单元测试直接覆盖。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Optional

from .db import immediate_transaction, now_str
from .errors import ApiError
from .evaluation import evaluate_order
from .schemas import (
    BatchCreate,
    OrderCreate,
    STATUS_LABELS_CN,
    VersionUpsert,
)


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def version_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "version": row["version"],
        "layer": row["layer"],
        "layer_label": {"surface": "表层", "root": "根层"}[row["layer"]],
        "label": row["label"],
        "note": row["note"],
        "created_at": row["created_at"],
    }


def reading_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "minute": row["minute"],
        "moisture_low": round(float(row["low"]), 6),
        "moisture_high": round(float(row["high"]), 6),
        "moisture_interval": [round(float(row["low"]), 6), round(float(row["high"]), 6)],
        "ref": row["ref"],
        "created_at": row["created_at"],
    }


def batch_to_summary(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    stats = conn.execute(
        """
        SELECT COUNT(*) AS cnt, MIN(minute) AS min_minute, MAX(minute) AS max_minute
        FROM reading WHERE batch_id = ?
        """,
        (row["batch_id"],),
    ).fetchone()
    layer_row = conn.execute(
        "SELECT layer, label FROM version_catalog WHERE version = ?", (row["version"],)
    ).fetchone()
    return {
        "batch_id": row["batch_id"],
        "version": row["version"],
        "layer": layer_row["layer"] if layer_row else None,
        "layer_label": (
            {"surface": "表层", "root": "根层"}[layer_row["layer"]] if layer_row else None
        ),
        "plot": row["plot"],
        "note": row["note"],
        "reading_count": stats["cnt"],
        "minute_min": stats["min_minute"],
        "minute_max": stats["max_minute"],
        "created_at": row["created_at"],
    }


def batch_to_detail(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM batch WHERE batch_id = ?", (batch_id,)).fetchone()
    if row is None:
        raise ApiError(404, "batch_not_found", f"批次 {batch_id} 不存在")
    data = batch_to_summary(conn, row)
    readings = conn.execute(
        "SELECT * FROM reading WHERE batch_id = ? ORDER BY minute, id", (batch_id,)
    ).fetchall()
    data["readings"] = [reading_to_dict(r) for r in readings]
    return data


def order_to_dict(row: sqlite3.Row, evaluation: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    if evaluation is None:
        try:
            evaluation = json.loads(row["evaluation_json"] or "{}")
        except json.JSONDecodeError:
            evaluation = {}
    return {
        "order_no": row["order_no"],
        "plot": row["plot"],
        "minute_start": row["minute_start"],
        "minute_end": row["minute_end"],
        "threshold_pp": row["threshold_pp"],
        "status": row["status"],
        "status_label": STATUS_LABELS_CN.get(row["status"], row["status"]),
        "note": row["note"],
        "created_at": row["created_at"],
        "issued_at": row["issued_at"],
        "withdraw_marked_at": row["withdraw_marked_at"],
        "withdrawn_at": row["withdrawn_at"],
        "withdraw_reason": row["withdraw_reason"],
        "updated_at": row["updated_at"],
        "evaluation": evaluation,
    }


# ---------------------------------------------------------------------------
# 版号字典
# ---------------------------------------------------------------------------

def list_versions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM version_catalog ORDER BY created_at, version").fetchall()
    return [version_to_dict(r) for r in rows]


def upsert_version(conn: sqlite3.Connection, payload: VersionUpsert) -> dict[str, Any]:
    conn.execute(
        """
        INSERT INTO version_catalog(version, layer, label, note, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(version) DO UPDATE SET
            layer = excluded.layer,
            label = excluded.label,
            note = excluded.note
        """,
        (payload.version, payload.layer, payload.label, payload.note, now_str()),
    )
    row = conn.execute(
        "SELECT * FROM version_catalog WHERE version = ?", (payload.version,)
    ).fetchone()
    return version_to_dict(row)


def require_version(conn: sqlite3.Connection, version: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM version_catalog WHERE version = ?", (version,)
    ).fetchone()
    if row is None:
        raise ApiError(
            400,
            "unknown_version",
            f"版号 {version!r} 未登记土层语义；请先调用 POST /api/versions 登记 "
            f"（layer=surface 表层 或 root 根层），或使用内置 MSG-V1/MSG-V2。",
        )
    return row


# ---------------------------------------------------------------------------
# 批次导入
# ---------------------------------------------------------------------------

def _new_batch_id() -> str:
    return f"B-{uuid.uuid4().hex[:12].upper()}"


def create_batch(conn: sqlite3.Connection, payload: BatchCreate) -> dict[str, Any]:
    require_version(conn, payload.version)

    batch_id = payload.batch_id or _new_batch_id()

    # 重复检查必须在写锁内完成：两个并发导入同一批次号时，后到者要么
    # 等前一笔提交后看到冲突，要么在前一笔回滚后正常写入，不会双写。
    with immediate_transaction(conn, "导入批次"):
        exists = conn.execute(
            "SELECT 1 FROM batch WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if exists is not None:
            raise ApiError(
                409,
                "batch_exists",
                f"批次号 {batch_id} 已存在；如需重导请使用新批次号，或先删除旧批次。",
            )

        conn.execute(
            "INSERT INTO batch(batch_id, version, plot, note, created_at) VALUES (?,?,?,?,?)",
            (batch_id, payload.version, payload.plot, payload.note, now_str()),
        )
        conn.executemany(
            """
            INSERT INTO reading(batch_id, minute, low, high, ref, created_at)
            VALUES (?,?,?,?,?,?)
            """,
            [
                (
                    batch_id,
                    item.minute,
                    item.low_value,
                    item.high_value,
                    item.ref,
                    now_str(),
                )
                for item in payload.readings
            ],
        )

    return batch_to_detail(conn, batch_id)


def list_batches(
    conn: sqlite3.Connection,
    plot: Optional[str] = None,
    version: Optional[str] = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM batch WHERE 1=1"
    params: list[Any] = []
    if plot:
        sql += " AND plot = ?"
        params.append(plot.strip())
    if version:
        sql += " AND version = ?"
        params.append(version.strip())
    sql += " ORDER BY created_at DESC, batch_id"
    rows = conn.execute(sql, params).fetchall()
    return [batch_to_summary(conn, r) for r in rows]


# ---------------------------------------------------------------------------
# 复测单
# ---------------------------------------------------------------------------

def _new_order_no() -> str:
    return f"RC-{uuid.uuid4().hex[:12].upper()}"


def create_order(conn: sqlite3.Connection, payload: OrderCreate) -> dict[str, Any]:
    order_no = payload.order_no or _new_order_no()

    # 核算与落库都在写锁内：既避免并发重复单号，也让 issued/registered
    # 的判定基于本次事务提交时可见的读数快照。
    with immediate_transaction(conn, "登记复测单"):
        exists = conn.execute(
            "SELECT 1 FROM recheck_order WHERE order_no = ?", (order_no,)
        ).fetchone()
        if exists is not None:
            raise ApiError(409, "order_exists", f"复测单号 {order_no} 已存在")

        evaluation = evaluate_order(
            conn, payload.plot, payload.minute_start, payload.minute_end, payload.threshold_pp
        )
        status = "issued" if evaluation["passes"] else "registered"
        ts = now_str()

        conn.execute(
            """
            INSERT INTO recheck_order(
                order_no, plot, minute_start, minute_end, threshold_pp, status, note,
                evaluation_json, created_at, issued_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                order_no,
                payload.plot,
                payload.minute_start,
                payload.minute_end,
                payload.threshold_pp,
                status,
                payload.note,
                json.dumps(evaluation, ensure_ascii=False),
                ts,
                ts if status == "issued" else None,
                ts,
            ),
        )

    row = conn.execute("SELECT * FROM recheck_order WHERE order_no = ?", (order_no,)).fetchone()
    return order_to_dict(row, evaluation)


def list_orders(
    conn: sqlite3.Connection,
    plot: Optional[str] = None,
    status: Optional[str] = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM recheck_order WHERE 1=1"
    params: list[Any] = []
    if plot:
        sql += " AND plot = ?"
        params.append(plot.strip())
    if status:
        if status not in STATUS_LABELS_CN:
            raise ApiError(400, "invalid_status", f"未知状态 {status!r}")
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY created_at DESC, order_no"
    rows = conn.execute(sql, params).fetchall()
    return [order_to_dict(r) for r in rows]


def get_order_or_404(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM recheck_order WHERE order_no = ?", (order_no,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "order_not_found", f"复测单 {order_no} 不存在")
    return row


def get_order(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    return order_to_dict(get_order_or_404(conn, order_no))


def refresh_evaluation(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    """重新核算并持久化最新事实，但不改变任何状态（粘性撤回不受影响）。"""
    with immediate_transaction(conn, "重新核算"):
        row = get_order_or_404(conn, order_no)
        evaluation = evaluate_order(
            conn, row["plot"], row["minute_start"], row["minute_end"], row["threshold_pp"]
        )
        conn.execute(
            "UPDATE recheck_order SET evaluation_json = ?, updated_at = ? WHERE order_no = ?",
            (json.dumps(evaluation, ensure_ascii=False), now_str(), order_no),
        )
        row = get_order_or_404(conn, order_no)
    return order_to_dict(row, evaluation)


def issue_order(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    """显式登记下发：当前核算通过才把 ``registered`` 置为 ``issued``。

    * 整段逻辑在 ``BEGIN IMMEDIATE`` 写锁内执行：拿到写锁后才读取单据
      **最新**状态并重核。更正先提交时，本请求会看到 ``withdraw_required``
      （或单据已撤回），不会被更正前读到的快照把状态改回 ``issued``；
      反之本请求先提交，随后的更正会基于最新状态重新判定。
    * 已是 ``issued``：幂等返回；
    * ``withdraw_required`` 是粘性标记，读数恢复也不能由此自动/手动复活，
      返回 409 并附带当前核算结果；
    * ``withdrawn`` 为终态，不改写撤回时间与原因。
    """
    error: Optional[ApiError] = None
    result: dict[str, Any] | None = None

    with immediate_transaction(conn, "登记下发"):
        row = get_order_or_404(conn, order_no)
        evaluation = evaluate_order(
            conn, row["plot"], row["minute_start"], row["minute_end"], row["threshold_pp"]
        )
        eval_json = json.dumps(evaluation, ensure_ascii=False)
        ts = now_str()
        status = row["status"]

        if status == "withdraw_required":
            conn.execute(
                "UPDATE recheck_order SET evaluation_json = ?, updated_at = ? WHERE order_no = ?",
                (eval_json, ts, order_no),
            )
            error = ApiError(
                409,
                "withdraw_required_sticky",
                "该复测单已标记须撤回；即使读数恢复也不会自动恢复下发，请按撤回流程处理或新开复测单。",
                extra={"order": order_to_dict(row, evaluation)},
            )
        elif status == "withdrawn":
            error = ApiError(
                409,
                "order_withdrawn",
                "该复测单已撤回，不能再次下发",
                extra={"order": order_to_dict(row, evaluation)},
            )
        elif status == "issued":
            conn.execute(
                "UPDATE recheck_order SET evaluation_json = ?, updated_at = ? WHERE order_no = ?",
                (eval_json, ts, order_no),
            )
            result = order_to_dict(get_order_or_404(conn, order_no), evaluation)
        elif not evaluation["passes"]:
            conn.execute(
                "UPDATE recheck_order SET evaluation_json = ?, updated_at = ? WHERE order_no = ?",
                (eval_json, ts, order_no),
            )
            error = ApiError(
                409,
                "not_issuable",
                "当前数据不满足下发条件：每分钟需两层相容报数，且表层减根层最小值严格超过阈值。",
                extra={"order": order_to_dict(row, evaluation)},
            )
        else:
            conn.execute(
                "UPDATE recheck_order SET status='issued', issued_at=COALESCE(issued_at, ?), "
                "evaluation_json=?, updated_at=? WHERE order_no=?",
                (ts, eval_json, ts, order_no),
            )
            result = order_to_dict(get_order_or_404(conn, order_no), evaluation)

    if error is not None:
        raise error
    assert result is not None
    return result


def withdraw_order(conn: sqlite3.Connection, order_no: str, reason: str) -> dict[str, Any]:
    """人工确认撤回：``issued`` / ``withdraw_required`` → ``withdrawn``。

    写入在 ``BEGIN IMMEDIATE`` 写锁内完成，并在锁内重新读取状态：

    * 两个并发撤回只有一个能先写入；后到者在锁内看到 ``withdrawn``，
      返回 409 ``already_withdrawn``，因此 ``withdrawn_at`` /
      ``withdraw_reason`` 始终保留**首次成功撤回**的记录；
    * 更正先提交、单据已变为 ``withdraw_required`` 时仍可正常撤回；
      撤回先提交时，随后的更正会看到 ``withdrawn`` 并只记录“原已撤回”。
    """
    with immediate_transaction(conn, "撤回"):
        row = get_order_or_404(conn, order_no)
        if row["status"] == "withdrawn":
            raise ApiError(
                409,
                "already_withdrawn",
                f"复测单 {order_no} 已撤回",
                extra={"order": order_to_dict(row)},
            )
        if row["status"] not in ("withdraw_required", "issued"):
            raise ApiError(
                409,
                "invalid_transition",
                f"当前状态 {row['status']}（{STATUS_LABELS_CN[row['status']]}）不允许执行撤回",
            )
        ts = now_str()
        cursor = conn.execute(
            "UPDATE recheck_order SET status='withdrawn', withdrawn_at=?, withdraw_reason=?, "
            "updated_at=? WHERE order_no=? AND status IN ('withdraw_required','issued')",
            (ts, reason or "人工确认撤回", ts, order_no),
        )
        if cursor.rowcount != 1:
            # 锁内重读后理论上不会发生；防御性兜底，绝不覆盖已撤回记录。
            raise ApiError(409, "already_withdrawn", f"复测单 {order_no} 已撤回")
        row = get_order_or_404(conn, order_no)
    return order_to_dict(row)
