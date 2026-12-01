#!/usr/bin/env python3
"""端到端演示：插播更正 + 断点续播（仅用标准库）。

用法：
    python scripts/demo.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

流程：
  1. 建播出，上传 5 个主节目块（块 1、块 3 为句末）；
  2. 块 1 用旧 JSON 接口挂更正 A，块 3 用新 WAV 接口直接上传更正 B；
  3. 封口后逐块领取，观察顺序：主0 主1 更正A(2块) 主2 主3 更正B → 主4 → ended；
  4. 同一请求号重放，验证字节与序号不变；
  5. 另建播出演示 waiting（缺块）与首块前撤回；
  6. 演示 WAV 退回（截断文件 400、不留更正、可重传）；
  7. 打印受理事件流水。
"""

from __future__ import annotations

import base64
import json
import math
import struct
import sys
import urllib.error
import urllib.request
import uuid

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SR = 16000


def pcm_tone(freq: float, ms: int, amp: int = 8000) -> str:
    """生成 16 kHz/16 bit/单声道 PCM（正弦音），返回 Base64。"""
    n = SR * ms // 1000
    frames = bytearray()
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * freq * i / SR))
        frames += struct.pack("<h", v)
    return base64.b64encode(bytes(frames)).decode("ascii")


def pcm_tone_bytes(freq: float, ms: int, amp: int = 8000) -> bytes:
    n = SR * ms // 1000
    return b"".join(
        struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / SR)))
        for i in range(n)
    )


def build_wav(pcm: bytes) -> bytes:
    """打包 16 kHz/16 bit/单声道 PCM WAV（小端标准布局）。"""
    fmt_body = struct.pack("<HHIIHH", 1, 1, SR, SR * 2, 2, 16)
    riff_size = 4 + (8 + len(fmt_body)) + (8 + len(pcm))
    out = b"RIFF" + struct.pack("<I", riff_size) + b"WAVE"
    out += b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    out += b"data" + struct.pack("<I", len(pcm)) + pcm
    return out


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        BASE_URL + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def call_wav(path: str, after_index: int, wav: bytes, filename: str = "corr.wav"):
    """multipart/form-data 上传 WAV（标准库手写，不依赖第三方）。"""
    boundary = "----radio-boundary-" + uuid.uuid4().hex
    parts = []
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="after_index"\r\n\r\n'.encode()
    )
    parts.append(f"{after_index}\r\n".encode())
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        .encode()
    )
    parts.append(b"Content-Type: audio/wav\r\n\r\n")
    parts.append(wav)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    data = b"".join(parts)
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def show(title: str, status: int, payload: dict) -> None:
    compact = json.dumps(payload, ensure_ascii=False)
    if len(compact) > 160:
        compact = compact[:157] + "..."
    print(f"  [{status}] {title}: {compact}")


