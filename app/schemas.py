"""API 请求/响应的数据模型与入参归一化。"""

from __future__ import annotations

import math
from typing import Any, Optional

from pydantic import BaseModel, Field, model_validator

from .config import MAX_ORDER_SPAN_MINUTES, MOISTURE_MAX_PP

LAYER_ALIASES = {
    "surface": "surface",
    "表层": "surface",
    "表层含水率": "surface",
    "top": "surface",
    "upper": "surface",
    "s": "surface",
    "root": "root",
    "根层": "root",
    "根层含水率": "root",
    "deep": "root",
    "lower": "root",
    "r": "root",
}

STATUS_LABELS_CN = {
    "registered": "已登记（未下发）",
    "issued": "已下发",
    "withdraw_required": "须撤回",
    "withdrawn": "已撤回",
}

LAYER_LABELS_CN = {"surface": "表层", "root": "根层"}


def normalize_layer(raw: str) -> str:
    key = str(raw).strip().lower()
    if key in LAYER_ALIASES:
        return LAYER_ALIASES[key]
    # 中文别名经过 lower() 不受影响，再直接查一次原串。
    if str(raw).strip() in LAYER_ALIASES:
        return LAYER_ALIASES[str(raw).strip()]
    raise ValueError(f"未知土层标识 {raw!r}，应为 surface/表层 或 root/根层")


def _as_float(value: Any, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是数字，收到 {value!r}") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} 必须是有限数字")
    return result


class ReadingIn(BaseModel):
    """单份报文报数。

    含水率闭区间支持多种写法，归一化为 ``low/high``：

    * ``{"minute": 1, "moisture": 20.5}`` —— 单点，退化为闭区间 [20.5, 20.5]；
    * ``{"minute": 1, "moisture_low": 18, "moisture_high": 22}``；
    * ``{"minute": 1, "low": 18, "high": 22}``；
    * ``{"minute": 1, "moisture_range": [18, 22]}``
      （也接受 ``interval`` / ``range`` / ``moisture_interval``）。
    """

    minute: int = Field(..., ge=0, description="采样分钟（整数坐标，起止均为闭区间）")
    moisture: Optional[Any] = Field(default=None, description="单点含水率（百分点）")
    moisture_low: Optional[Any] = None
    moisture_high: Optional[Any] = None
    low: Optional[Any] = None
    high: Optional[Any] = None
    moisture_range: Optional[Any] = None
    moisture_interval: Optional[Any] = None
    interval: Optional[Any] = None
    range: Optional[Any] = None
    ref: str = Field(default="", max_length=128, description="可选报文编号/溯源引用")
    msg_id: Optional[str] = Field(default=None, max_length=128)

    low_value: float = Field(default=0.0, exclude=True)
    high_value: float = Field(default=0.0, exclude=True)

    @model_validator(mode="after")
    def _normalize_interval(self) -> "ReadingIn":
        pair: Optional[tuple[float, float]] = None

        # 1) 显式上下界字段。
        lo_raw = self.moisture_low if self.moisture_low is not None else self.low
        hi_raw = self.moisture_high if self.moisture_high is not None else self.high
        if lo_raw is not None or hi_raw is not None:
            if lo_raw is None or hi_raw is None:
                raise ValueError("含水率闭区间必须同时提供下界和上界")
            pair = (_as_float(lo_raw, "moisture_low/low"), _as_float(hi_raw, "moisture_high/high"))

        # 2) 区间数组/对象字段。
        if pair is None:
            for name in ("moisture_range", "moisture_interval", "interval", "range"):
                raw = getattr(self, name)
                if raw is None:
                    continue
                pair = _parse_pair(raw, name)
                break

        # 3) 单点 moisture。
        if pair is None and self.moisture is not None:
            value = _as_float(self.moisture, "moisture")
            pair = (value, value)

        if pair is None:
            raise ValueError("每份报数必须提供 moisture 或含水率闭区间（low/high 或 range）")

        low, high = pair
        if low > high:
            raise ValueError(f"含水率闭区间下界 {low} 不能大于上界 {high}")
        if low < 0 or high > MOISTURE_MAX_PP:
            raise ValueError(
                f"含水率需在 0~{MOISTURE_MAX_PP:g} 个百分点之间，收到区间 [{low}, {high}]"
            )

        object.__setattr__(self, "low_value", low)
        object.__setattr__(self, "high_value", high)
        if self.msg_id and not self.ref:
            object.__setattr__(self, "ref", self.msg_id)
        return self


