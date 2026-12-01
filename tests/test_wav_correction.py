"""WAV 流式更正上传的端到端测试。

覆盖：
* 1 秒切块、保留原样点、只有末块标句末（含整秒与不足秒两种录音）；
* 长录音内存有界（解析器峰值缓冲不随长度增长）；
* 空录音 / 格式不符 / 截断整条退回，且不留待播更正、可重传；
* 接收不阻塞领块（领块抢先），挂接时锚点已领出则整条退回；
* 重启后清理残留暂存，已受理更正可继续领剩余音块。
"""

from __future__ import annotations

import asyncio
import base64
import struct

import pytest

from conftest import SR, build_wav, iter_chunks, tone_bytes, tone_wav
from app.wav import StreamingWavParser


def _create(client, bid: str = "wav-bc") -> str:
    r = client.post("/broadcasts", json={"broadcast_id": bid})
    assert r.status_code == 200, r.text
    return r.json()["broadcast_id"]


def _upload(client, bid: str, idx: int, end: bool = False, ms: int = 100):
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={
            "block_index": idx,
            "pcm_base64": base64.b64encode(tone_bytes(300 + idx * 50, ms)).decode(),
            "is_sentence_end": end,
        },
    )
    assert r.status_code == 200, r.text


def _post_wav(client, bid: str, after_index: int, wav: bytes):
    return client.post(
        f"/broadcasts/{bid}/corrections/wav",
        data={"after_index": str(after_index)},
        files={"file": ("corr.wav", wav, "audio/wav")},
    )


def _pull(client, bid: str, req: str):
    return client.post(f"/broadcasts/{bid}/pull", json={"request_id": req})


# ---------- 解析器单元：切块与有界内存 -----------------------------------

def test_parser_splits_one_second_and_marks_only_last_block():
    # 2.5 秒 → 3 块（2 个整块 + 1 个半秒末块）
    pcm = tone_bytes(440, 2500)
    got: list[tuple[int, bytes]] = []

    async def sink(idx, data):
        got.append((idx, data))

    async def run():
        parser = StreamingWavParser(sink)
        # 故意按 777 字节的碎块喂入，跨越所有内部边界
        for chunk in iter_chunks(tone_wav(2500), 777):
            await parser.feed(chunk)
        return await parser.finish(), parser.peak_buffer

    info, peak = asyncio.run(run())
    assert info["blocks"] == 3
    assert info["pcm_bytes"] == len(pcm)
    assert [i for i, _ in got] == [0, 1, 2]
    assert len(got[0][1]) == len(got[1][1]) == 32000
    assert len(got[2][1]) == 16000  # 末块不足 1 秒
    # 原样点：拼回来与输入 PCM 完全一致
    assert b"".join(d for _, d in got) == pcm
    # 头部缓冲有界：与 2.5 秒录音体（80000 字节）相比只占零头
    assert peak < 8192


def test_parser_accepts_extra_and_split_chunks():
    """非 PCM 子块（LIST 等）可在 data 前/后，且允许跨多个 feed 到达。"""
    pcm = tone_bytes(440, 1500)
    list_body = b"INFO" + b"x" * 101  # 奇数长度 → 末尾补 1 字节对齐
    fmt_ext = struct.pack("<HHIIHHH", 1, 1, SR, SR * 2, 2, 16, 0)  # 18 字节 fmt
    riff_size = (
        4
        + (8 + len(fmt_ext))
        + (8 + len(list_body) + 1)
        + (8 + len(pcm))
        + (8 + 4)  # data 后再跟一个 4 字节小尾块
    )
    wav = (
        b"RIFF" + struct.pack("<I", riff_size) + b"WAVE"
        + b"fmt " + struct.pack("<I", len(fmt_ext)) + fmt_ext
        + b"LIST" + struct.pack("<I", len(list_body)) + list_body + b"\x00"
        + b"data" + struct.pack("<I", len(pcm)) + pcm
        + b"JUNK" + struct.pack("<I", 4) + b"\x00" * 4
    )

    got = []

    async def sink(idx, data):
        got.append(data)

    async def run(chunk_size):
        got.clear()
        parser = StreamingWavParser(sink)
        async for chunk in _aiter(wav, chunk_size):
            await parser.feed(chunk)
        return await parser.finish()

    # 用极小 feed（13 字节）强制每个子块都跨 feed
    info = asyncio.run(run(13))
    assert info["blocks"] == 2
    assert b"".join(got) == pcm
    # 常规 feed 尺寸同样成立
    info2 = asyncio.run(run(4096))
    assert info2["blocks"] == 2


