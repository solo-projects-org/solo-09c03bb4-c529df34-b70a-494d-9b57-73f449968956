"""墒情复测单服务：全局配置。

数据库路径可由环境变量 ``SOIL_DB_PATH`` 覆盖，便于容器化部署与自测
（自测会指向临时 SQLite 文件）。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 单次复测单允许的最大采样分钟跨度，防止误填超大区间拖垮逐分钟核算。
MAX_ORDER_SPAN_MINUTES = 10_000

#: 含水率物理上界（百分点）。
MOISTURE_MAX_PP = 100.0


def db_path() -> Path:
    """返回当前应使用的 SQLite 文件路径（每次调用都读取环境变量）。"""
    raw = os.environ.get("SOIL_DB_PATH", "").strip()
    if raw:
        return Path(raw)
    return PROJECT_ROOT / "data" / "soil.db"


def server_host() -> str:
    return os.environ.get("SOIL_HOST", "0.0.0.0")


def server_port() -> int:
    try:
        return int(os.environ.get("SOIL_PORT", "8000"))
    except ValueError:
        return 8000
