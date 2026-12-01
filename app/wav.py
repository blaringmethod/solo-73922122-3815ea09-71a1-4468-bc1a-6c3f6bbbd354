"""有界内存的流式 WAV 解析器。

设计目标
--------
* 上传的 WAV 可以任意长，但解析过程中**额外内存不随录音长度增长**：
  内部只保留一个很小的滚动缓冲（头部解析阶段），PCM 数据每凑够一块
  （32000 字节 = 1 秒）立刻通过异步 sink 回调交给上层落盘，
  解析器自身不持有累计音频。
* 严格校验容器与格式：RIFF/WAVE 头、fmt 子块、PCM（format=1）、
  16 kHz / 16 位 / 单声道；文件截断（声明长度未传完）同样拒绝。
* 输出按 1 秒切块的原始 PCM（保持原样点、不重采样），
  最后一块可不足 1 秒，且**只有末块允许是句末块**（由上层标记）。

参考：Sound 用 WAVE PCM 标准布局
  RIFF(4) size(4) WAVE(4) | 子块循环: id(4) size(4) body(size[+pad])
"""

from __future__ import annotations
from collections.abc import AsyncIterator, Awaitable, Callable

from .pcm import MAX_PCM_BYTES, SAMPLE_RATE, SAMPLE_WIDTH, CHANNELS

# 头部滚动缓冲上限：标准 fmt 块为 16 字节，容器头 12 字节，留足余量。
# 仅用于在“还没解析出任何子块”时拦截畸形文件，防止缓冲失控；
# 一旦进入具体子块，缓冲由各子块的增量排空逻辑约束（data 阶段 < 2 个 PCM 块）
_HEADER_BUFFER_CAP = 8192

RIFF_MAGIC = b"RIFF"
WAVE_MAGIC = b"WAVE"
FMT_ID = b"fmt "
DATA_ID = b"data"

WAVE_FORMAT_PCM = 1


class WavError(ValueError):
    """WAV 容器或音频格式不合法。"""


# 每个 PCM 切块经 sink 落盘：参数为 (block_index, pcm_bytes)
PcmSink = Callable[[int, bytes], Awaitable[None]]


