"""批次版号更正：原子重核受影响复测单并标记“须撤回”。

事务边界（需求：更正与撤回标记一起生效，写入失败保留原状态）::

    BEGIN IMMEDIATE
      UPDATE batch SET version = :new
      对每张涉及该批读数的复测单：
        用更正后的映射重新核算
        若原状态为 issued 且不再满足条件 -> withdraw_required
        记录失去依据的分钟与原因
      写 correction_event / correction_impact
    COMMIT

任何一步异常都 ROLLBACK，批次版号与所有复测单状态保持更正前原样。
WAL 模式下，事务未提交期间其他连接仍可查询到上一个已提交版本的单子。

环境变量钩子（仅自测使用，默认关闭）：

* ``SOIL_CORRECT_HOLD_MS``：在版本更新后、提交前睡眠指定毫秒，
  用于验证“更正期间仍能查单”；
* ``SOIL_CORRECT_FAIL_AFTER_UPDATE=1``：版本更新后主动抛错，
  用于验证写入失败回滚、原状态保留。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any

from .db import now_str
from .errors import ApiError
from .evaluation import evaluate_order, lost_basis_minutes
from .services import STATUS_LABELS_CN, require_version

#: 各状态迁移在更正影响报告中的动作码。
ACTION_MARK_WITHDRAW = "mark_withdraw_required"
ACTION_ALREADY_WITHDRAW = "already_withdraw_required"
ACTION_REMAINS_ISSUED = "remains_issued"
ACTION_BECOMES_ISSUABLE = "becomes_issuable"
ACTION_REMAINS_NOT_ISSUABLE = "remains_not_issuable"
ACTION_WITHDRAWN_UNTOUCHED = "withdrawn_untouched"
ACTION_VERSION_UNCHANGED = "version_unchanged"


def _affected_orders(conn: sqlite3.Connection, plot: str, batch_id: str) -> list[sqlite3.Row]:
    """找出地块相同、且分钟闭区间与该批至少一份读数相交的复测单。"""
    return conn.execute(
        """
        SELECT o.*
        FROM recheck_order AS o
        WHERE o.plot = ?
          AND EXISTS (
              SELECT 1 FROM reading AS r
              WHERE r.batch_id = ?
                AND r.minute BETWEEN o.minute_start AND o.minute_end
          )
        ORDER BY o.order_no
        """,
        (plot, batch_id),
    ).fetchall()


def _impact_dict(
    order_row: sqlite3.Row,
    previous_status: str,
    new_status: str,
    action: str,
    evaluation: dict[str, Any],
    lost_minutes: list[int],
) -> dict[str, Any]:
    return {
        "order_no": order_row["order_no"],
        "plot": order_row["plot"],
        "minute_start": order_row["minute_start"],
        "minute_end": order_row["minute_end"],
        "threshold_pp": order_row["threshold_pp"],
        "previous_status": previous_status,
        "previous_status_label": STATUS_LABELS_CN.get(previous_status, previous_status),
        "new_status": new_status,
        "new_status_label": STATUS_LABELS_CN.get(new_status, new_status),
        "action": action,
        "still_satisfies": bool(evaluation["passes"]),
        "lost_basis_minutes": lost_minutes,
        "reasons": evaluation["reasons"],
        "evaluation": evaluation,
    }


def correct_batch_version(
    conn: sqlite3.Connection,
    batch_id: str,
    new_version: str,
    reason: str = "",
) -> dict[str, Any]:
    batch = conn.execute(
        "SELECT * FROM batch WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise ApiError(404, "batch_not_found", f"批次 {batch_id} 不存在")

    old_version = batch["version"]
    # 目标版号必须已登记土层语义；在开启事务前校验，避免无谓写事务。
    require_version(conn, new_version)

    orders = _affected_orders(conn, batch["plot"], batch_id)

    # 更正前的核算（此时库里仍是旧版号 -> 旧土层映射）。
    old_evaluations = {
        row["order_no"]: evaluate_order(
            conn, row["plot"], row["minute_start"], row["minute_end"], row["threshold_pp"]
        )
        for row in orders
    }

    # 版号未变化：不产生更正事件、不改任何状态，仅回显重核结果。
    if old_version == new_version:
        impacts = []
        for row in orders:
            eval_now = old_evaluations[row["order_no"]]
            impacts.append(
                _impact_dict(
                    row, row["status"], row["status"], ACTION_VERSION_UNCHANGED, eval_now, []
                )
            )
        return _build_report(
            correction_id=None,
            batch_id=batch_id,
            old_version=old_version,
            new_version=new_version,
            reason=reason,
            changed=False,
            impacts=impacts,
        )

    conn.execute("BEGIN IMMEDIATE")
    event_id: int | None = None
    try:
        conn.execute(
            "UPDATE batch SET version = ? WHERE batch_id = ?", (new_version, batch_id)
        )

        hold_ms = os.getenv("SOIL_CORRECT_HOLD_MS", "").strip()
        if hold_ms:
            time.sleep(max(0.0, min(30.0, float(hold_ms) / 1000.0)))

        if os.getenv("SOIL_CORRECT_FAIL_AFTER_UPDATE", "").strip() == "1":
            raise RuntimeError("injected failure: 版本更新后模拟写入失败")

        impacts: list[dict[str, Any]] = []
        summary_counts: dict[str, int] = {}
        newly_marked: list[str] = []

        for row in orders:
            order_no = row["order_no"]
            previous_status = row["status"]
            # 同一连接内可以读到本事务刚更新的版号映射。
            new_eval = evaluate_order(
                conn, row["plot"], row["minute_start"], row["minute_end"], row["threshold_pp"]
            )
            lost_minutes = lost_basis_minutes(old_evaluations[order_no], new_eval)
            passes = bool(new_eval["passes"])

            new_status = previous_status
            if previous_status == "issued" and not passes:
                new_status = "withdraw_required"
                action = ACTION_MARK_WITHDRAW
                newly_marked.append(order_no)
                conn.execute(
                    """
                    UPDATE recheck_order
                       SET status = 'withdraw_required',
                           withdraw_marked_at = COALESCE(withdraw_marked_at, ?),
                           evaluation_json = ?,
                           updated_at = ?
                     WHERE order_no = ?
                    """,
                    (now_str(), json.dumps(new_eval, ensure_ascii=False), now_str(), order_no),
                )
            elif previous_status == "withdraw_required":
                # 粘性：已经须撤回的单子不因为本次重核恢复而回到 issued。
                action = ACTION_ALREADY_WITHDRAW
                conn.execute(
                    "UPDATE recheck_order SET evaluation_json = ?, updated_at = ? WHERE order_no = ?",
                    (json.dumps(new_eval, ensure_ascii=False), now_str(), order_no),
                )
            elif previous_status == "registered":
                action = ACTION_BECOMES_ISSUABLE if passes else ACTION_REMAINS_NOT_ISSUABLE
                conn.execute(
                    "UPDATE recheck_order SET evaluation_json = ?, updated_at = ? WHERE order_no = ?",
                    (json.dumps(new_eval, ensure_ascii=False), now_str(), order_no),
                )
            elif previous_status == "withdrawn":
                action = ACTION_WITHDRAWN_UNTOUCHED
            else:  # issued 且仍满足
                action = ACTION_REMAINS_ISSUED
                conn.execute(
                    "UPDATE recheck_order SET evaluation_json = ?, updated_at = ? WHERE order_no = ?",
                    (json.dumps(new_eval, ensure_ascii=False), now_str(), order_no),
                )

            summary_counts[action] = summary_counts.get(action, 0) + 1
            impacts.append(
                _impact_dict(row, previous_status, new_status, action, new_eval, lost_minutes)
            )

        summary = {
            "affected_orders": len(impacts),
            "newly_marked_withdraw_required": len(newly_marked),
            **summary_counts,
        }
        cursor = conn.execute(
            """
            INSERT INTO correction_event(batch_id, old_version, new_version, reason, changed,
                                         summary_json, created_at)
            VALUES (?,?,?,?,1,?,?)
            """,
            (
                batch_id,
                old_version,
                new_version,
                reason,
                json.dumps(summary, ensure_ascii=False),
                now_str(),
            ),
        )
        event_id = int(cursor.lastrowid)
        for imp in impacts:
            conn.execute(
                """
                INSERT INTO correction_impact(
                    event_id, order_no, previous_status, new_status, action,
                    still_satisfies, lost_minutes_json, reasons_json, evaluation_json
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    event_id,
                    imp["order_no"],
                    imp["previous_status"],
                    imp["new_status"],
                    imp["action"],
                    1 if imp["still_satisfies"] else 0,
                    json.dumps(imp["lost_basis_minutes"]),
                    json.dumps(imp["reasons"], ensure_ascii=False),
                    json.dumps(imp["evaluation"], ensure_ascii=False),
                ),
            )

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    report = _build_report(
        correction_id=event_id,
        batch_id=batch_id,
        old_version=old_version,
        new_version=new_version,
        reason=reason,
        changed=True,
        impacts=impacts,
    )
    report["committed"] = True
    return report