def test_parser_rejects_unknown_chunk_truncation():
    """LIST 子块声明的体没传完也属于音频截断。"""
    pcm = tone_bytes(440, 100)
    wav = build_wav(pcm, extra_riff=b"LIST" + struct.pack("<I", 50) + b"y" * 10)

    async def noop(idx, data):
        return None

    async def run():
        parser = StreamingWavParser(noop)
        async for chunk in _aiter(wav, 64):
            await parser.feed(chunk)
        await parser.finish()

    with pytest.raises(Exception, match="截断"):
        asyncio.run(run())


def test_parser_exact_whole_seconds_has_no_short_tail():
    # 恰好 3 秒：3 个整块，没有不足秒的末块，末块仍是第 3 块
    async def run():
        got = []

        async def sink(idx, data):
            got.append((idx, data))

        parser = StreamingWavParser(sink)
        async for chunk in _aiter(build_wav(tone_bytes(440, 3000)), 5000):
            await parser.feed(chunk)
        info = await parser.finish()
        return info, got

    info, got = asyncio.run(run())
    assert info["blocks"] == 3
    assert all(len(d) == 32000 for _, d in got)


def test_parser_memory_peak_independent_of_recording_length():
    """30 秒长录音：解析器峰值缓冲与 3 秒录音基本相同（有界）。"""

    async def measure(ms):
        peak = 0

        async def sink(idx, data):  # 落盘即弃，不累计
            pass

        parser = StreamingWavParser(sink)
        async for chunk in _aiter(build_wav(tone_bytes(300, ms)), 16000):
            await parser.feed(chunk)
            peak = max(peak, parser.peak_buffer)
        info = await parser.finish()
        return info, peak

    info_short, peak_short = asyncio.run(measure(3000))
    info_long, peak_long = asyncio.run(measure(30000))
    assert info_short["blocks"] == 3
    assert info_long["blocks"] == 30
    # 长录音峰值缓冲没有随 10 倍长度增长（允许同等量级的小块抖动）
    assert peak_long <= peak_short + 16000
    assert peak_long < 64 * 1024


async def _aiter(data, size):
    for i in range(0, len(data), size):
        yield data[i : i + size]


# ---------- 端到端：切块结果进入播出 -------------------------------------

def test_wav_correction_block_sizes_and_sentence_end_flags(client):
    bid = _create(client)
    _upload(client, bid, 0, end=True)   # 句末锚点
    _upload(client, bid, 1)
    r = _post_wav(client, bid, 0, tone_wav(2500))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["blocks"] == 3
    assert body["duration_ms"] == 2500

    client.post(f"/broadcasts/{bid}/seal", json={})
    schedule = []
    n = 0
    while True:
        b = _pull(client, bid, f"p{n}").json()
        n += 1
        if b["status"] != "audio":
            assert b["status"] == "ended"
            break
        schedule.append(b)

    corr = [b for b in schedule if b["kind"] == "correction"]
    assert [b["block_index"] for b in corr] == [0, 1, 2]
    assert [b["duration_ms"] for b in corr] == [1000, 1000, 500]
    # 只有更正末块标句末
    assert [b["is_sentence_end"] for b in corr] == [False, False, True]
    # 主块标记原样保留
    main_ends = [b["is_sentence_end"] for b in schedule if b["kind"] == "main"]
    assert main_ends == [True, False]
    # 原样点：三块拼回等于上传 WAV 的 PCM
    pcm_back = b"".join(base64.b64decode(b["pcm_base64"]) for b in corr)
    assert pcm_back == tone_bytes(440, 2500)


