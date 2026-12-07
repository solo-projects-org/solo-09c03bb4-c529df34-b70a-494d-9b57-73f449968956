"""SQLite 连接、建表与内置版号字典种子。

并发策略：

* 每个请求/服务流程使用独立连接；
* 开启 WAL，更正事务（写）与查单（读）可以并发，读不会被写阻塞；
* ``busy_timeout`` 让写锁冲突短暂等待而不是立刻报错；所有写流程走
  ``immediate_transaction``：先 ``BEGIN IMMEDIATE`` 拿写锁、再读取/修改
  最新状态，拿锁超时则统一返回可重试的 409 ``write_conflict`` 并整体回滚；
* 更正流程在同一事务里更新版号、重核并迁移单据状态，保证
  “改版号 + 撤回标记”一起生效或一起回滚。
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from .config import db_path
from .errors import ApiError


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
    previously_withdrawn INTEGER NOT NULL DEFAULT 0,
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


def _is_lock_conflict(exc: sqlite3.OperationalError) -> bool:
    """SQLite 的写锁等待超时/忙错误（``database is locked`` / ``busy``）。"""
    message = str(exc).lower()
    return "database is locked" in message or "database is busy" in message


def _write_conflict(operation: str) -> ApiError:
    return ApiError(
        409,
        "write_conflict",
        (
            f"并发写入冲突：{operation} 在等待其他写入结束后仍未取得写锁；"
            "本轮请求已整体回退、未留下改动，请稍后重试。"
        ),
        extra={"retryable": True, "operation": operation},
    )


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError:
        # 连接可能尚未进入事务，或事务已被 SQLite 自动回滚。
        pass


def _busy_retry_enabled() -> bool:
    """是否在 ``busy_timeout`` 耗尽后再补一次短退避重试（默认开启）。"""
    return os.getenv("SOIL_BUSY_RETRY", "1").strip() != "0"


@contextmanager
def immediate_transaction(
    conn: sqlite3.Connection, operation: str = "write"
) -> Iterator[None]:
    """显式 ``BEGIN IMMEDIATE`` 写事务：先排队拿写锁，再读取最新状态。

    并发写的正确性依赖这一点：只有拿到写锁后才读取并修改业务状态，
    因此不会把事务开始前读到的旧状态写回去。拿锁/提交阶段遇到忙错误时
    统一转换为可重试的 409 ``write_conflict``；任何异常都会 ROLLBACK，
    保证“冲突退回或写入失败不留改动”。

    默认在 ``busy_timeout`` 耗尽后仍补一次短退避重试（``SOIL_BUSY_RETRY=0``
    关闭），目的是把“前一笔写入已经结束、按最新状态处理”作为常规路径，
    只有前一笔迟迟不结束才提示调用方重试。
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if not _is_lock_conflict(exc):
            raise
        if not _busy_retry_enabled():
            raise _write_conflict(operation) from exc
        time.sleep(0.05)
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as retry_exc:
            if _is_lock_conflict(retry_exc):
                raise _write_conflict(operation) from retry_exc
            raise
    try:
        yield
    except sqlite3.OperationalError as exc:
        _rollback_quietly(conn)
        if _is_lock_conflict(exc):
            raise _write_conflict(operation) from exc
        raise
    except BaseException:
        _rollback_quietly(conn)
        raise
    try:
        conn.execute("COMMIT")
    except sqlite3.OperationalError as exc:
        _rollback_quietly(conn)
        if _is_lock_conflict(exc):
            raise _write_conflict(operation) from exc
        raise


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """为已存在的旧库补齐新增列（幂等）。

    已有 Compose 数据卷里的 ``correction_impact`` 可能缺少
    ``previously_withdrawn`` 列；``CREATE TABLE IF NOT EXISTS`` 不会补列，
    因此这里显式检查 ``PRAGMA table_info`` 后 ``ALTER TABLE``。
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(correction_impact)").fetchall()
    }
    if "previously_withdrawn" not in columns:
        try:
            conn.execute(
                "ALTER TABLE correction_impact "
                "ADD COLUMN previously_withdrawn INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError as exc:
            # 多进程同时启动时另一个进程可能已补上该列；重复列错误可忽略。
            if "duplicate column name" not in str(exc).lower():
                raise


def init_schema(conn: sqlite3.Connection) -> None:
    """建表并写入内置版号字典（幂等）。"""
    conn.executescript(SCHEMA_SQL)
    _migrate_schema(conn)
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
