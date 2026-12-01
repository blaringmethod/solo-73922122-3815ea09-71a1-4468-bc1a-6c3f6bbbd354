"""端到端行为测试（HTTP 层）。"""

from __future__ import annotations

import base64

import pytest

from conftest import tone_b64


def _create(client, bid: str = "bc1") -> str:
    r = client.post("/broadcasts", json={"broadcast_id": bid})
    assert r.status_code == 200, r.text
    return r.json()["broadcast_id"]


def _upload(client, bid: str, idx: int, end: bool = False, ms: int = 100):
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={
            "block_index": idx,
            "pcm_base64": tone_b64(300 + idx * 50, ms),
            "is_sentence_end": end,
        },
    )
    assert r.status_code == 200, r.text
    return r


def _seal(client, bid: str):
    r = client.post(f"/broadcasts/{bid}/seal", json={})
    assert r.status_code == 200, r.text


def _pull(client, bid: str, req: str):
    return client.post(f"/broadcasts/{bid}/pull", json={"request_id": req})


# ---------- 基础播出与连续序号 ------------------------------------------

def test_plain_playout_contiguous_seq(client):
    bid = _create(client)
    for i in range(4):
        _upload(client, bid, i, end=(i == 3))
    _seal(client, bid)

    seen = []
    for n in range(4):
        r = _pull(client, bid, f"r{n}")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "audio"
        assert body["seq"] == n  # 全局连续，从 0 起
        assert body["kind"] == "main"
        seen.append(body["block_index"])
    assert seen == [0, 1, 2, 3]

    end = _pull(client, bid, "r-end").json()
    assert end["status"] == "ended"
    assert end["last_seq"] == 3


def test_request_id_replay_same_bytes_and_seq(client):
    bid = _create(client)
    _upload(client, bid, 0)
    _upload(client, bid, 1)
    _seal(client, bid)

    first = _pull(client, bid, "same-req").json()
    again = _pull(client, bid, "same-req").json()
    assert first["seq"] == again["seq"] == 0
    assert first["pcm_base64"] == again["pcm_base64"]

    # 进度只推进一次：新请求号拿到的是 seq=1
    nxt = _pull(client, bid, "other-req").json()
    assert nxt["seq"] == 1 and nxt["block_index"] == 1


def test_waiting_does_not_bind_request_or_advance(client):
    bid = _create(client)
    _upload(client, bid, 0)
    # 未封口，块 1 缺失
    a = _pull(client, bid, "w1").json()
    assert a["status"] == "audio" and a["seq"] == 0

    w = _pull(client, bid, "w2").json()
    assert w["status"] == "waiting"
    assert w["last_seq"] == 0

    # 等待期间用过的请求号之后仍可首次领块
    _upload(client, bid, 1)
    late = _pull(client, bid, "w2").json()
    assert late["status"] == "audio" and late["seq"] == 1


# ---------- 更正插播 -----------------------------------------------------

def test_correction_inserted_at_sentence_end_and_resumes(client):
    bid = _create(client)
    for i in range(5):
        _upload(client, bid, i, end=(i in (1, 3)))

    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={
            "after_index": 1,
            "blocks": [
                {"block_index": 0, "pcm_base64": tone_b64(900, 80)},
                {"block_index": 1, "pcm_base64": tone_b64(950, 80)},
            ],
        },
    )
    assert r.status_code == 200, r.text
    corr_a = r.json()["correction_id"]

    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={
            "after_index": 3,
            "blocks": [
                {"block_index": 0, "pcm_base64": tone_b64(1200, 120)},
            ],
        },
    )
    assert r.status_code == 200, r.text
    corr_b = r.json()["correction_id"]
    _seal(client, bid)

    schedule = []
    n = 0
    while True:
        body = _pull(client, bid, f"p{n}").json()
        n += 1
        if body["status"] != "audio":
            assert body["status"] == "ended"
            break
        schedule.append(
            (body["seq"], body["kind"], body["block_index"], body["correction_id"])
        )

    kinds = [(k, idx) for _, k, idx, _ in schedule]
    assert kinds == [
        ("main", 0), ("main", 1),
        ("correction", 0), ("correction", 1),
        ("main", 2), ("main", 3),
        ("correction", 0),
        ("main", 4),
    ]
    # 全局播出序号连续
    assert [row[0] for row in schedule] == list(range(8))
    # 更正归属正确
    assert schedule[2][3] == corr_a and schedule[3][3] == corr_a
    assert schedule[6][3] == corr_b


