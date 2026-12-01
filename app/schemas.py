"""请求 / 响应模型。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class CreateBroadcastIn(BaseModel):
    broadcast_id: Optional[str] = Field(
        default=None,
        max_length=128,
        description="自定播出号；不传则服务端生成",
    )


class BlockIn(BaseModel):
    block_index: int = Field(ge=0, description="主节目块序号，从 0 开始")
    pcm_base64: str = Field(description="16 kHz/16 bit/单声道 PCM 的 Base64，时长 ≤ 1 秒")
    is_sentence_end: bool = Field(description="是否为句末块（更正只能锚定句末块）")


class CorrectionBlockIn(BaseModel):
    block_index: int = Field(ge=0, description="更正内部块序号，从 0 开始")
    pcm_base64: str = Field(description="PCM Base64，时长 ≤ 1 秒")
    is_sentence_end: bool = False


class CorrectionIn(BaseModel):
    after_index: int = Field(
        ge=0,
        description="锚点：主节目句末块的 block_index；整条更正插在它之后",
    )
    blocks: list[CorrectionBlockIn] = Field(min_length=1, description="更正一次传齐")


class SealIn(BaseModel):
    expected_blocks: Optional[int] = Field(
        default=None,
        ge=0,
        description="可选：声明主节目块总数，与已传数量不符则拒绝",
    )


class PullIn(BaseModel):
    request_id: str = Field(min_length=1, max_length=128, description="播出机请求号")


class SimpleOut(BaseModel):
    status: Literal["ok"] = "ok"
    message: str


class WaitingOut(BaseModel):
    status: Literal["waiting"] = "waiting"
    message: str
    last_seq: int = Field(description="已推进到的最大播出序号（进度照旧）")


class EndedOut(BaseModel):
    status: Literal["ended"] = "ended"
    message: str
    last_seq: int


class AudioOut(BaseModel):
    status: Literal["audio"] = "audio"
    request_id: str
    seq: int = Field(description="连续的全局播出序号，从 0 开始")
    kind: Literal["main", "correction"]
    block_index: int
    is_sentence_end: bool
    correction_id: Optional[int] = None
    duration_ms: int
    pcm_base64: str


class BroadcastStateOut(BaseModel):
    broadcast_id: str
    sealed: bool
    withdrawn: bool
    expected_blocks: Optional[int]
    uploaded_main_blocks: int
    corrections: list["CorrectionState"]
    next_phase: Literal["main", "correction"]
    next_main_index: int
    next_seq: int
    queued_corrections: list[int]
    finished: bool


class CorrectionState(BaseModel):
    correction_id: int
    after_index: int
    blocks: int
    submitted_seq: int
    state: Literal["pending", "active", "done"]


class EventOut(BaseModel):
    id: int
    broadcast_id: Optional[str]
    kind: str
    detail: dict
    at: str


BroadcastStateOut.model_rebuild()
