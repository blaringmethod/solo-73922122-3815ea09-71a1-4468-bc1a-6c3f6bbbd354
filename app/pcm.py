"""PCM 音块常量与校验。

约束（题目要求）：16 kHz、16 位、单声道 PCM，单块时长不超过 1 秒。
16000 样本/秒 × 2 字节/样本 = 32000 字节/秒。
"""

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
CHANNELS = 1
MAX_PCM_BYTES = SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS  # 32000，即 1.0 秒


class PcmError(ValueError):
    """PCM 载荷不合法。"""


def validate_pcm(data: bytes) -> None:
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise PcmError("PCM 载荷不能为空")
    if len(data) % SAMPLE_WIDTH != 0:
        raise PcmError(
            f"16 位 PCM 字节数必须为偶数，实际为 {len(data)} 字节"
        )
    if len(data) > MAX_PCM_BYTES:
        raise PcmError(
            "音块超过 1 秒上限："
            f"{len(data)} 字节 > {MAX_PCM_BYTES} 字节"
            "（16 kHz / 16 bit / 单声道）"
        )


def pcm_duration_ms(data: bytes) -> int:
    return len(data) * 1000 // (SAMPLE_RATE * SAMPLE_WIDTH)
