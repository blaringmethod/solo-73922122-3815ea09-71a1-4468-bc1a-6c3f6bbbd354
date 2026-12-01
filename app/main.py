"""FastAPI 入口：路由、异常映射与应用工厂。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse

from .db import DBError
from .schemas import (
    BlockIn,
    BroadcastStateOut,
    CorrectionIn,
    CreateBroadcastIn,
    EventOut,
    PullIn,
    SealIn,
)
from .service import BroadcastService

DEFAULT_DB_PATH = "/data/radio.db"
TITLE = "社区电台播出服务"
DESCRIPTION = """
社区电台插播更正 / 断点续播接口。

## 核心约定
* 音块：16 kHz、16 位、单声道 PCM，单块不超过 1 秒（≤ 32000 字节），Base64 传输。
* 主节目块序号 `block_index` 从 0 开始；更正一次传齐，锚定一个句末块，
  播完该句末块后整条插入，每处句末至多一条。
* 更正支持两种提交：旧 JSON（Base64 块数组）照旧；
  新 WAV 接口 `POST /broadcasts/{id}/corrections/wav` 直接上传
  16 kHz/16 bit/单声道 PCM WAV，服务端流式按 1 秒切块、保留原样点，
  末块可不足 1 秒且只有末块标句末；接收不阻塞领块，整份验完才挂接，
  锚点已领出 / 已有更正 / 空录音 / 格式不符 / 截断一律整条退回。
* 领块凭 `request_id`：同一请求号只在首次领到音块时推进播出进度，
  之后重放同一字节与同一全局播出序号 `seq`（`seq` 全局连续，从 0 开始）。
* 缺块返回 `waiting`（不绑定请求号、不推进进度）；全部领完返回 `ended`。
* 首块领取前可撤回；领块与撤回按受理先后串行处理。
* 状态、回执全部落在 SQLite，重启后同请求号仍领回原字节和原序号。

## /docs 演示流程
1. `POST /broadcasts` 建播出；
2. `POST /broadcasts/{id}/blocks` 逐块上传主节目（句末块置 `is_sentence_end=true`）；
3. `POST /broadcasts/{id}/corrections` 在句末处挂 JSON 更正，
   或 `POST /broadcasts/{id}/corrections/wav` 直接选 WAV 文件上传（可在任意上传阶段提交）；
4. `POST /broadcasts/{id}/seal` 封口；
5. `POST /broadcasts/{id}/pull` 用不同 `request_id` 逐块领取，观察插播与续播；
6. 重复同一 `request_id` 验证重放；`GET /broadcasts/{id}` 查进度；
7. 新播出可演示 `waiting` 与撤回。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 运行时读取，便于测试通过环境变量替换库文件
    service = BroadcastService(os.environ.get("RADIO_DB_PATH", DEFAULT_DB_PATH))
    service.open()
    app.state.service = service
    try:
        yield
    finally:
        service.close()


def create_app() -> FastAPI:
    app = FastAPI(
        title=TITLE,
        description=DESCRIPTION,
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.exception_handler(DBError)
    async def db_error_handler(_request, exc: DBError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    @app.get("/", tags=["meta"])
    async def root():
        return {
            "service": TITLE,
            "docs": "/docs",
            "openapi": "/openapi.json",
            "endpoints": {
                "create": "POST /broadcasts",
                "upload_block": "POST /broadcasts/{broadcast_id}/blocks",
                "correction": "POST /broadcasts/{broadcast_id}/corrections",
                "correction_wav": "POST /broadcasts/{broadcast_id}/corrections/wav",
                "seal": "POST /broadcasts/{broadcast_id}/seal",
                "withdraw": "POST /broadcasts/{broadcast_id}/withdraw",
                "pull": "POST /broadcasts/{broadcast_id}/pull",
                "state": "GET /broadcasts/{broadcast_id}",
                "events": "GET /broadcasts/{broadcast_id}/events",
            },
        }

    @app.post("/broadcasts", tags=["broadcast"])
    async def create_broadcast(body: CreateBroadcastIn):
        return await app.state.service.create_broadcast(body.broadcast_id)

    @app.post(
        "/broadcasts/{broadcast_id}/blocks",
        tags=["broadcast"],
    )
    async def upload_block(broadcast_id: str, body: BlockIn):
        return await app.state.service.add_block(
            broadcast_id,
            body.block_index,
            body.pcm_base64,
            body.is_sentence_end,
        )

    @app.post(
        "/broadcasts/{broadcast_id}/corrections",
        tags=["broadcast"],
    )
    async def add_correction(broadcast_id: str, body: CorrectionIn):
        return await app.state.service.add_correction(
            broadcast_id,
            body.after_index,
            [blk.model_dump() for blk in body.blocks],
        )

    @app.post(
        "/broadcasts/{broadcast_id}/corrections/wav",
        tags=["broadcast"],
    )
    async def add_correction_wav(
        broadcast_id: str,
        after_index: int = Form(
            ...,
            description="主节目句末块的 block_index，更正整条插在它之后",
        ),
        file: UploadFile = File(
            ...,
            description=(
                "16 kHz / 16 位 / 单声道 PCM WAV；服务端按 1 秒切块，"
                "保留原样点，只有末块标记句末"
            ),
        ),
    ):
        """流式接收 WAV 更正：边收边切块落库，整份验完才挂接。

        接收与校验不阻塞播出机领块；挂接时若锚点句末已领出或已有更正，
        或录音为空 / 格式不符 / 截断，整条退回（400/409），不留待播更正。
        """

        async def chunk_stream():
            # UploadFile 本身就是磁盘缓冲：每次只取 64 KiB，进程内存有界
            while True:
                chunk = await file.read(64 * 1024)
                if not chunk:
                    break
                yield chunk

        try:
            return await app.state.service.stream_correction_wav(
                broadcast_id, after_index, chunk_stream()
            )
        finally:
            await file.close()

    @app.post(
        "/broadcasts/{broadcast_id}/seal",
        tags=["broadcast"],
    )
    async def seal_broadcast(
        broadcast_id: str, body: SealIn | None = None
    ):
        expected = body.expected_blocks if body is not None else None
        return await app.state.service.seal(broadcast_id, expected)

    @app.post(
        "/broadcasts/{broadcast_id}/withdraw",
        tags=["broadcast"],
    )
    async def withdraw_broadcast(broadcast_id: str):
        return await app.state.service.withdraw(broadcast_id)

    @app.post("/broadcasts/{broadcast_id}/pull", tags=["playout"])
    async def pull(broadcast_id: str, body: PullIn):
        """领取下一块。返回 audio / waiting / ended，撤回后为 410。"""
        return await app.state.service.pull(broadcast_id, body.request_id)

    @app.get(
        "/broadcasts/{broadcast_id}",
        tags=["playout"],
        response_model=BroadcastStateOut,
    )
    async def get_state(broadcast_id: str):
        return app.state.service.get_state(broadcast_id)

    @app.get(
        "/broadcasts/{broadcast_id}/events",
        tags=["playout"],
        response_model=list[EventOut],
    )
    async def list_events(
        broadcast_id: str,
        limit: int = Query(default=100, ge=1, le=1000),
    ):
        return app.state.service.list_events(broadcast_id, limit)

    @app.get("/events", tags=["meta"], response_model=list[EventOut])
    async def list_all_events(
        limit: int = Query(default=100, ge=1, le=1000),
    ):
        return app.state.service.list_events(None, limit)

    return app


app = create_app()