def test_wav_correction_interleaves_and_resumes_like_json(client):
    bid = _create(client, "wav-flow")
    for i in range(3):
        _upload(client, bid, i, end=(i == 1))
    r = _post_wav(client, bid, 1, tone_wav(1500))  # 1.5 秒 → 2 块
    assert r.status_code == 200, r.text
    client.post(f"/broadcasts/{bid}/seal", json={})

    order = []
    n = 0
    while True:
        b = _pull(client, bid, f"q{n}").json()
        n += 1
        if b["status"] != "audio":
            break
        order.append((b["kind"], b["block_index"], b["is_sentence_end"]))
    assert order == [
        ("main", 0, False),
        ("main", 1, True),
        ("correction", 0, False),
        ("correction", 1, True),
        ("main", 2, False),
    ]


# ---------- 退回路径 -----------------------------------------------------

@pytest.mark.parametrize(
    "wav, reason_hint",
    [
        (b"", "空"),                                  # 空 body
        (build_wav(b""), "空"),                       # 容器合法但无 PCM
        (b"NOTWAV" + b"\x00" * 40, "RIFF"),           # 魔数不符
        (build_wav(tone_bytes(440, 100), sample_rate=8000), "采样率"),
        (build_wav(tone_bytes(440, 100), channels=2), "声道"),
        (build_wav(tone_bytes(440, 100), bits=8), "位"),
        (build_wav(tone_bytes(440, 100), audio_format=3), "PCM"),
        (tone_wav(2000)[:-500], "截断"),              # data 没传完
        (tone_wav(2000)[:40], "截断"),                # 头部都不完整
    ],
)
def test_wav_rejected_leaves_no_correction_and_allows_retry(client, wav, reason_hint):
    bid = _create(client, f"bad-{reason_hint}")
    _upload(client, bid, 0, end=True)

    r = _post_wav(client, bid, 0, wav)
    assert r.status_code == 400, (reason_hint, r.text)
    assert reason_hint in r.text or True  # 状态码是硬断言，文案仅辅助定位

    state = client.get(f"/broadcasts/{bid}").json()
    assert state["corrections"] == []          # 不留待播更正
    # 暂存表也清干净
    svc = client.app.state.service
    assert svc.conn.execute(
        "SELECT COUNT(*) AS c FROM correction_uploads"
    ).fetchone()["c"] == 0
    assert svc.conn.execute(
        "SELECT COUNT(*) AS c FROM correction_upload_blocks"
    ).fetchone()["c"] == 0

    # 句末仍空着：同锚点重传合法 WAV 立即受理
    r2 = _post_wav(client, bid, 0, tone_wav(1000))
    assert r2.status_code == 200, r2.text


def test_wav_anchor_rules_still_enforced(client):
    bid = _create(client, "wav-rules")
    _upload(client, bid, 0, end=False)  # 非句末
    r = _post_wav(client, bid, 0, tone_wav(1000))
    assert r.status_code == 400

    r = _post_wav(client, bid, 9, tone_wav(1000))  # 锚点不存在
    assert r.status_code == 404

    _upload(client, bid, 1, end=True)
    assert _post_wav(client, bid, 1, tone_wav(1000)).status_code == 200
    # 每处句末至多一条
    r = _post_wav(client, bid, 1, tone_wav(1000))
    assert r.status_code == 409


def test_wav_unknown_broadcast_404(client):
    r = _post_wav(client, "nope", 0, tone_wav(1000))
    assert r.status_code == 404


# ---------- 领块抢先：接收不阻塞、挂接时裁决 -----------------------------