def main() -> None:
    print(f"== 演示目标：{BASE_URL} ==")

    print("\n[1] 建播出并上传 5 个主节目块（句末：块1、块3）")
    _, created = call("POST", "/broadcasts", {"broadcast_id": "demo-show"})
    show("create", 200, created)
    sentence_ends = {1, 3}
    for idx in range(5):
        st, r = call(
            "POST",
            "/broadcasts/demo-show/blocks",
            {
                "block_index": idx,
                "pcm_base64": pcm_tone(300 + idx * 80, 200),
                "is_sentence_end": idx in sentence_ends,
            },
        )
        show(f"upload block {idx}", st, r)

    print("\n[2] 挂两条更正：A 走旧 JSON 接口锚块1（2 块）；B 走新 WAV 接口锚块3")
    st, r = call(
        "POST",
        "/broadcasts/demo-show/corrections",
        {
            "after_index": 1,
            "blocks": [
                {"block_index": 0, "pcm_base64": pcm_tone(900, 150)},
                {"block_index": 1, "pcm_base64": pcm_tone(950, 150)},
            ],
        },
    )
    show("correction A (json)", st, r)
    # 1.3 秒 WAV：服务端按 1 秒切成 2 块，只有末块（0.3 秒）标句末
    wav_b = build_wav(pcm_tone_bytes(1200, 1300))
    st, r = call_wav("/broadcasts/demo-show/corrections/wav", 3, wav_b)
    show("correction B (wav upload)", st, r)
    assert st == 200 and r["blocks"] == 2 and r["duration_ms"] == 1300
    print("  ✅ WAV 自动切块：1.3 秒 → 2 块（1000ms + 300ms），仅末块标句末")

    print("\n[3] 封口并逐块领取（期望顺序 M0 M1 A0 A1 M2 M3 B0 B1 M4）")
    st, r = call("POST", "/broadcasts/demo-show/seal", {})
    show("seal", st, r)

    order: list[tuple[str, int]] = []
    req_no = 0
    while True:
        req_no += 1
        st, r = call(
            "POST",
            "/broadcasts/demo-show/pull",
            {"request_id": f"req-{req_no:03d}"},
        )
        if r.get("status") == "audio":
            tag = (
                f"{r['kind'][0].upper()}"
                f"{r['block_index']}"
                + (f"/c{r['correction_id']}" if r["correction_id"] else "")
            )
            order.append((r["kind"], r["block_index"]))
            print(
                f"  seq={r['seq']} {tag} block_index={r['block_index']} "
                f"sentence_end={r['is_sentence_end']} {r['duration_ms']}ms"
            )
        else:
            show(f"pull result ({r.get('status')})", st, r)
            break
    expected = [
        ("main", 0), ("main", 1),
        ("correction", 0), ("correction", 1),
        ("main", 2), ("main", 3),
        ("correction", 0), ("correction", 1),
        ("main", 4),
    ]
    print(f"  实际顺序: {order}")
    print(f"  期望顺序: {expected}")
    assert order == expected, "播出顺序不符合预期"
    print("  ✅ 插播位置与续播顺序正确，seq 全局连续")

    print("\n[4] 同请求号重放：req-003 应原样返回 seq=2 的更正块 A0")
    st, r1 = call("POST", "/broadcasts/demo-show/pull", {"request_id": "req-003"})
    st, r2 = call("POST", "/broadcasts/demo-show/pull", {"request_id": "req-003"})
    show("replay #1", st, r1)
    show("replay #2", st, r2)
    assert r1["seq"] == r2["seq"] == 2
    assert r1["pcm_base64"] == r2["pcm_base64"]
    st, state = call("GET", "/broadcasts/demo-show")
    show("state after replay (next_seq 不应增加)", st, state)
    assert state["next_seq"] == 9
    print("  ✅ 重放返回相同字节与序号，进度未重复推进")

    print("\n[5] 新播出演示 waiting 与首块前撤回")
    call("POST", "/broadcasts", {"broadcast_id": "demo-gap"})
    call(
        "POST",
        "/broadcasts/demo-gap/blocks",
        {"block_index": 0, "pcm_base64": pcm_tone(440, 100), "is_sentence_end": False},
    )
    # 块 1 缺失，块 0 正常领；再领报 waiting
    st, r = call("POST", "/broadcasts/demo-gap/pull", {"request_id": "g-1"})
    show("g-1 领到块0", st, r)
    st, r = call("POST", "/broadcasts/demo-gap/pull", {"request_id": "g-2"})
    show("g-2 缺块等待", st, r)
    assert r["status"] == "waiting" and r["last_seq"] == 0
    print("  ✅ 缺块报 waiting，进度照旧（last_seq=0）")

    call("POST", "/broadcasts", {"broadcast_id": "demo-cancel"})
    st, r = call("POST", "/broadcasts/demo-cancel/withdraw", {})
    show("首块前撤回", st, r)
    st, r = call("POST", "/broadcasts/demo-cancel/pull", {"request_id": "x"})
    show("撤回后再领", st, r)
    assert st == 410
    print("  ✅ 撤回成功，后续领取返回 410")

    print("\n[6] WAV 退回演示：截断文件 400，不留待播更正，句末可重传")
    call("POST", "/broadcasts", {"broadcast_id": "demo-wav-reject"})
    call(
        "POST",
        "/broadcasts/demo-wav-reject/blocks",
        {"block_index": 0, "pcm_base64": pcm_tone(440, 100), "is_sentence_end": True},
    )
    good_wav = build_wav(pcm_tone_bytes(500, 1000))
    st, r = call_wav(
        "/broadcasts/demo-wav-reject/corrections/wav", 0, good_wav[:-200]
    )
    show("截断 WAV 上传", st, r)
    assert st == 400
    st, state = call("GET", "/broadcasts/demo-wav-reject")
    assert state["corrections"] == []
    st, r = call_wav("/broadcasts/demo-wav-reject/corrections/wav", 0, good_wav)
    show("同句末重传完整 WAV", st, r)
    assert st == 200 and r["blocks"] == 1
    print("  ✅ 截断整条退回且不占句末名额，重传受理")

    print("\n[7] 受理事件流水（demo-show，最近 8 条）")
    st, events = call("GET", "/broadcasts/demo-show/events?limit=8")
    for ev in events:
        print(f"  #{ev['id']} {ev['at']} {ev['kind']} {ev['detail']}")

    print("\n🎉 全部演示断言通过。Swagger 文档：" + BASE_URL + "/docs")


if __name__ == "__main__":
    main()
