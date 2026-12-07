"""复测单核算引擎。

输入一张复测单的（地块、闭区间分钟范围、百分点阈值）与 SQLite 连接，
输出逐分钟的两层报数交集、差值与最终是否满足“可登记为已下发”。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from .intervals import difference_interval, intersect_intervals, min_gap_at_minute
from .schemas import LAYER_LABELS_CN

EVAL_RULE = (
    "同分钟同层多份报数取闭区间交集（交集为空即不相容）；"
    "每分钟差值的最小可能值=表层交集下界-根层交集上界；"
    "单内全部分钟（起止计入）两层均相容，且跨分钟该最小值严格大于阈值。"
)


def _layer_eval(layer: str, reports: list[sqlite3.Row]) -> dict[str, Any]:
    items = [
        {
            "batch_id": r["batch_id"],
            "version": r["version"],
            "low": round(float(r["low"]), 6),
            "high": round(float(r["high"]), 6),
            "ref": r["ref"] or "",
        }
        for r in reports
    ]
    intersection = intersect_intervals((float(r["low"]), float(r["high"])) for r in reports)
    compatible = intersection is not None
    return {
        "layer": layer,
        "layer_label": LAYER_LABELS_CN[layer],
        "present": len(reports) > 0,
        "compatible": compatible,
        "intersection": (
            [round(intersection[0], 6), round(intersection[1], 6)] if intersection else None
        ),
        "report_count": len(reports),
        "reports": items,
    }


def evaluate_order(
    conn: sqlite3.Connection,
    plot: str,
    minute_start: int,
    minute_end: int,
    threshold_pp: float,
) -> dict[str, Any]:
    """核算一张复测单的当前事实。不写库、不改状态。"""
    rows = conn.execute(
        """
        SELECT r.minute AS minute, r.low AS low, r.high AS high, r.ref AS ref,
               b.batch_id AS batch_id, b.version AS version, vc.layer AS layer
        FROM reading AS r
        JOIN batch AS b ON b.batch_id = r.batch_id
        JOIN version_catalog AS vc ON vc.version = b.version
        WHERE b.plot = ? AND r.minute BETWEEN ? AND ?
        ORDER BY r.minute, r.id
        """,
        (plot, minute_start, minute_end),
    ).fetchall()

    grouped: dict[tuple[int, str], list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault((int(row["minute"]), row["layer"]), []).append(row)

    minutes_out: list[dict[str, Any]] = []
    reasons: list[dict[str, Any]] = []
    min_gap_lower: Optional[float] = None
    min_gap_minute: Optional[int] = None

    for minute in range(minute_start, minute_end + 1):
        surface = _layer_eval("surface", grouped.get((minute, "surface"), []))
        root = _layer_eval("root", grouped.get((minute, "root"), []))

        for layer_eval in (surface, root):
            if not layer_eval["present"]:
                reasons.append(
                    {
                        "code": "missing_layer",
                        "minute": minute,
                        "layer": layer_eval["layer"],
                        "message": f"第 {minute} 分钟缺少{layer_eval['layer_label']}报数",
                    }
                )
            elif not layer_eval["compatible"]:
                reasons.append(
                    {
                        "code": "empty_intersection",
                        "minute": minute,
                        "layer": layer_eval["layer"],
                        "message": f"第 {minute} 分钟{layer_eval['layer_label']}多份报数交集为空，报数不相容",
                    }
                )

        coverage_ok = bool(surface["compatible"] and root["compatible"])
        gap_interval = None
        gap_lower = None
        gap_upper = None
        gap_exceeds: Optional[bool] = None

        if coverage_ok:
            s_interval = (surface["intersection"][0], surface["intersection"][1])
            r_interval = (root["intersection"][0], root["intersection"][1])
            gap = difference_interval(s_interval, r_interval)
            gap_lower = min_gap_at_minute(s_interval, r_interval)
            gap_upper = gap[1]
            gap_interval = [round(gap[0], 6), round(gap[1], 6)]
            gap_exceeds = gap_lower > threshold_pp
            if min_gap_lower is None or gap_lower < min_gap_lower:
                min_gap_lower = gap_lower
                min_gap_minute = minute
            if not gap_exceeds:
                reasons.append(
                    {
                        "code": "gap_not_exceed_threshold",
                        "minute": minute,
                        "gap_lower": round(gap_lower, 6),
                        "threshold_pp": threshold_pp,
                        "message": (
                            f"第 {minute} 分钟表层减根层最小差值 {round(gap_lower, 6)} "
                            f"未严格超过阈值 {threshold_pp}"
                        ),
                    }
                )

        minutes_out.append(
            {
                "minute": minute,
                "surface": surface,
                "root": root,
                "coverage_ok": coverage_ok,
                "gap_interval": gap_interval,
                "gap_lower": round(gap_lower, 6) if gap_lower is not None else None,
                "gap_upper": round(gap_upper, 6) if gap_upper is not None else None,
                "gap_exceeds_threshold": gap_exceeds,
            }
        )

    coverage_complete = all(item["coverage_ok"] for item in minutes_out)
    gap_ok = all(
        item["gap_exceeds_threshold"] is True for item in minutes_out
    ) and min_gap_lower is not None
    passes = not reasons

    return {
        "plot": plot,
        "minute_start": minute_start,
        "minute_end": minute_end,
        "threshold_pp": threshold_pp,
        "start_inclusive": True,
        "end_inclusive": True,
        "rule": EVAL_RULE,
        "passes": passes,
        "coverage_complete": coverage_complete,
        "gap_ok": gap_ok,
        "reasons": reasons,
        "min_gap_lower": round(min_gap_lower, 6) if min_gap_lower is not None else None,
        "min_gap_minute": min_gap_minute,
        "minutes": minutes_out,
    }


def coverage_by_minute(evaluation: dict[str, Any]) -> dict[int, bool]:
    """提取某次核算中每分钟的双层覆盖是否完整。"""
    return {item["minute"]: bool(item["coverage_ok"]) for item in evaluation.get("minutes", [])}


def lost_basis_minutes(old_eval: dict[str, Any], new_eval: dict[str, Any]) -> list[int]:
    """版本更正前后对比：原本双层有据、更正后失去完整依据的分钟。"""
    old_cov = coverage_by_minute(old_eval)
    new_cov = coverage_by_minute(new_eval)
    return sorted(m for m, ok in old_cov.items() if ok and not new_cov.get(m, False))