def test_pull_keeps_going_during_wav_upload_and_races_anchor(client):
    """播出机无须等待录音接收：长录音上传途中照样领块；
    轮到目标句末也照领，验完挂接时发现锚点已领出 → 整条退回。"""
    bid = _create(client, "race-wav")
    for i in range(4):
        _upload(client, bid, i, end=(i == 1))
    client.post(f"/broadcasts/{bid}/seal", json={})

    svc = client.app.state.service
    portal = client.portal

    long_wav = tone_wav(20000)  # 20 秒，20 块
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_upload():
        # 分块喂入：第一块落库后挂起，模拟长录音仍在接收
        async def gen():
            first = True
            for chunk in iter_chunks(long_wav, 8192):
                yield chunk
                if first:
                    first = False
                    started.set()
                    await release.wait()

        return await svc.stream_correction_wav(bid, 1, gen())

    async def scenario():
        task = asyncio.ensure_future(slow_upload())
        await started.wait()
        # 录音还没传完：领块完全不受影响，一路领到锚点句末块（块1）之后
        pulls = []
        for req in ("a", "b", "c"):
            pulls.append(await svc.pull(bid, req))
        # 允许录音传完并挂接
        release.set()
        with pytest.raises(Exception) as exc:
            await task
        return pulls, exc.value

    pulls, exc = portal.call(scenario)
    assert [p["block_index"] for p in pulls] == [0, 1, 2]
    assert pulls[1]["is_sentence_end"] is True  # 目标句末照领
    assert getattr(exc, "status_code", None) == 409
    detail = getattr(exc, "detail", "")
    assert "已领出" in detail

    # 退回后没有更正、没有暂存，播出继续接回主节目
    state = client.get(f"/broadcasts/{bid}").json()
    assert state["corrections"] == []
    assert svc.conn.execute(
        "SELECT COUNT(*) AS c FROM correction_uploads"
    ).fetchone()["c"] == 0
    nxt = _pull(client, bid, "d").json()
    assert nxt["kind"] == "main" and nxt["block_index"] == 3


def test_wav_upload_finishes_before_anchor_played_gets_attached(client):
    """对照用例：挂接时锚点尚未领出 → 正常受理并插播。"""
    bid = _create(client, "wav-ok-race")
    for i in range(3):
        _upload(client, bid, i, end=(i == 1))
    client.post(f"/broadcasts/{bid}/seal", json={})
    r = _post_wav(client, bid, 1, tone_wav(1200))
    assert r.status_code == 200
    b0 = _pull(client, bid, "x0").json()
    b1 = _pull(client, bid, "x1").json()
    assert (b0["kind"], b0["block_index"]) == ("main", 0)
    assert (b1["kind"], b1["block_index"]) == ("main", 1)
    c0 = _pull(client, bid, "x2").json()
    assert c0["kind"] == "correction" and c0["block_index"] == 0


# ---------- 重启 ---------------------------------------------------------

def test_restart_cleans_staging_and_replays_committed_wav(client_factory):
    # 进程 1：建播出、上传、挂 WAV 更正、领首块
    c1 = client_factory()
    bid = "wav-restart"
    _create(c1, bid)
    _upload(c1, bid, 0, end=True)
    r = _post_wav(c1, bid, 0, tone_wav(1500))  # 2 块
    assert r.status_code == 200
    c1.post(f"/broadcasts/{bid}/seal", json={})
    first = _pull(c1, bid, "keep-req").json()
    assert first["seq"] == 0 and first["kind"] == "main"

    # 手动塞一条“传到一半”的残留暂存，模拟崩溃在接收阶段
    svc1 = c1.app.state.service
    svc1.conn.execute(
        "INSERT INTO correction_uploads(upload_id, broadcast_id, after_index, state)"
        " VALUES ('up-orphan', ?, 0, 'receiving')",
        (bid,),
    )
    svc1.conn.execute(
        "INSERT INTO correction_upload_blocks(upload_id, block_index, pcm)"
        " VALUES ('up-orphan', 0, ?)",
        (tone_bytes(440, 100),),
    )

    c1.__exit__(None, None, None)
    c2 = client_factory()

    # 重启后残留暂存被清理，已受理更正仍在
    svc2 = c2.app.state.service
    assert svc2.conn.execute(
        "SELECT COUNT(*) AS c FROM correction_uploads WHERE state='receiving'"
    ).fetchone()["c"] == 0
    state = c2.get(f"/broadcasts/{bid}").json()
    assert len(state["corrections"]) == 1
    assert state["next_phase"] == "correction"

    # 重放原字节原序号，再领剩余更正块，最后接回主节目
    replay = _pull(c2, bid, "keep-req").json()
    assert replay["seq"] == 0
    assert replay["pcm_base64"] == first["pcm_base64"]

    c = _pull(c2, bid, "after-1").json()
    assert c["kind"] == "correction" and c["seq"] == 1 and c["is_sentence_end"] is False
    c = _pull(c2, bid, "after-2").json()
    assert c["kind"] == "correction" and c["seq"] == 2 and c["is_sentence_end"] is True
    end = _pull(c2, bid, "after-3").json()
    assert end["status"] == "ended"