def test_correction_whole_batch_rejected_together(client):
    bid = _create(client)
    _upload(client, bid, 0, end=True)
    bad = base64.b64encode(b"x").decode()  # 奇数字节，非法
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={
            "after_index": 0,
            "blocks": [
                {"block_index": 0, "pcm_base64": tone_b64()},
                {"block_index": 1, "pcm_base64": bad},
            ],
        },
    )
    assert r.status_code == 400
    state = client.get(f"/broadcasts/{bid}").json()
    assert state["corrections"] == []  # 整次不受理


def test_correction_rules_conflicts(client):
    bid = _create(client)
    _upload(client, bid, 0, end=True)
    _upload(client, bid, 1, end=False)

    # 锚点不是句末
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={"after_index": 1,
              "blocks": [{"block_index": 0, "pcm_base64": tone_b64()}]},
    )
    assert r.status_code == 400

    # 锚点不存在
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={"after_index": 9,
              "blocks": [{"block_index": 0, "pcm_base64": tone_b64()}]},
    )
    assert r.status_code == 404

    # 正常挂一条
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={"after_index": 0,
              "blocks": [{"block_index": 0, "pcm_base64": tone_b64()}]},
    )
    assert r.status_code == 200

    # 同一句末第二条 → 409
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={"after_index": 0,
              "blocks": [{"block_index": 0, "pcm_base64": tone_b64()}]},
    )
    assert r.status_code == 409


def test_late_correction_after_anchor_played_rejected(client):
    bid = _create(client)
    _upload(client, bid, 0, end=True)
    _upload(client, bid, 1, end=True)
    _seal(client, bid)
    _pull(client, bid, "r0")  # seq0：块0 已播出
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={"after_index": 0,
              "blocks": [{"block_index": 0, "pcm_base64": tone_b64()}]},
    )
    assert r.status_code == 409


def test_correction_submitted_mid_upload_still_waits_for_block(client):
    bid = _create(client)
    _upload(client, bid, 0, end=True)  # 只有块0，更正锚块0
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={"after_index": 0,
              "blocks": [{"block_index": 0, "pcm_base64": tone_b64(880, 90)}]},
    )
    assert r.status_code == 200
    _seal(client, bid)
    sched = []
    for n in range(3):
        body = _pull(client, bid, f"m{n}").json()
        if body["status"] == "audio":
            sched.append((body["kind"], body["block_index"]))
        else:
            assert body["status"] == "ended"
    assert sched == [("main", 0), ("correction", 0)]


# ---------- 撤回 ---------------------------------------------------------

def test_withdraw_before_first_block(client):
    bid = _create(client)
    _upload(client, bid, 0)
    r = client.post(f"/broadcasts/{bid}/withdraw", json={})
    assert r.status_code == 200 and r.json()["withdrawn"] is True

    r = _pull(client, bid, "r")
    assert r.status_code == 410

    # 幂等
    r2 = client.post(f"/broadcasts/{bid}/withdraw", json={})
    assert r2.status_code == 200 and r2.json().get("idempotent") is True


def test_withdraw_after_first_block_rejected(client):
    bid = _create(client)
    _upload(client, bid, 0)
    _seal(client, bid)
    _pull(client, bid, "r0")
    r = client.post(f"/broadcasts/{bid}/withdraw", json={})
    assert r.status_code == 409
    # 播出仍可继续
    assert _pull(client, bid, "r1").json()["status"] == "ended"


def test_waiting_then_withdraw_still_allowed(client):
    bid = _create(client)
    _upload(client, bid, 0)
    assert _pull(client, bid, "r0").json()["status"] == "audio"
    # 已经领过首块 → 不能撤回
    assert client.post(f"/broadcasts/{bid}/withdraw", json={}).status_code == 409

    bid2 = _create(client, "bc2")
    # 一块未领（甚至没上传）即可撤回
    assert client.post(f"/broadcasts/{bid2}/withdraw", json={}).status_code == 200


