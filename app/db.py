"""SQLite 持久层：连接、建表、事务助手。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS exhibits (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    daily_quota REAL NOT NULL CHECK (daily_quota >= 0)
);

CREATE TABLE IF NOT EXISTS sessions (
    day         TEXT NOT NULL,
    code        TEXT NOT NULL,
    seq         INTEGER NOT NULL CHECK (seq BETWEEN 1 AND 18),
    mandatory   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (day, code),
    UNIQUE (day, seq)
);

CREATE TABLE IF NOT EXISTS session_estimates (
    day          TEXT NOT NULL,
    session_code TEXT NOT NULL,
    exhibit_code TEXT NOT NULL REFERENCES exhibits(code),
    amount       REAL NOT NULL CHECK (amount >= 0),
    PRIMARY KEY (day, session_code, exhibit_code),
    FOREIGN KEY (day, session_code) REFERENCES sessions(day, code)
);

-- 亮灯记录：同一场可多次记录（补录/更正），仅最新一条 active=1 参与记账
CREATE TABLE IF NOT EXISTS lighting_records (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    day          TEXT NOT NULL,
    session_code TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('estimated', 'actual')),
    note         TEXT,
    active       INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    FOREIGN KEY (day, session_code) REFERENCES sessions(day, code)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_record_per_session
    ON lighting_records(day, session_code) WHERE active = 1;

CREATE TABLE IF NOT EXISTS record_amounts (
    record_id    INTEGER NOT NULL REFERENCES lighting_records(id),
    exhibit_code TEXT NOT NULL REFERENCES exhibits(code),
    amount       REAL NOT NULL CHECK (amount >= 0),
    -- 实际扣款额度的展品编码：轮展时原页编号录入、按实际展页(charge_code)扣账；
    -- 无轮展时与 exhibit_code 相同
    charge_code  TEXT REFERENCES exhibits(code),
    PRIMARY KEY (record_id, exhibit_code)
);

-- 计划：每天最多一个 active；被替换为 superseded，超额撤下为 withdrawn
CREATE TABLE IF NOT EXISTS plans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    day        TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('active', 'superseded', 'withdrawn')),
    reason     TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_plan_per_day
    ON plans(day) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS plan_items (
    plan_id      INTEGER NOT NULL REFERENCES plans(id),
    session_code TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('mandatory', 'optional')),
    PRIMARY KEY (plan_id, session_code)
);

-- 展位轮展配置：每个业务日、每个展位在两件已登记册页（原页/替换页）之间轮展
CREATE TABLE IF NOT EXISTS booth_rotations (
    day                    TEXT NOT NULL,
    booth_code             TEXT NOT NULL,
    original_page_code     TEXT NOT NULL REFERENCES exhibits(code),
    replacement_page_code  TEXT NOT NULL REFERENCES exhibits(code),
    enabled                INTEGER NOT NULL DEFAULT 0,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    PRIMARY KEY (day, booth_code),
    UNIQUE (day, original_page_code),
    UNIQUE (day, replacement_page_code)
);

-- 换页表：从 from_seq 场序起展 page_code；没有规则覆盖的早场展原页
CREATE TABLE IF NOT EXISTS booth_schedule_rules (
    day         TEXT NOT NULL,
    booth_code  TEXT NOT NULL,
    from_seq    INTEGER NOT NULL CHECK (from_seq BETWEEN 1 AND 18),
    page_code   TEXT NOT NULL REFERENCES exhibits(code),
    created_at  TEXT NOT NULL,
    PRIMARY KEY (day, booth_code, from_seq),
    FOREIGN KEY (day, booth_code)
        REFERENCES booth_rotations(day, booth_code) ON DELETE CASCADE
);

-- 每条亮灯记录中，各轮展展位当时上报并核对一致的实际展页
CREATE TABLE IF NOT EXISTS record_actual_pages (
    record_id        INTEGER NOT NULL REFERENCES lighting_records(id),
    booth_code       TEXT NOT NULL,
    actual_page_code TEXT NOT NULL REFERENCES exhibits(code),
    PRIMARY KEY (record_id, booth_code)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧版本库做幂等轻量迁移（CREATE TABLE IF NOT EXISTS 不会改旧表）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(record_amounts)")}
    if cols and "charge_code" not in cols:
        conn.execute("ALTER TABLE record_amounts ADD COLUMN charge_code TEXT")
        conn.execute(
            "UPDATE record_amounts SET charge_code = exhibit_code "
            "WHERE charge_code IS NULL"
        )


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()


@contextmanager
def tx(conn: sqlite3.Connection):
    """记账与重排在同一事务内提交，任一步失败整体回滚。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
