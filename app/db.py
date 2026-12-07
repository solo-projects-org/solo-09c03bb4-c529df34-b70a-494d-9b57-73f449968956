"""SQLite 连接、建表与内置版号字典种子。

并发策略：

* 每个请求/服务流程使用独立连接；
* 开启 WAL，更正事务（写）与查单（读）可以并发，读不会被写阻塞；
* ``busy_timeout`` 让写锁冲突短暂等待而不是立刻报错；
* 更正流程使用 ``isolation_level=None`` 的连接并显式
  ``BEGIN IMMEDIATE / COMMIT / ROLLBACK``，保证“改版号 + 撤回标记”
  在同一个事务里一起生效或一起回滚。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import db_path


def now_str() -> str:
    """与 SQLite ``datetime('now','localtime')`` 一致格式的本地时间戳。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

#: 换探头这一业务事实对应的两个初始版号。
#: 版号 -> moisture 报文字段实际指称的土层。
SEED_VERSIONS: list[dict[str, str]] = [
    {
        "version": "MSG-V1",
        "layer": "surface",
        "label": "换探头前·表层含水率",
        "note": "旧探头报文版号：moisture 指表层（0-10cm）含水率。",
    },
    {
        "version": "MSG-V2",
        "layer": "root",
        "label": "换探头后·根层含水率",
        "note": "新探头报文版号：换探头后 moisture 改指根层（0-50cm）含水率。",
    },
]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS version_catalog (
    version    TEXT PRIMARY KEY,
    layer      TEXT NOT NULL CHECK (layer IN ('surface','root')),
    label      TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS batch (
    batch_id   TEXT PRIMARY KEY,
    version    TEXT NOT NULL REFERENCES version_catalog(version),
    plot       TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_batch_plot   ON batch(plot);
CREATE INDEX IF NOT EXISTS idx_batch_version ON batch(version);

-- 一条 reading 对应一份历史报文报数；含水率以闭区间 [low, high] 存储。
CREATE TABLE IF NOT EXISTS reading (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   TEXT NOT NULL REFERENCES batch(batch_id) ON DELETE CASCADE,
    minute     INTEGER NOT NULL,
    low        REAL NOT NULL,
    high       REAL NOT NULL,
    ref        TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    CHECK (low <= high)
);
CREATE INDEX IF NOT EXISTS idx_reading_batch_minute ON reading(batch_id, minute);
CREATE INDEX IF NOT EXISTS idx_reading_minute        ON reading(minute);

CREATE TABLE IF NOT EXISTS recheck_order (
    order_no           TEXT PRIMARY KEY,
    plot               TEXT NOT NULL,
    minute_start       INTEGER NOT NULL,
    minute_end         INTEGER NOT NULL,
    threshold_pp       REAL NOT NULL,
    status             TEXT NOT NULL
                       CHECK (status IN ('registered','issued','withdraw_required','withdrawn')),
    note               TEXT NOT NULL DEFAULT '',
    evaluation_json    TEXT NOT NULL DEFAULT '{}',
    created_at         TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    issued_at          TEXT,
    withdraw_marked_at TEXT,
    withdrawn_at       TEXT,
    withdraw_reason    TEXT NOT NULL DEFAULT '',
    updated_at         TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    CHECK (minute_start <= minute_end),
    CHECK (threshold_pp >= 0)
);
CREATE INDEX IF NOT EXISTS idx_order_plot  ON recheck_order(plot);
CREATE INDEX IF NOT EXISTS idx_order_status ON recheck_order(status);

-- 版号更正事件及其对每张复测单的影响（审计与“列出单号/失据分钟”）。
CREATE TABLE IF NOT EXISTS correction_event (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     TEXT NOT NULL,
    old_version  TEXT NOT NULL,
    new_version  TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    changed      INTEGER NOT NULL,
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS correction_impact (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          INTEGER NOT NULL REFERENCES correction_event(id) ON DELETE CASCADE,
    order_no          TEXT NOT NULL,
    previous_status   TEXT NOT NULL,
    new_status        TEXT NOT NULL,
    action            TEXT NOT NULL,
    still_satisfies   INTEGER NOT NULL,
    lost_minutes_json TEXT NOT NULL DEFAULT '[]',
    reasons_json      TEXT NOT NULL DEFAULT '[]',
    evaluation_json   TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_impact_event ON correction_impact(event_id);
CREATE INDEX IF NOT EXISTS idx_impact_order ON correction_impact(order_no);
"""


def connect(path: Optional[str | Path] = None) -> sqlite3.Connection:
    """打开一个开启 WAL 与外键的 SQLite 连接（自动提交模式，事务显式控制）。

    ``check_same_thread=False``：FastAPI 的同步 yield 依赖其建连与关闭可能
    落在 anyio 线程池的不同工作线程上；而每个请求独占自己的连接、不会被
    多个线程并发使用，因此允许跨线程传递是安全的。
    """
    db_file = Path(path) if path is not None else db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_file),
        isolation_level=None,
        timeout=15.0,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=8000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """建表并写入内置版号字典（幂等）。"""
    conn.executescript(SCHEMA_SQL)
    for item in SEED_VERSIONS:
        conn.execute(
            """
            INSERT OR IGNORE INTO version_catalog(version, layer, label, note)
            VALUES (:version, :layer, :label, :note)
            """,
            item,
        )


def init_database(path: Optional[str | Path] = None) -> Path:
    """供脚本/容器初始化使用：建库建表并返回数据库路径。"""
    conn = connect(path)
    try:
        init_schema(conn)
        return Path(conn.execute("PRAGMA database_list").fetchone()[2])
    finally:
        conn.close()