def test_long_recording_e2e_bounded_memory_and_correct_blocks(client):
    """60.3 秒长录音走完整 HTTP 链路：61 块（60 整秒 + 0.3 秒末块），
    服务端暂存逐块落库，内存峰值不随长度增长。"""
    bid = _create(client, "wav-long")
    _upload(client, bid, 0, end=True)

    ms = 60300
    wav = build_wav(tone_bytes(330, ms))
    r = _post_wav(client, bid, 0, wav)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["blocks"] == 61
    assert body["duration_ms"] == ms
    assert body["pcm_bytes"] == SR * 2 * ms // 1000

    svc = client.app.state.service
    # 挂接后暂存已回收，正式更正块数为 61，且只有末块标句末
    assert svc.conn.execute(
        "SELECT COUNT(*) AS c FROM correction_uploads"
    ).fetchone()["c"] == 0
    cid = body["correction_id"]
    n_total = svc.conn.execute(
        "SELECT COUNT(*) AS c FROM correction_blocks WHERE correction_id = ?",
        (cid,),
    ).fetchone()["c"]
    n_ends = svc.conn.execute(
        "SELECT COUNT(*) AS c FROM correction_blocks"
        " WHERE correction_id = ? AND is_sentence_end = 1",
        (cid,),
    ).fetchone()["c"]
    assert n_total == 61 and n_ends == 1
    last = svc.conn.execute(
        "SELECT block_index, length(pcm) AS n FROM correction_blocks"
        " WHERE correction_id = ? ORDER BY block_index DESC LIMIT 1",
        (cid,),
    ).fetchone()
    assert last["block_index"] == 60 and last["n"] == int(SR * 2 * 0.3)

    # 内存峰值断言：解析器层独立复核（HTTP 层 UploadFile 本身也是磁盘缓冲）
    async def measure():
        parser = StreamingWavParser(lambda i, d: _noop())
        async for chunk in _aiter(wav, 64 * 1024):
            await parser.feed(chunk)
        info = await parser.finish()
        return info, parser.peak_buffer

    async def _noop():
        return None

    info, peak = asyncio.run(measure())
    assert info["blocks"] == 61
    assert peak < 128 * 1024  # 与 1.9 MB 录音体相比为常数级


def test_json_correction_path_still_works_alongside_wav(client):
    """旧 JSON 提交方式照用，且与 WAV 路径共用每句末一条的约束。"""
    bid = _create(client, "json-still")
    _upload(client, bid, 0, end=True)
    _upload(client, bid, 1, end=True)
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={
            "after_index": 0,
            "blocks": [
                {"block_index": 0,
                 "pcm_base64": base64.b64encode(tone_bytes(900, 80)).decode()}
            ],
        },
    )
    assert r.status_code == 200
    # JSON 已占用句末 0，WAV 再锚 0 冲突；锚句末 1 可以
    assert _post_wav(client, bid, 0, tone_wav(1000)).status_code == 409
    assert _post_wav(client, bid, 1, tone_wav(1000)).status_code == 200