# ---------- 上传与封口校验 -----------------------------------------------

def test_pcm_validation_rules(client):
    bid = _create(client, "pcm-bc")

    # 空载荷
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={"block_index": 0, "pcm_base64": "", "is_sentence_end": False},
    )
    assert r.status_code in (400, 422)

    # 奇数字节
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={"block_index": 0, "pcm_base64": base64.b64encode(b"abc").decode(),
              "is_sentence_end": False},
    )
    assert r.status_code == 400

    # 超过 1 秒（32002 字节）
    too_long = base64.b64encode(b"\x00\x00" * 16001).decode()
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={"block_index": 0, "pcm_base64": too_long,
              "is_sentence_end": False},
    )
    assert r.status_code == 400

    # 合法边界：恰好 1 秒
    one_sec = base64.b64encode(b"\x00\x00" * 16000).decode()
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={"block_index": 0, "pcm_base64": one_sec,
              "is_sentence_end": True},
    )
    assert r.status_code == 200
    assert r.json()["duration_ms"] == 1000


def test_upload_duplicate_and_seal_mismatch(client):
    bid = _create(client, "dup-bc")
    _upload(client, bid, 0)
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={"block_index": 0, "pcm_base64": tone_b64(),
              "is_sentence_end": False},
    )
    assert r.status_code == 409

    r = client.post(
        f"/broadcasts/{bid}/seal", json={"expected_blocks": 5}
    )
    assert r.status_code == 409

    assert client.post(f"/broadcasts/{bid}/seal", json={}).status_code == 200
    # 封口后拒绝上传
    r = client.post(
        f"/broadcasts/{bid}/blocks",
        json={"block_index": 1, "pcm_base64": tone_b64(),
              "is_sentence_end": False},
    )
    assert r.status_code == 409


def test_missing_block_gap_then_fill_continues(client):
    bid = _create(client, "gap-bc")
    _upload(client, bid, 0)
    _upload(client, bid, 2)  # 跳号上传允许，缺块 1
    _seal(client, bid)
    assert _pull(client, bid, "r0").json()["seq"] == 0
    w = _pull(client, bid, "r1").json()
    assert w["status"] == "waiting" and w["last_seq"] == 0
    # 封口后不能补传 → 新开一个播出演示补传续播
    bid2 = _create(client, "gap-bc2")
    _upload(client, bid2, 0)
    assert _pull(client, bid2, "g0").json()["seq"] == 0
    assert _pull(client, bid2, "g1").json()["status"] == "waiting"
    _upload(client, bid2, 1)
    body = _pull(client, bid2, "g1").json()  # 同请求号首次领到
    assert body["status"] == "audio" and body["seq"] == 1


# ---------- 重启持久化 ----------------------------------------------------

def test_restart_replays_same_bytes_and_seq(client_factory):
    # 第一个进程：建播出、上传、挂更正、封口、领首块
    client = client_factory()
    bid = "restart-bc"
    _create(client, bid)
    _upload(client, bid, 0, end=True)
    r = client.post(
        f"/broadcasts/{bid}/corrections",
        json={"after_index": 0,
              "blocks": [{"block_index": 0, "pcm_base64": tone_b64(700, 70)}]},
    )
    assert r.status_code == 200
    _seal(client, bid)

    before = _pull(client, bid, "persist-req").json()
    assert before["status"] == "audio" and before["seq"] == 0

    # 模拟重启：先关旧进程（释放 SQLite 连接），再用同一库文件起新进程
    client.__exit__(None, None, None)
    client2 = client_factory()

    # 重启后游标仍停在"待播更正"阶段
    state0 = client2.get(f"/broadcasts/{bid}").json()
    assert state0["next_phase"] == "correction"
    assert state0["next_seq"] == 1

    replay = client2.post(
        f"/broadcasts/{bid}/pull", json={"request_id": "persist-req"}
    ).json()
    assert replay["status"] == "audio"
    assert replay["seq"] == before["seq"] == 0
    assert replay["pcm_base64"] == before["pcm_base64"]

    nxt = client2.post(
        f"/broadcasts/{bid}/pull", json={"request_id": "after-restart"}
    ).json()
    assert nxt["kind"] == "correction" and nxt["seq"] == 1

    # 更正整条领完后接回主节目
    state = client2.get(f"/broadcasts/{bid}").json()
    assert state["next_phase"] == "main"
    assert state["next_main_index"] == 1
    assert state["next_seq"] == 2


