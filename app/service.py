"""播出领域服务：上传、更正、封口、撤回、领块、查询。

并发模型
--------
* uvicorn 单 worker，事件循环单线程执行所有协程；
* 每个播出一把 asyncio.Lock，同播出的写/领块串行，锁的获取顺序即受理顺序；
* 锁内用 BEGIN IMMEDIATE 事务，SQLite WAL 保证写入串行与崩溃一致性；
* 锁与事务只覆盖"决策+落库"，响应字节在事务提交后才返回，
  因此下载尚未结束时，其他请求仍可领后续块或撤回。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import sqlite3
import uuid
from collections.abc import AsyncIterator
from typing import Any

from .db import DBError, connect, init_db
from .pcm import pcm_duration_ms, validate_pcm
from .wav import WavError, StreamingWavParser


class BroadcastService:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._locks: dict[str, asyncio.Lock] = dict()

    # ---- 生命周期 -------------------------------------------------------

    def open(self) -> None:
        self._conn = connect(self.db_path)
        init_db(self._conn)
        self._cleanup_orphan_uploads()

    def _cleanup_orphan_uploads(self) -> None:
        """进程重启后清理未挂接的 WAV 暂存：它们从未受理，直接丢弃。"""
        conn = self._conn
        assert conn is not None
        rows = conn.execute(
            "SELECT upload_id FROM correction_uploads WHERE state = 'receiving'"
        ).fetchall()
        for row in rows:
            conn.execute(
                "DELETE FROM correction_upload_blocks WHERE upload_id = ?",
                (row["upload_id"],),
            )
        conn.execute(
            "DELETE FROM correction_uploads WHERE state = 'receiving'"
        )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("服务尚未初始化")
        return self._conn

    def _lock(self, broadcast_id: str) -> asyncio.Lock:
        lock = self._locks.get(broadcast_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[broadcast_id] = lock
        return lock

    def _log_event(
        self,
        cur: sqlite3.Connection,
        kind: str,
        detail: dict[str, Any],
        broadcast_id: str | None = None,
    ) -> int:
        row = cur.execute(
            "INSERT INTO events(broadcast_id, kind, detail) VALUES (?, ?, ?)",
            (broadcast_id, kind, json.dumps(detail, ensure_ascii=False)),
        )
        return int(row.lastrowid)

    def _get_broadcast(self, cur: sqlite3.Cursor, broadcast_id: str) -> sqlite3.Row:
        row = cur.execute(
            "SELECT * FROM broadcasts WHERE id = ?", (broadcast_id,)
        ).fetchone()
        if row is None:
            raise DBError(404, f"播出 {broadcast_id} 不存在")
        return row

    @staticmethod
    def _decode_pcm(pcm_base64: str) -> bytes:
        try:
            data = base64.b64decode(pcm_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise DBError(400, f"pcm_base64 不是合法 Base64：{exc}") from exc
        try:
            validate_pcm(data)
        except ValueError as exc:
            raise DBError(400, str(exc)) from exc
        return data

    # ---- 播出管理 -------------------------------------------------------

    async def create_broadcast(self, broadcast_id: str | None) -> dict[str, Any]:
        new_id = broadcast_id or f"bc-{uuid.uuid4().hex[:12]}"
        async with self._lock(new_id):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                exists = self.conn.execute(
                    "SELECT 1 FROM broadcasts WHERE id = ?", (new_id,)
                ).fetchone()
                if exists is not None:
                    self.conn.execute("ROLLBACK")
                    raise DBError(409, f"播出 {new_id} 已存在")
                self.conn.execute(
                    "INSERT INTO broadcasts(id) VALUES (?)", (new_id,)
                )
                self._log_event(
                    self.conn, "create", {}, broadcast_id=new_id
                )
                self.conn.execute("COMMIT")
            except DBError:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return {"status": "ok", "broadcast_id": new_id}

    async def add_block(
        self,
        broadcast_id: str,
        block_index: int,
        pcm_base64: str,
        is_sentence_end: bool,
    ) -> dict[str, Any]:
        data = self._decode_pcm(pcm_base64)
        async with self._lock(broadcast_id):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                bc = self._get_broadcast(self.conn, broadcast_id)
                if bc["withdrawn"]:
                    self.conn.execute("ROLLBACK")
                    raise DBError(410, "播出已撤回，不再接收音块")
                if bc["sealed"]:
                    self.conn.execute("ROLLBACK")
                    raise DBError(409, "播出已封口，不能再上传主节目块")
                dup = self.conn.execute(
                    "SELECT 1 FROM blocks WHERE broadcast_id = ? AND block_index = ?",
                    (broadcast_id, block_index),
                ).fetchone()
                if dup is not None:
                    self.conn.execute("ROLLBACK")
                    raise DBError(
                        409, f"块 {block_index} 已存在，序号不可重复"
                    )
                event_id = self._log_event(
                    self.conn,
                    "upload",
                    {
                        "block_index": block_index,
                        "bytes": len(data),
                        "is_sentence_end": bool(is_sentence_end),
                    },
                    broadcast_id=broadcast_id,
                )
                self.conn.execute(
                    "INSERT INTO blocks"
                    "(broadcast_id, block_index, pcm, is_sentence_end, created_seq)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        broadcast_id,
                        block_index,
                        sqlite3.Binary(data),
                        1 if is_sentence_end else 0,
                        event_id,
                    ),
                )
                self.conn.execute("COMMIT")
            except DBError:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return {
            "status": "ok",
            "block_index": block_index,
            "bytes": len(data),
            "duration_ms": pcm_duration_ms(data),
        }

    def _validate_anchor_locked(
        self, broadcast_id: str, after_index: int
    ) -> sqlite3.Row:
        """挂接前的统一锚点校验（JSON / WAV 两条提交路径共用）。

        规则：播出未撤回；锚点是已上传的句末块；每处句末至多一条更正；
        锚点句末尚未被播出机领出。调用方须已开启 IMMEDIATE 事务。
        """
        bc = self._get_broadcast(self.conn, broadcast_id)
        if bc["withdrawn"]:
            raise DBError(410, "播出已撤回，不再接收更正")

        anchor = self.conn.execute(
            "SELECT * FROM blocks WHERE broadcast_id = ? AND block_index = ?",
            (broadcast_id, after_index),
        ).fetchone()
        if anchor is None:
            raise DBError(
                404,
                f"锚点块 {after_index} 尚未上传，无法挂接更正",
            )
        if not anchor["is_sentence_end"]:
            raise DBError(
                400,
                f"块 {after_index} 不是句末块，更正只能插在句末之后",
            )

        same_anchor = self.conn.execute(
            "SELECT 1 FROM corrections WHERE broadcast_id = ? AND after_index = ?",
            (broadcast_id, after_index),
        ).fetchone()
        if same_anchor is not None:
            raise DBError(
                409,
                f"句末块 {after_index} 处已有更正，每处至多一条",
            )

        # 锚点句末块一旦已领出（无论当前处于主节目还是更正阶段），
        # 新更正都无法再插到它后面
        delivered_anchor = self.conn.execute(
            "SELECT 1 FROM deliveries"
            " WHERE broadcast_id = ? AND kind = 'main' AND block_index = ?"
            " LIMIT 1",
            (broadcast_id, after_index),
        ).fetchone()
        if delivered_anchor is not None:
            raise DBError(
                409,
                f"锚点句末块 {after_index} 已领出，更正提交过晚，整条退回",
            )
        return anchor

    async def add_correction(
        self,
        broadcast_id: str,
        after_index: int,
        blocks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        # 先解码并校验全部音块：任一不合法则整次更正不受理（一次传齐）
        decoded: list[tuple[int, bytes, bool]] = []
        seen: set[int] = set()
        for blk in blocks:
            idx = blk["block_index"]
            if idx in seen:
                raise DBError(400, f"更正内块序号 {idx} 重复")
            seen.add(idx)
            decoded.append(
                (idx, self._decode_pcm(blk["pcm_base64"]), blk["is_sentence_end"])
            )
        if sorted(i for i, _, _ in decoded) != list(range(len(decoded))):
            raise DBError(400, "更正块序号必须从 0 起连续且无缺号")

        async with self._lock(broadcast_id):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                self._validate_anchor_locked(broadcast_id, after_index)

                event_id = self._log_event(
                    self.conn,
                    "correction",
                    {"after_index": after_index, "blocks": len(decoded),
                     "source": "json"},
                    broadcast_id=broadcast_id,
                )
                inserted = self.conn.execute(
                    "INSERT INTO corrections"
                    "(broadcast_id, after_index, submitted_seq) VALUES (?, ?, ?)",
                    (broadcast_id, after_index, event_id),
                )
                correction_id = int(inserted.lastrowid)
                for idx, pcm, sentence_end in decoded:
                    self.conn.execute(
                        "INSERT INTO correction_blocks"
                        "(correction_id, block_index, pcm, is_sentence_end)"
                        " VALUES (?, ?, ?, ?)",
                        (
                            correction_id,
                            idx,
                            sqlite3.Binary(pcm),
                            1 if sentence_end else 0,
                        ),
                    )
                self.conn.execute("COMMIT")
            except DBError:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return {
            "status": "ok",
            "correction_id": correction_id,
            "after_index": after_index,
            "blocks": len(decoded),
        }

    # ---- WAV 流式更正上传 -----------------------------------------------

    async def stream_correction_wav(
        self,
        broadcast_id: str,
        after_index: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        """接收 WAV 更正：流式解析、按 1 秒切块逐块落库，挂接前整块不可见。

        内存模型：解析器缓冲有界（头部 8 KiB 上限 + 凑块用的 <2 块 PCM），
        音频块每凑够 1 秒立即写入 SQLite 暂存表，额外内存不随录音长度增长。
        接收阶段不持有播出锁，播出机可继续领块；挂接瞬间才取锁做最终裁决。
        """
        # 提前确认播出存在（不持锁、不改数据），避免把整段录音白传一遍
        if self.conn.execute(
            "SELECT 1 FROM broadcasts WHERE id = ?", (broadcast_id,)
        ).fetchone() is None:
            raise DBError(404, f"播出 {broadcast_id} 不存在")

        upload_id = f"up-{uuid.uuid4().hex}"
        self.conn.execute(
            "INSERT INTO correction_uploads"
            "(upload_id, broadcast_id, after_index, state)"
            " VALUES (?, ?, ?, 'receiving')",
            (upload_id, broadcast_id, after_index),
        )

        async def sink(block_index: int, pcm: bytes) -> None:
            # 每块独立自动提交落库：不累积在内存，崩溃后由重启清理回收
            self.conn.execute(
                "INSERT INTO correction_upload_blocks"
                "(upload_id, block_index, pcm) VALUES (?, ?, ?)",
                (upload_id, block_index, sqlite3.Binary(pcm)),
            )
            self.conn.execute(
                "UPDATE correction_uploads"
                " SET block_count = block_count + 1, pcm_bytes = pcm_bytes + ?"
                " WHERE upload_id = ?",
                (len(pcm), upload_id),
            )

        parser = StreamingWavParser(sink)
        try:
            async for chunk in chunks:
                await parser.feed(chunk)
            info = await parser.finish()
        except WavError as exc:
            # 空录音 / 格式不符 / 截断：整条退回，删暂存、不留待播更正
            self._discard_upload(upload_id)
            self._log_rejection(broadcast_id, after_index, upload_id, str(exc))
            raise DBError(400, str(exc)) from exc
        except Exception:
            self._discard_upload(upload_id)
            raise

        return await self._commit_upload(upload_id, broadcast_id, after_index, info)

    def _discard_upload(self, upload_id: str) -> None:
        self.conn.execute(
            "DELETE FROM correction_upload_blocks WHERE upload_id = ?",
            (upload_id,),
        )
        self.conn.execute(
            "DELETE FROM correction_uploads WHERE upload_id = ?", (upload_id,)
        )

    def _log_rejection(
        self,
        broadcast_id: str,
        after_index: int,
        upload_id: str,
        reason: str,
    ) -> None:
        """记录退回流水。

        接收阶段退回时没有打开事务，这里自行开一个短事务；
        挂接阶段退回时调用方持有 IMMEDIATE 事务，只写 INSERT 随其一起提交。
        """
        own_transaction = self.conn.in_transaction
        try:
            if not own_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            self._log_event(
                self.conn,
                "wav_correction_rejected",
                {
                    "upload_id": upload_id,
                    "after_index": after_index,
                    "reason": reason,
                },
                broadcast_id=broadcast_id,
            )
            if not own_transaction:
                self.conn.execute("COMMIT")
        except Exception:
            if not own_transaction and self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            # 记流水失败不能掩盖原始退回原因

    async def _commit_upload(
        self,
        upload_id: str,
        broadcast_id: str,
        after_index: int,
        info: dict[str, int],
    ) -> dict[str, Any]:
        """整份录音验完后的挂接裁决：取播出锁，失败则整条退回。"""
        async with self._lock(broadcast_id):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                try:
                    self._validate_anchor_locked(broadcast_id, after_index)
                except DBError as anchor_exc:
                    # 退回流水随当前事务写入；锚点裁决保留原状态码（404/409/410）
                    self._log_rejection(
                        broadcast_id,
                        after_index,
                        upload_id,
                        f"挂接时锚点校验失败（{anchor_exc.detail}），整条退回",
                    )
                    raise

                event_id = self._log_event(
                    self.conn,
                    "wav_correction",
                    {
                        "upload_id": upload_id,
                        "after_index": after_index,
                        "blocks": info["blocks"],
                        "pcm_bytes": info["pcm_bytes"],
                        "duration_ms": info["duration_ms"],
                    },
                    broadcast_id=broadcast_id,
                )
                inserted = self.conn.execute(
                    "INSERT INTO corrections"
                    "(broadcast_id, after_index, submitted_seq) VALUES (?, ?, ?)",
                    (broadcast_id, after_index, event_id),
                )
                correction_id = int(inserted.lastrowid)

                staged = self.conn.execute(
                    "SELECT block_index, pcm FROM correction_upload_blocks"
                    " WHERE upload_id = ? ORDER BY block_index",
                    (upload_id,),
                ).fetchall()
                last_index = info["blocks"] - 1
                for row in staged:
                    is_end = row["block_index"] == last_index  # 只有末块标句末
                    self.conn.execute(
                        "INSERT INTO correction_blocks"
                        "(correction_id, block_index, pcm, is_sentence_end)"
                        " VALUES (?, ?, ?, ?)",
                        (
                            correction_id,
                            row["block_index"],
                            row["pcm"],
                            1 if is_end else 0,
                        ),
                    )
                # 暂存已全部复制进正式表，回收暂存会话与其 BLOB
                self.conn.execute(
                    "DELETE FROM correction_upload_blocks WHERE upload_id = ?",
                    (upload_id,),
                )
                self.conn.execute(
                    "DELETE FROM correction_uploads WHERE upload_id = ?",
                    (upload_id,),
                )
                self.conn.execute("COMMIT")
            except DBError:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                    self._discard_upload(upload_id)
                raise
            except Exception:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                self._discard_upload(upload_id)
                raise

        return {
            "status": "ok",
            "correction_id": correction_id,
            "upload_id": upload_id,
            "after_index": after_index,
            "blocks": info["blocks"],
            "pcm_bytes": info["pcm_bytes"],
            "duration_ms": info["duration_ms"],
        }

    async def seal(
        self, broadcast_id: str, expected_blocks: int | None
    ) -> dict[str, Any]:
        async with self._lock(broadcast_id):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                bc = self._get_broadcast(self.conn, broadcast_id)
                if bc["withdrawn"]:
                    self.conn.execute("ROLLBACK")
                    raise DBError(410, "播出已撤回，不能封口")
                if bc["sealed"]:
                    self.conn.execute("ROLLBACK")
                    raise DBError(409, "播出已经封口")
                count = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM blocks WHERE broadcast_id = ?",
                    (broadcast_id,),
                ).fetchone()["c"]
                if expected_blocks is not None and expected_blocks != count:
                    self.conn.execute("ROLLBACK")
                    raise DBError(
                        409,
                        f"声明 {expected_blocks} 块，实际上传 {count} 块",
                    )
                self.conn.execute(
                    "UPDATE broadcasts SET sealed = 1, expected_blocks = ? WHERE id = ?",
                    (expected_blocks if expected_blocks is not None else count,
                     broadcast_id),
                )
                self._log_event(
                    self.conn,
                    "seal",
                    {"expected_blocks": expected_blocks if expected_blocks is not None else count},
                    broadcast_id=broadcast_id,
                )
                self.conn.execute("COMMIT")
            except DBError:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return {"status": "ok", "sealed": True, "blocks": count}

    async def withdraw(self, broadcast_id: str) -> dict[str, Any]:
        async with self._lock(broadcast_id):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                bc = self._get_broadcast(self.conn, broadcast_id)
                if bc["withdrawn"]:
                    self.conn.execute("ROLLBACK")
                    return {"status": "ok", "withdrawn": True, "idempotent": True}
                delivered = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM deliveries WHERE broadcast_id = ?",
                    (broadcast_id,),
                ).fetchone()["c"]
                if delivered > 0:
                    self.conn.execute("ROLLBACK")
                    raise DBError(
                        409,
                        f"首块已领取（已发出 {delivered} 块），不能撤回",
                    )
                self.conn.execute(
                    "UPDATE broadcasts SET withdrawn = 1 WHERE id = ?",
                    (broadcast_id,),
                )
                self._log_event(
                    self.conn, "withdraw", {}, broadcast_id=broadcast_id
                )
                self.conn.execute("COMMIT")
            except DBError:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return {"status": "ok", "withdrawn": True, "idempotent": False}

    # ---- 领块（核心） ----------------------------------------------------

    async def pull(
        self, broadcast_id: str, request_id: str
    ) -> dict[str, Any]:
        async with self._lock(broadcast_id):
            return self._pull_locked(broadcast_id, request_id)

    def _pull_locked(self, broadcast_id: str, request_id: str) -> dict[str, Any]:
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            bc = self._get_broadcast(self.conn, broadcast_id)
            if bc["withdrawn"]:
                self.conn.execute("ROLLBACK")
                raise DBError(410, "播出已撤回")

            # 1) 同请求号重放：首次领到的字节与序号原样返回，进度不再推进
            replay = self.conn.execute(
                "SELECT * FROM deliveries WHERE broadcast_id = ? AND request_id = ?",
                (broadcast_id, request_id),
            ).fetchone()
            if replay is not None:
                self._log_event(
                    self.conn,
                    "pull_replay",
                    {"request_id": request_id, "seq": replay["seq"]},
                    broadcast_id=broadcast_id,
                )
                self.conn.execute("COMMIT")
                return self._audio_payload(request_id, replay)

            # 2) 取"下一块"
            chosen = self._next_available(bc)
            if chosen is None:
                # 缺块等待或已结束：均不绑定 request_id、不推进进度
                ended = self._is_finished_locked(bc)
                self._log_event(
                    self.conn,
                    "pull_end" if ended else "pull_wait",
                    {
                        "request_id": request_id,
                        "next_seq": bc["next_seq"],
                    },
                    broadcast_id=broadcast_id,
                )
                self.conn.execute("COMMIT")
                if ended:
                    return {
                        "status": "ended",
                        "message": "整条节目（含更正）已全部领完",
                        "last_seq": bc["next_seq"] - 1,
                    }
                return {
                    "status": "waiting",
                    "message": "下一块尚未上传，请稍后凭同一请求号重试",
                    "last_seq": bc["next_seq"] - 1,
                }

            kind, block_index, pcm, is_end, correction_id = chosen
            seq = bc["next_seq"]

            # 3) 落回执（首次领到才推进），再推进游标
            self.conn.execute(
                "INSERT INTO deliveries"
                "(broadcast_id, request_id, seq, pcm, kind, block_index,"
                " is_sentence_end, correction_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    broadcast_id,
                    request_id,
                    seq,
                    sqlite3.Binary(pcm),
                    kind,
                    block_index,
                    1 if is_end else 0,
                    correction_id,
                ),
            )
            self._advance_cursor(bc, kind, block_index, correction_id)
            self._log_event(
                self.conn,
                "pull_audio",
                {
                    "request_id": request_id,
                    "seq": seq,
                    "kind": kind,
                    "block_index": block_index,
                    "correction_id": correction_id,
                },
                broadcast_id=broadcast_id,
            )
            self.conn.execute("COMMIT")
        except DBError:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

        return {
            "status": "audio",
            "request_id": request_id,
            "seq": seq,
            "kind": kind,
            "block_index": block_index,
            "is_sentence_end": bool(is_end),
            "correction_id": correction_id,
            "duration_ms": pcm_duration_ms(pcm),
            "pcm_base64": base64.b64encode(pcm).decode("ascii"),
        }

    def _next_available(
        self, bc: sqlite3.Row
    ) -> tuple[str, int, bytes, bool, int | None] | None:
        """按播出游标计算下一块；缺块返回 None（等待）。"""
        broadcast_id = bc["id"]

        if bc["next_phase"] == "correction":
            cid = bc["next_corr_row"]
            row = self.conn.execute(
                "SELECT * FROM correction_blocks"
                " WHERE correction_id = ? AND block_index = ?",
                (cid, bc["next_corr_block"]),
            ).fetchone()
            if row is None:
                return None  # 更正一次传齐，正常不会发生；防御性等待
            return (
                "correction",
                row["block_index"],
                bytes(row["pcm"]),
                bool(row["is_sentence_end"]),
                cid,
            )

        # main 阶段
        idx = bc["next_main_idx"]
        block = self.conn.execute(
            "SELECT * FROM blocks WHERE broadcast_id = ? AND block_index = ?",
            (broadcast_id, idx),
        ).fetchone()
        if block is None:
            if bc["sealed"]:
                # 主节目耗尽：检查尚未播出的尾随更正
                corr = self.conn.execute(
                    "SELECT id FROM corrections"
                    " WHERE broadcast_id = ? AND state = 'pending'"
                    " ORDER BY after_index, submitted_seq",
                    (broadcast_id,),
                ).fetchone()
                if corr is not None:
                    self._activate_correction(corr["id"])
                    return self._next_available(self._refresh(bc))
            return None  # 缺块，等待上传

        # 主块正常发出；更正的激活发生在锚点块发出之后（见 _advance_cursor）
        return (
            "main",
            block["block_index"],
            bytes(block["pcm"]),
            bool(block["is_sentence_end"]),
            None,
        )

    def _activate_correction(self, correction_id: int) -> None:
        # 游标与更正状态一起持久化，重启后仍处于 correction 阶段
        self.conn.execute(
            "UPDATE corrections SET state = 'active' WHERE id = ?",
            (correction_id,),
        )
        self.conn.execute(
            "UPDATE broadcasts SET next_phase = 'correction',"
            " next_corr_row = ?, next_corr_block = 0"
            " WHERE id = (SELECT broadcast_id FROM corrections WHERE id = ?)",
            (correction_id, correction_id),
        )

    def _advance_cursor(
        self,
        bc: sqlite3.Row,
        kind: str,
        block_index: int,
        correction_id: int | None,
    ) -> None:
        if kind == "main":
            self.conn.execute(
                "UPDATE broadcasts SET next_main_idx = ?, next_seq = ? WHERE id = ?",
                (block_index + 1, bc["next_seq"] + 1, bc["id"]),
            )
            # 锚点句末块已播出：挂在它后面的更正立即接管（每处至多一条）
            corr = self.conn.execute(
                "SELECT id FROM corrections"
                " WHERE broadcast_id = ? AND after_index = ? AND state = 'pending'"
                " ORDER BY submitted_seq",
                (bc["id"], block_index),
            ).fetchone()
            if corr is not None:
                self._activate_correction(corr["id"])
            return

        # correction：判断刚发的是不是该更正最后一块
        last_idx = self.conn.execute(
            "SELECT MAX(block_index) AS m FROM correction_blocks WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["m"]
        if block_index >= last_idx:
            # 整条更正领完，接回主节目
            self.conn.execute(
                "UPDATE corrections SET state = 'done' WHERE id = ?",
                (correction_id,),
            )
            self.conn.execute(
                "UPDATE broadcasts SET next_phase = 'main', next_corr_row = NULL,"
                " next_corr_block = 0, next_seq = ? WHERE id = ?",
                (bc["next_seq"] + 1, bc["id"]),
            )
        else:
            self.conn.execute(
                "UPDATE broadcasts SET next_corr_block = ?, next_seq = ? WHERE id = ?",
                (block_index + 1, bc["next_seq"] + 1, bc["id"]),
            )

    def _refresh(self, bc: sqlite3.Row) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM broadcasts WHERE id = ?", (bc["id"],)
        ).fetchone()

    def _is_finished_locked(self, bc: sqlite3.Row) -> bool:
        if not bc["sealed"] or bc["next_phase"] != "main":
            return False
        total = bc["expected_blocks"]
        if total is None:
            total = self.conn.execute(
                "SELECT COUNT(*) AS c FROM blocks WHERE broadcast_id = ?",
                (bc["id"],),
            ).fetchone()["c"]
        if bc["next_main_idx"] < total:
            return False
        pending = self.conn.execute(
            "SELECT 1 FROM corrections"
            " WHERE broadcast_id = ? AND state = 'pending' LIMIT 1",
            (bc["id"],),
        ).fetchone()
        return pending is None

    @staticmethod
    def _audio_payload(request_id: str, row: sqlite3.Row) -> dict[str, Any]:
        pcm = bytes(row["pcm"])
        return {
            "status": "audio",
            "request_id": request_id,
            "seq": row["seq"],
            "kind": row["kind"],
            "block_index": row["block_index"],
            "is_sentence_end": bool(row["is_sentence_end"]),
            "correction_id": row["correction_id"],
            "duration_ms": pcm_duration_ms(pcm),
            "pcm_base64": base64.b64encode(pcm).decode("ascii"),
        }

    # ---- 查询 -----------------------------------------------------------

    def get_state(self, broadcast_id: str) -> dict[str, Any]:
        conn = self.conn
        bc = conn.execute(
            "SELECT * FROM broadcasts WHERE id = ?", (broadcast_id,)
        ).fetchone()
        if bc is None:
            raise DBError(404, f"播出 {broadcast_id} 不存在")
        uploaded = conn.execute(
            "SELECT COUNT(*) AS c FROM blocks WHERE broadcast_id = ?",
            (broadcast_id,),
        ).fetchone()["c"]
        corrections = [
            {
                "correction_id": r["id"],
                "after_index": r["after_index"],
                "blocks": r["block_count"],
                "submitted_seq": r["submitted_seq"],
                "state": r["state"],
            }
            for r in conn.execute(
                "SELECT c.id, c.after_index, c.submitted_seq, c.state,"
                " (SELECT COUNT(*) FROM correction_blocks cb"
                "  WHERE cb.correction_id = c.id) AS block_count"
                " FROM corrections c WHERE c.broadcast_id = ?"
                " ORDER BY c.submitted_seq",
                (broadcast_id,),
            ).fetchall()
        ]
        queued = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM corrections"
                " WHERE broadcast_id = ? AND state = 'pending'"
                " ORDER BY after_index, submitted_seq",
                (broadcast_id,),
            ).fetchall()
        ]
        finished = self._is_finished_locked(bc)
        return {
            "broadcast_id": broadcast_id,
            "sealed": bool(bc["sealed"]),
            "withdrawn": bool(bc["withdrawn"]),
            "expected_blocks": bc["expected_blocks"],
            "uploaded_main_blocks": uploaded,
            "corrections": corrections,
            "next_phase": bc["next_phase"],
            "next_main_index": bc["next_main_idx"],
            "next_seq": bc["next_seq"],
            "queued_corrections": queued,
            "finished": finished,
        }

    def list_events(
        self, broadcast_id: str | None, limit: int
    ) -> list[dict[str, Any]]:
        conn = self.conn
        if broadcast_id is not None:
            # 校验存在
            if conn.execute(
                "SELECT 1 FROM broadcasts WHERE id = ?", (broadcast_id,)
            ).fetchone() is None:
                raise DBError(404, f"播出 {broadcast_id} 不存在")
            rows = conn.execute(
                "SELECT * FROM events WHERE broadcast_id = ?"
                " ORDER BY id DESC LIMIT ?",
                (broadcast_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": r["id"],
                "broadcast_id": r["broadcast_id"],
                "kind": r["kind"],
                "detail": json.loads(r["detail"]),
                "at": r["at"],
            }
            for r in rows
        ]
