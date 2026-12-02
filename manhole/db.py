"""SQLite 连接与 schema。

设计要点：
- ``sheets`` 一次报送/更正就是一张整份清点单，按 (轮次, 街区) 保存全部扫描号；
- 同一 (轮次, 街区) 只允许一张 ``active`` 单，由部分唯一索引保证；
- 更正不删除旧单，只把旧单置为 ``superseded`` 并插入新单，旧清单永久可查；
- ``snapshots`` 保存每次生效后完整结论 JSON，可供回看“当时的待核清单”。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from flask import current_app, g

from . import config

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ledger (
    cover_no   TEXT PRIMARY KEY,          -- 台账井盖号
    district   TEXT NOT NULL,             -- 所属街区
    note       TEXT NOT NULL DEFAULT '',  -- 备注（可选）
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS sheets (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    round_no            INTEGER NOT NULL CHECK (round_no IN (1, 2)),  -- 清点轮次
    district            TEXT NOT NULL,                                -- 街区
    kind                TEXT NOT NULL CHECK (kind IN ('report', 'correction')),
    status              TEXT NOT NULL CHECK (status IN ('active', 'superseded')),
    fully_walked        INTEGER NOT NULL CHECK (fully_walked IN (0, 1)), -- 是否走遍该街区
    source              TEXT NOT NULL DEFAULT 'manual',  -- manual / csv-upload / seed
    filename            TEXT,
    batch_id            TEXT,                            -- 同一次批量上传的批次号
    note                TEXT NOT NULL DEFAULT '',
    replaces_sheet_id   INTEGER REFERENCES sheets(id),   -- 更正单所替代的旧单
    created_at          TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    effective_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 每个 (轮次, 街区) 至多一张生效单：更正靠“旧单失效 + 新单生效”完成切换。
CREATE UNIQUE INDEX IF NOT EXISTS ux_sheets_active_key
    ON sheets(round_no, district) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS ix_sheets_key ON sheets(round_no, district);
CREATE INDEX IF NOT EXISTS ix_sheets_batch ON sheets(batch_id);

CREATE TABLE IF NOT EXISTS scans (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    cover_no TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    UNIQUE (sheet_id, cover_no)
);
CREATE INDEX IF NOT EXISTS ix_scans_cover ON scans(cover_no);
CREATE INDEX IF NOT EXISTS ix_scans_sheet ON scans(sheet_id);

CREATE TABLE IF NOT EXISTS snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     TEXT,
    sheet_id     INTEGER REFERENCES sheets(id),
    trigger      TEXT NOT NULL,          -- report:manual / correction:csv-upload / ledger-import ...
    title        TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    rows_json    TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS ix_snapshots_created ON snapshots(created_at);
"""


def connect(db_path: Optional[str | Path] = None) -> sqlite3.Connection:
    """打开一个带行工厂、外键与忙等待的 SQLite 连接。"""
    path = Path(db_path) if db_path else config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    # WAL 提升多连接/多线程并发写入时的表现（数据库文件级持久设置）。
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: Optional[str | Path] = None) -> None:
    """创建所有表与索引（幂等）。"""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    """Flask 请求内复用的连接。"""
    if "db" not in g:
        db_path = current_app.config.get("DATABASE") or str(config.DB_PATH)
        g.db = connect(db_path)
    return g.db


def close_db(exc: Optional[BaseException] = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()
