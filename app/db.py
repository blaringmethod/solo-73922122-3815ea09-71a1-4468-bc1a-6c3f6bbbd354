"""SQLite 访问层：建表、连接与通用错误。

所有写操作使用 BEGIN IMMEDIATE，保证同库写入串行化；
配合 uvicorn 单 worker 与进程内每播出锁，满足"按受理先后处理"。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS broadcasts (
    id              TEXT PRIMARY KEY,
    sealed          INTEGER NOT NULL DEFAULT 0,
    expected_blocks INTEGER,
    withdrawn       INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    -- 播出游标
    next_phase      TEXT NOT NULL DEFAULT 'main',   -- main | correction
    next_main_idx   INTEGER NOT NULL DEFAULT 0,
    next_corr_row   INTEGER,                         -- corrections.rowid
    next_corr_block INTEGER NOT NULL DEFAULT 0,      -- 更正内部块游标
    next_seq        INTEGER NOT NULL DEFAULT 0       -- 全局连续播出序号（从 0 起）
);

CREATE TABLE IF NOT EXISTS blocks (
    broadcast_id   TEXT NOT NULL,
    block_index    INTEGER NOT NULL,
    pcm            BLOB NOT NULL,
    is_sentence_end INTEGER NOT NULL,
    created_seq    INTEGER NOT NULL,                 -- 受理顺序（事件自增 id）
    PRIMARY KEY (broadcast_id, block_index),
    FOREIGN KEY (broadcast_id) REFERENCES broadcasts(id)
);

CREATE TABLE IF NOT EXISTS corrections (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcast_id  TEXT NOT NULL,
    after_index   INTEGER NOT NULL,                 -- 锚点：主节目句末块序号
    submitted_seq INTEGER NOT NULL,                 -- 受理顺序
    state         TEXT NOT NULL DEFAULT 'pending',  -- pending | active | done
    UNIQUE (broadcast_id, after_index),             -- 每处句末至多一条更正
    FOREIGN KEY (broadcast_id) REFERENCES broadcasts(id)
);

CREATE TABLE IF NOT EXISTS correction_blocks (
    correction_id  INTEGER NOT NULL,
    block_index    INTEGER NOT NULL,
    pcm            BLOB NOT NULL,
    is_sentence_end INTEGER NOT NULL,
    PRIMARY KEY (correction_id, block_index),
    FOREIGN KEY (correction_id) REFERENCES corrections(id)
);

-- 领块回执：同一播出内 (request_id) 首次领到什么，重启后原样返回
CREATE TABLE IF NOT EXISTS deliveries (
    broadcast_id TEXT NOT NULL,
    request_id   TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    pcm          BLOB NOT NULL,
    kind         TEXT NOT NULL,                     -- main | correction
    block_index  INTEGER NOT NULL,
    is_sentence_end INTEGER NOT NULL,
    correction_id INTEGER,
    PRIMARY KEY (broadcast_id, request_id),
    FOREIGN KEY (broadcast_id) REFERENCES broadcasts(id)
);

-- 受理事件流水（created_seq 的来源，也用于核对受理先后）
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcast_id TEXT,
    kind       TEXT NOT NULL,
    detail     TEXT NOT NULL,
    at         TEXT NOT NULL DEFAULT (datetime('now'))
);

-- WAV 流式更正上传：接收会话（整块验完前对播出机不可见、不占句末名额）
CREATE TABLE IF NOT EXISTS correction_uploads (
    upload_id     TEXT PRIMARY KEY,
    broadcast_id  TEXT NOT NULL,
    after_index   INTEGER NOT NULL,
    block_count   INTEGER NOT NULL DEFAULT 0,
    pcm_bytes     INTEGER NOT NULL DEFAULT 0,
    state         TEXT NOT NULL DEFAULT 'receiving', -- receiving | committed | rejected
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- WAV 流式更正上传：逐块落库的 PCM（1 秒一块，内存不随录音长度增长）
CREATE TABLE IF NOT EXISTS correction_upload_blocks (
    upload_id    TEXT NOT NULL,
    block_index  INTEGER NOT NULL,
    pcm          BLOB NOT NULL,
    PRIMARY KEY (upload_id, block_index)
);

CREATE INDEX IF NOT EXISTS idx_upload_blocks_id
    ON correction_upload_blocks(upload_id);
CREATE INDEX IF NOT EXISTS idx_uploads_bc
    ON correction_uploads(broadcast_id);
"""


class DBError(Exception):
    """数据库层面的预期错误，携带建议 HTTP 状态码。"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        check_same_thread=False,
        isolation_level=None,  # 手工事务
        timeout=30.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