# ---------- 并发：受理先后 -----------------------------------------------

def test_multiple_corrections_ordered_by_anchor_then_submission(client):
    bid = _create(client, "multi-corr")
    for i in range(4):
        _upload(client, bid, i, end=True)

    # 乱序提交：先锚块2，再锚块0，再锚块1
    for anchor in (2, 0, 1):
        r = client.post(
            f"/broadcasts/{bid}/corrections",
            json={"after_index": anchor,
                  "blocks": [{"block_index": 0, "pcm_base64": tone_b64(600 + anchor, 50)}]},
        )
        assert r.status_code == 200
    _seal(client, bid)

    schedule = []
    n = 0
    while True:
        body = _pull(client, bid, f"q{n}").json()
        n += 1
        if body["status"] != "audio":
            assert body["status"] == "ended"
            break
        if body["kind"] == "correction":
            schedule.append(("C", body["correction_id"]))
        else:
            schedule.append(("M", body["block_index"]))

    # 每个主块后跟其更正
    assert [k for k, _ in schedule] == [
        "M", "C", "M", "C", "M", "C", "M"
    ]
    correction_anchors = [
        c["after_index"] for c in client.get(f"/broadcasts/{bid}").json()["corrections"]
    ]
    # 受理顺序保留在事件流水里（2 → 0 → 1）
    assert correction_anchors == [2, 0, 1]


def test_unsealed_never_ends_even_when_all_uploaded_consumed(client):
    bid = _create(client, "unsealed")
    _upload(client, bid, 0)
    assert _pull(client, bid, "u0").json()["status"] == "audio"
    # 没封口：即使已传块全领完，也只能 waiting（可能还有后续块）
    body = _pull(client, bid, "u1").json()
    assert body["status"] == "waiting"
    _seal(client, bid)
    assert _pull(client, bid, "u2").json()["status"] == "ended"


def test_concurrent_pulls_are_serialized_and_complete(client):
    bid = "conc-bc"
    _create(client, bid)
    for i in range(20):
        _upload(client, bid, i, ms=20)
    _seal(client, bid)

    # TestClient 基于 portal，直接用线程池并发打请求
    from concurrent.futures import ThreadPoolExecutor

    def do(req: str):
        return _pull(client, bid, req).json()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(do, [f"c-{i:02d}" for i in range(20)]))

    seqs = sorted(r["seq"] for r in results)
    assert seqs == list(range(20))  # 无重复无跳号
    assert all(r["status"] == "audio" for r in results)


def test_withdraw_races_with_first_pull(client):
    """撤回与领块并发：必有一个先受理，结果只能是两种一致状态之一。"""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    bid = "race-bc"
    _create(client, bid)
    _upload(client, bid, 0)
    _seal(client, bid)

    gate = threading.Event()

    def pull():
        gate.wait()
        return "pull", _pull(client, bid, "race-req").status_code

    def withdraw():
        gate.wait()
        return "withdraw", client.post(
            f"/broadcasts/{bid}/withdraw", json={}
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(pull)
        f2 = pool.submit(withdraw)
        gate.set()
        outcomes = dict([f1.result(), f2.result()])

    pull_code = outcomes["pull"]
    wd_code = outcomes["withdraw"]
    # 情况 A：撤回先受理 → 领块 410，撤回 200
    # 情况 B：领块先受理 → 领块 200，撤回 409
    assert (pull_code, wd_code) in {(410, 200), (200, 409)}
    state = client.get(f"/broadcasts/{bid}").json()
    if wd_code == 200:
        assert state["withdrawn"] is True
    else:
        assert state["withdrawn"] is False