def _build_report(
    *,
    correction_id: int | None,
    batch_id: str,
    old_version: str,
    new_version: str,
    reason: str,
    changed: bool,
    impacts: list[dict[str, Any]],
) -> dict[str, Any]:
    unsatisfied = [
        {
            "order_no": imp["order_no"],
            "previous_status": imp["previous_status"],
            "new_status": imp["new_status"],
            "lost_basis_minutes": imp["lost_basis_minutes"],
            "reasons": imp["reasons"],
        }
        for imp in impacts
        if not imp["still_satisfies"]
    ]
    newly_marked = [
        imp["order_no"] for imp in impacts if imp["action"] == ACTION_MARK_WITHDRAW
    ]
    return {
        "correction_id": correction_id,
        "batch_id": batch_id,
        "old_version": old_version,
        "new_version": new_version,
        "reason": reason,
        "changed": changed,
        "committed": True,
        "summary": {
            "affected_orders": len(impacts),
            "newly_marked_withdraw_required": len(newly_marked),
        },
        "withdraw_required_orders": newly_marked,
        "unsatisfied_orders": unsatisfied,
        "orders": impacts,
    }


def list_corrections(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    events = conn.execute(
        "SELECT * FROM correction_event ORDER BY id DESC"
    ).fetchall()
    result = []
    for ev in events:
        impact_count = conn.execute(
            "SELECT COUNT(*) AS c FROM correction_impact WHERE event_id = ?", (ev["id"],)
        ).fetchone()["c"]
        result.append(
            {
                "correction_id": ev["id"],
                "batch_id": ev["batch_id"],
                "old_version": ev["old_version"],
                "new_version": ev["new_version"],
                "reason": ev["reason"],
                "changed": bool(ev["changed"]),
                "impact_order_count": impact_count,
                "summary": json.loads(ev["summary_json"] or "{}"),
                "created_at": ev["created_at"],
            }
        )
    return result


def get_correction(conn: sqlite3.Connection, correction_id: int) -> dict[str, Any]:
    ev = conn.execute(
        "SELECT * FROM correction_event WHERE id = ?", (correction_id,)
    ).fetchone()
    if ev is None:
        raise ApiError(404, "correction_not_found", f"更正记录 {correction_id} 不存在")
    impacts_rows = conn.execute(
        "SELECT * FROM correction_impact WHERE event_id = ? ORDER BY id", (correction_id,)
    ).fetchall()
    orders = []
    for row in impacts_rows:
        orders.append(
            {
                "order_no": row["order_no"],
                "previous_status": row["previous_status"],
                "new_status": row["new_status"],
                "action": row["action"],
                "still_satisfies": bool(row["still_satisfies"]),
                "lost_basis_minutes": json.loads(row["lost_minutes_json"] or "[]"),
                "reasons": json.loads(row["reasons_json"] or "[]"),
                "evaluation": json.loads(row["evaluation_json"] or "{}"),
            }
        )
    return {
        "correction_id": ev["id"],
        "batch_id": ev["batch_id"],
        "old_version": ev["old_version"],
        "new_version": ev["new_version"],
        "reason": ev["reason"],
        "changed": bool(ev["changed"]),
        "summary": json.loads(ev["summary_json"] or "{}"),
        "created_at": ev["created_at"],
        "withdraw_required_orders": [
            o["order_no"] for o in orders if o["action"] == ACTION_MARK_WITHDRAW
        ],
        "orders": orders,
    }
