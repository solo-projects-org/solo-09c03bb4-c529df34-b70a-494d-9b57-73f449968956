"""闭区间运算与“表层减根层”差值核算。

所有报数含水率都表示为闭区间 ``[low, high]``（单位：百分点）。

规则（与需求逐条对应）：

* 同一采样分钟、同一层的多份报数取**交集**：
  ``intersect([a,b], [c,d], ...) = [max(low), min(high)]``；
  若 ``max(low) > min(high)``，交集为空，说明各报数不相容。
* 表层区间 ``S=[s_lo, s_hi]``、根层区间 ``R=[r_lo, r_hi]``，
  差值 ``S - R`` 仍是闭区间 ``[s_lo - r_hi, s_hi - r_lo]``。
  其中**最小可能差值**为 ``s_lo - r_hi``，也就是“表层减根层的最小值”
  在该分钟的保守取值。
* 一张复测单要求单内每分钟都满足条件，因此跨分钟取
  ``min_m(s_lo_m - r_hi_m)``，并要求它**严格大于**阈值
  （“超过”不含等于，起止分钟均计入）。
"""

from __future__ import annotations

from typing import Iterable, Optional, Sequence, Tuple

Interval = Tuple[float, float]


def intersect_intervals(intervals: Iterable[Sequence[float]]) -> Optional[Interval]:
    """返回多个闭区间的交集；无交集（不相容）时返回 ``None``。

    空输入返回 ``None``（没有报数不等于存在一个区间）。
    """
    lows: list[float] = []
    highs: list[float] = []
    for item in intervals:
        low, high = float(item[0]), float(item[1])
        if low > high:
            # 规范化前不应出现；防御性处理。
            low, high = high, low
        lows.append(low)
        highs.append(high)
    if not lows:
        return None
    lo = max(lows)
    hi = min(highs)
    if lo > hi:
        return None
    return (lo, hi)


def difference_interval(surface: Interval, root: Interval) -> Interval:
    """闭区间减法：``S - R = [S.lo - R.hi, S.hi - R.lo]``。"""
    return (surface[0] - root[1], surface[1] - root[0])


def min_gap_at_minute(surface: Interval, root: Interval) -> float:
    """该分钟“表层减根层”的最小可能值（保守下界）。"""
    return surface[0] - root[1]


def fmt_interval(interval: Optional[Interval]) -> Optional[list[float]]:
    """把区间转成 JSON 友好的 ``[low, high]``（去掉浮点噪声由序列化层处理）。"""
    if interval is None:
        return None
    return [_round(interval[0]), _round(interval[1])]


def _round(value: float, digits: int = 6) -> float:
    """四舍五入到 6 位小数，避免 0.1+0.2 类噪声进入响应与断言。"""
    rounded = round(float(value), digits)
    # 去掉 -0.0
    return 0.0 if rounded == 0 else rounded