def _parse_pair(raw: Any, field: str) -> tuple[float, float]:
    if isinstance(raw, dict):
        lo = raw.get("low", raw.get("min", raw.get("lo_")))
        hi = raw.get("high", raw.get("max", raw.get("hi_")))
        if lo is None or hi is None:
            raise ValueError(f"{field} 作为对象时需包含 low/min 与 high/max")
        return (_as_float(lo, f"{field}.low"), _as_float(hi, f"{field}.high"))
    if isinstance(raw, (list, tuple)):
        if len(raw) != 2:
            raise ValueError(f"{field} 必须是长度为 2 的闭区间 [low, high]")
        return (_as_float(raw[0], f"{field}[0]"), _as_float(raw[1], f"{field}[1]"))
    raise ValueError(f"{field} 必须是 [low, high] 数组或 {{low, high}} 对象")


class BatchCreate(BaseModel):
    batch_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
    version: str = Field(..., min_length=1, max_length=64, description="批次版号（决定 moisture 指称层）")
    plot: str = Field(..., min_length=1, max_length=64, description="地块编号")
    note: str = Field(default="", max_length=500)
    readings: list[ReadingIn] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _strip(self) -> "BatchCreate":
        object.__setattr__(self, "version", self.version.strip())
        object.__setattr__(self, "plot", self.plot.strip())
        if self.batch_id is not None:
            object.__setattr__(self, "batch_id", self.batch_id.strip())
        return self


class VersionUpsert(BaseModel):
    version: str = Field(..., min_length=1, max_length=64)
    layer: str = Field(..., description="该版号 moisture 指称：surface/表层 或 root/根层")
    label: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _normalize(self) -> "VersionUpsert":
        object.__setattr__(self, "version", self.version.strip())
        object.__setattr__(self, "layer", normalize_layer(self.layer))
        return self


class VersionCorrection(BaseModel):
    version: str = Field(..., min_length=1, max_length=64, description="更正后的版号")
    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _strip(self) -> "VersionCorrection":
        object.__setattr__(self, "version", self.version.strip())
        return self


class OrderCreate(BaseModel):
    order_no: Optional[str] = Field(default=None, min_length=1, max_length=64)
    plot: str = Field(..., min_length=1, max_length=64)
    minute_start: int = Field(..., ge=0, description="起始采样分钟（计入）")
    minute_end: int = Field(..., ge=0, description="结束采样分钟（计入）")
    threshold_pp: float = Field(..., ge=0, description="百分点阈值；差值须严格超过它")
    note: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _check_span(self) -> "OrderCreate":
        object.__setattr__(self, "plot", self.plot.strip())
        if self.minute_start > self.minute_end:
            raise ValueError("minute_start 不能大于 minute_end（起止均为闭区间）")
        if self.minute_end - self.minute_start > MAX_ORDER_SPAN_MINUTES:
            raise ValueError(
                f"复测分钟跨度不能超过 {MAX_ORDER_SPAN_MINUTES} 分钟，"
                f"当前为 {self.minute_end - self.minute_start}"
            )
        if not math.isfinite(self.threshold_pp):
            raise ValueError("threshold_pp 必须是有限数字")
        return self


class WithdrawRequest(BaseModel):
    reason: str = Field(default="", max_length=500)
