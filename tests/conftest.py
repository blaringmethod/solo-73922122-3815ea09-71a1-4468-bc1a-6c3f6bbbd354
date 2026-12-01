"""pytest 公共夹具。"""

from __future__ import annotations

import base64
import math
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.main import create_app  # noqa: E402
from app.service import BroadcastService  # noqa: E402

SR = 16000


def tone_bytes(freq: float = 440.0, ms: int = 100, amp: int = 6000) -> bytes:
    n = SR * ms // 1000
    return b"".join(
        struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / SR)))
        for i in range(n)
    )


def tone_b64(freq: float = 440.0, ms: int = 100) -> str:
    return base64.b64encode(tone_bytes(freq, ms)).decode("ascii")


def build_wav(
    pcm: bytes,
    *,
    sample_rate: int = SR,
    bits: int = 16,
    channels: int = 1,
    audio_format: int = 1,
    extra_riff: bytes = b"",
) -> bytes:
    """按 PCM WAV 标准布局打包（小端）。"""
    fmt_body = struct.pack(
        "<HHIIHH",
        audio_format,
        channels,
        sample_rate,
        sample_rate * channels * bits // 8,  # 字节率
        channels * bits // 8,                # 块对齐
        bits,
    )
    riff_size = 4 + (8 + len(fmt_body)) + (8 + len(pcm)) + len(extra_riff)
    out = b"RIFF" + struct.pack("<I", riff_size) + b"WAVE"
    out += b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    out += b"data" + struct.pack("<I", len(pcm)) + pcm
    out += extra_riff
    return out


def tone_wav(ms: int = 2500, freq: float = 440.0) -> bytes:
    """整秒 + 零头的正弦音 WAV，默认 2.5 秒（末块不足 1 秒）。"""
    return build_wav(tone_bytes(freq, ms))


def iter_chunks(data: bytes, size: int = 4096):
    for i in range(0, len(data), size):
        yield data[i : i + size]


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "radio.db"


@pytest.fixture()
def client_factory(db_path: Path, monkeypatch: pytest.MonkeyPatch):
    """产出连接同一 SQLite 文件的 TestClient，可关闭后重建以模拟重启。"""
    monkeypatch.setenv("RADIO_DB_PATH", str(db_path))
    holders: list[TestClient] = []

    def _make() -> TestClient:
        c = TestClient(create_app())
        c.__enter__()
        holders.append(c)
        c.radio_db_path = db_path  # type: ignore[attr-defined]
        return c

    yield _make

    for c in holders:
        try:
            c.__exit__(None, None, None)
        except Exception:
            pass


@pytest.fixture()
def client(client_factory) -> TestClient:
    return client_factory()


@pytest.fixture()
def service_factory(db_path: Path):
    instances: list[BroadcastService] = []

    def _make() -> BroadcastService:
        svc = BroadcastService(str(db_path))
        svc.open()
        instances.append(svc)
        return svc

    yield _make

    for svc in instances:
        svc.close()