class StreamingWavParser:
    """逐 chunk 喂入 WAV 字节，PCM 按 1 秒切块后异步落盘。

    用法::

        parser = StreamingWavParser(sink)
        async for chunk in upload_file_iterator:
            await parser.feed(chunk)
        info = await parser.finish()

    ``peak_buffer`` 记录头部解析阶段滚动缓冲的峰值字节数，供自测核对
    “内存不随录音长度增长”。
    """

    def __init__(self, sink: PcmSink):
        self._sink = sink
        self._buf = bytearray()
        self._state = "riff"          # riff -> chunks -> data -> done
        self._riff_size: int | None = None
        self._remaining_riff = 0      # RIFF size 之后还应收到的字节
        self._chunk_id: bytes | None = None
        self._chunk_remaining = 0     # 当前子块还剩多少 body 字节
        self._chunk_pad = 0           # 子块末尾的对齐填充（0/1）
        self._fmt_checked = False
        self._data_seen = False
        self._data_remaining = 0
        self._pcm_carry = bytearray()  # 凑不满一块的 PCM 尾巴（< 32000）
        self._block_index = 0
        self._total_pcm = 0
        self.peak_buffer = 0

    # ---- 对外入口 -------------------------------------------------------

    async def feed(self, chunk: bytes | bytearray) -> None:
        if not chunk:
            return
        self._buf.extend(chunk)
        if len(self._buf) > self.peak_buffer:
            self.peak_buffer = len(self._buf)
        # 先驱动状态机（可能在本次喂入中从头部阶段进入 data 阶段）
        await self._pump()
        # 仍停在子块间隙（没进入任何具体子块）却攒了过多字节：
        # 头部结构异常。已进入子块后由各子块的增量排空约束缓冲，
        # data 阶段的“凑块尾巴”天然 < 2 个 PCM 块（< 64000 字节）
        if (
            self._state == "chunks"
            and self._chunk_id is None
            and len(self._buf) > _HEADER_BUFFER_CAP
        ):
            raise WavError("WAV 头部结构异常（未在限定字节内找到 fmt/data 子块）")

    async def finish(self) -> dict[str, int]:
        """流结束后调用：校验没有截断，刷出末块。"""
        if self._state == "riff":
            raise WavError("音频截断：WAV 容器头不完整")
        if self._state == "chunks" and not self._data_seen:
            raise WavError("格式不符：WAV 缺少 data 子块（无音频数据）")
        if self._state == "data":
            raise WavError(
                f"音频截断：data 子块声明 {self._data_remaining} 字节尚未传完"
            )
        # RIFF 尺寸声明与实际字节不符（尾随子块没传完等）
        if self._remaining_riff > 0:
            raise WavError("音频截断：文件长度小于 RIFF 声明尺寸")
        # 已进入某个非 data 子块但其体未消费完（典型：尾随 LIST 被截断）
        if self._state == "chunks" and (
            self._chunk_id is not None
            and (self._chunk_remaining + self._chunk_pad) > 0
        ):
            raise WavError(
                f"音频截断：子块 {self._chunk_id.decode('ascii', 'replace')}"
                " 声明的数据未传完"
            )
        total_pcm = self._total_pcm + len(self._pcm_carry)
        if total_pcm == 0:
            raise WavError("空录音：PCM 数据长度为 0")
        if total_pcm % SAMPLE_WIDTH != 0:
            raise WavError("格式不符：PCM 数据不是完整的 16 位样本（奇数字节）")

        # 刷出末块（可不足 1 秒）；整块音频恰为整块秒数时没有 carry
        if self._pcm_carry:
            last = bytes(self._pcm_carry)
            await self._sink(self._block_index, last)
            self._block_index += 1
            self._pcm_carry = bytearray()

        return {
            "blocks": self._block_index,
            "pcm_bytes": total_pcm,
            "samples": total_pcm // SAMPLE_WIDTH,
            "duration_ms": total_pcm * 1000
            // (SAMPLE_RATE * SAMPLE_WIDTH),
        }

    # ---- 内部状态机 -----------------------------------------------------

    async def _pump(self) -> None:
        if self._state == "riff":
            await self._parse_riff()
        if self._state == "chunks":
            await self._parse_chunk_headers()
        if self._state == "data":
            await self._drain_data()

    async def _parse_riff(self) -> None:
        if len(self._buf) < 12:
            return
        magic = bytes(self._buf[:4])
        if magic != RIFF_MAGIC:
            raise WavError("格式不符：不是 RIFF 容器（缺少 RIFF 魔数）")
        if bytes(self._buf[8:12]) != WAVE_MAGIC:
            raise WavError("格式不符：不是 WAVE 文件（缺少 WAVE 魔数）")
        self._riff_size = int.from_bytes(self._buf[4:8], "little")
        del self._buf[:12]
        # RIFF size 统计其自身之后的字节数（含 4 字节 WAVE 魔数），
        # 12 字节容器头已消费，剩余待收字节从 size-4 起算
        self._remaining_riff = self._riff_size - 4
        self._state = "chunks"
        # 同一 feed 内继续解析子块（整文件一次喂入时不会在头部停下）
        await self._parse_chunk_headers()

    async def _parse_chunk_headers(self) -> None:
        while self._state == "chunks":
            if self._chunk_id is None:
                if len(self._buf) < 8:
                    return
                cid = bytes(self._buf[:4])
                csize = int.from_bytes(self._buf[4:8], "little")
                del self._buf[:8]
                self._remaining_riff -= 8
                self._chunk_id = cid
                self._chunk_remaining = csize
                # 子块体为奇数字节时末尾补 1 字节 0 对齐
                self._chunk_pad = csize & 1
                self._fmt_checked = False

            if self._chunk_id == FMT_ID:
                if self._chunk_remaining < 16:
                    raise WavError("格式不符：fmt 子块长度不足 16 字节")
                if not self._fmt_checked:
                    if len(self._buf) < 16:
                        return
                    # 只校验前 16 字节；fmt 扩展（cbSize 等）随子块一并跳过
                    self._validate_fmt(bytes(self._buf[:16]))
                    self._fmt_checked = True
                # 增量排空整个 fmt 子块（含扩展与对齐填充），允许跨 feed
                if await self._drain_chunk_room():
                    self._chunk_id = None
                return

            if self._chunk_id == DATA_ID:
                if self._chunk_remaining == 0:
                    raise WavError("空录音：data 子块长度为 0")
                self._data_remaining = self._chunk_remaining
                self._data_seen = True
                self._state = "data"
                # 同一 feed 内立刻排空，避免 PCM 堆积在头部滚动缓冲里
                await self._drain_data()
                return

            # 其它子块（LIST/fact 等）增量跳过，允许子块体跨多个 feed
            if await self._drain_chunk_room():
                self._chunk_id = None
            else:
                return

    async def _drain_chunk_room(self) -> bool:
        """消费当前非 data 子块的剩余字节与对齐填充。

        返回 True 表示整个子块（含填充）已跳过；False 表示缓冲不足、
        等待后续 feed。已消费部分同步扣减剩余计数与 RIFF 余量。
        """
        total = self._chunk_remaining + self._chunk_pad
        if total == 0:
            return True
        take = min(len(self._buf), total)
        if take == 0:
            return False
        del self._buf[:take]
        self._remaining_riff -= take
        if take < self._chunk_remaining:
            self._chunk_remaining -= take
            return False
        # 本次已吃到子块体末尾（可能还顺带吃了对齐填充）
        take -= self._chunk_remaining
        self._chunk_remaining = 0
        self._chunk_pad -= take  # take 为 0（填充还在后面的 feed）或 1（已吃掉）
        return self._chunk_pad == 0

    @staticmethod
    def _validate_fmt(body: bytes) -> None:
        audio_format = int.from_bytes(body[0:2], "little")
        channels = int.from_bytes(body[2:4], "little")
        sample_rate = int.from_bytes(body[4:8], "little")
        bits_per_sample = int.from_bytes(body[14:16], "little")
        if audio_format != WAVE_FORMAT_PCM:
            raise WavError(
                f"格式不符：仅支持无压缩 PCM（format=1），实际 format={audio_format}"
            )
        if channels != CHANNELS:
            raise WavError(f"格式不符：仅支持单声道，实际 {channels} 声道")
        if sample_rate != SAMPLE_RATE:
            raise WavError(
                f"格式不符：仅支持 {SAMPLE_RATE} Hz 采样率，实际 {sample_rate} Hz"
            )
        if bits_per_sample != SAMPLE_WIDTH * 8:
            raise WavError(
                f"格式不符：仅支持 {SAMPLE_WIDTH * 8} 位采样，实际 {bits_per_sample} 位"
            )

    async def _drain_data(self) -> None:
        # data 体的末尾若有对齐填充，填充不属于 PCM，先限制可取字节
        available = len(self._buf)
        take = min(available, self._data_remaining)
        if take:
            self._pcm_carry.extend(self._buf[:take])
            del self._buf[:take]
            self._data_remaining -= take
            self._remaining_riff -= take

        # 按 1 秒切块落盘；缓冲始终小于两块（< 64000 字节），与录音总长无关
        while len(self._pcm_carry) >= MAX_PCM_BYTES:
            block = bytes(self._pcm_carry[:MAX_PCM_BYTES])
            del self._pcm_carry[:MAX_PCM_BYTES]
            await self._emit_block(block)
        if self._data_remaining > 0:
            return  # 等后续 chunk

        # data 子块收齐：吞掉对齐填充（填充可能在后续 feed 才到）
        if self._chunk_pad:
            if not self._buf:
                return
            del self._buf[:1]
            self._remaining_riff -= 1
            self._chunk_pad = 0
        self._chunk_id = None
        # data 之后可能还有尾随子块（JUNK/LIST 等）：回到子块循环；
        # 没有余量则整文件解析完成
        self._state = "chunks" if self._remaining_riff > 0 else "done"
        if self._state == "chunks":
            await self._parse_chunk_headers()

    async def _emit_block(self, pcm: bytes) -> None:
        # 防御性复核：长度与样本宽度（解析器按 32000 切，理论上恒成立）
        if len(pcm) != MAX_PCM_BYTES:
            raise WavError("内部错误：PCM 切块长度异常")
        await self._sink(self._block_index, pcm)
        self._block_index += 1
        self._total_pcm += len(pcm)


async def parse_wav_stream(
    chunks: AsyncIterator[bytes], sink: PcmSink
) -> dict[str, int]:
    """便捷封装：把异步字节流整段喂给解析器并收尾。"""
    parser = StreamingWavParser(sink)
    async for chunk in chunks:
        await parser.feed(chunk)
    info = await parser.finish()
    info["peak_buffer"] = parser.peak_buffer
    return info
