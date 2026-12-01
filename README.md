# 社区电台播出服务（插播更正 · 断点续播）

FastAPI + SQLite 实现的广播播出接口：节目逐块上传，更正整条插播在句末之后，
播出机凭请求号领块；同请求号重放原字节与原序号，重启后依然成立。
更正支持旧 JSON（Base64 块数组）与新的 **WAV 整文件流式上传**两种提交方式。

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 节目逐块上传，带序号和句末标记 | `POST /broadcasts/{id}/blocks`，`block_index` 从 0 起，`is_sentence_end` 标记句末 |
| 更正一次传齐（旧 JSON 方式照用） | `POST /broadcasts/{id}/corrections`，整批校验、整批入库，任一音块不合法则整次不受理 |
| 导播直接上传 16 kHz/16 bit/单声道 PCM WAV 作为更正 | `POST /broadcasts/{id}/corrections/wav`（multipart 表单字段 `after_index` + `file`），锚定主节目句末块 |
| 按 1 秒切块、保留原样点、末块可不足 1 秒、只有末块标句末 | `app/wav.py` 流式解析：不重采样，每 32000 字节（1 秒）切一块；末块为余数，且仅末块 `is_sentence_end=true` |
| 长录音额外内存不随长度增长 | 解析器只持有有界滚动缓冲（头部 ≤ 8 KiB、凑块 PCM < 2 块），每块立即写 SQLite 暂存表；HTTP 层 `UploadFile` 亦为磁盘缓冲，64 KiB 分段读取 |
| 播出机无须等录音接收/校验/入库即可继续领块 | 接收阶段不持有播出锁、不写正式更正表；挂接瞬间才取锁做最终裁决 |
| 整份录音验完才能挂接；挂接时句末已领出或已有更正则整条退回 | 挂接在锁内统一裁决：锚点不存在 404、非句末 400、已有更正/已领出 409；退回删除全部暂存 |
| 空录音、格式不符、音频截断整条退回 | RIFF/WAVE 魔数、fmt（PCM=1/16 kHz/16 bit/单声道）、data 尺寸与 RIFF 尺寸逐项校验；失败 400，不留待播更正 |
| 退回不新增待播更正，尚未领出且空着的句末可重传 | 暂存表随退回删除，不占用句末名额；同锚点随后可重新上传 |
| 已受理录音按原流程插播并接回主节目 | 挂接后写入既有 `corrections` / `correction_blocks`，播出状态机零改动 |
| 重启后还能领剩余音块 | 游标、回执、更正块全部持久化；崩溃在接收阶段的暂存由重启清理（从未受理），已受理更正续领不受影响 |
| 音块 ≤ 1 秒、16 kHz/16 bit/单声道 PCM，存入 SQLite | `app/pcm.py` 校验（空/奇数长度/超 32000 字节拒绝），PCM 以 BLOB 存 SQLite |
| 凭请求号领下一块，返回音块和连续播出序号 | `POST /broadcasts/{id}/pull`；全局 `seq` 从 0 起连续，主节目与更正统一编号 |
| 更正按提交顺序插在节目句末，每处至多一条 | 锚点为句末块 `after_index`，UNIQUE 约束保证每处一条；多更正按锚点位置、再按受理顺序播出 |
| 整条领完再接回主节目 | 更正内部块顺序领取，最后一块发出后游标切回主节目原位置 |
| 首块领取前可撤回，领块和撤回按受理先后处理 | 每播出一把 `asyncio.Lock` + `BEGIN IMMEDIATE` 事务；已发出任意音块后撤回返回 409 |
| 下载未结束也可领后续块或撤回 | 锁/事务只覆盖"决策+落库"，提交后才返回字节，下载期间不持锁 |
| 缺块报等待，进度照旧 | 返回 `status=waiting` 与 `last_seq`；不写回执、不绑定请求号、不推进游标 |
| 每个请求号只在首次领到音块时推进进度 | `deliveries` 表以 `(broadcast_id, request_id)` 为主键，重放走原记录，进度不变 |
| 重启后同号领回原字节和序号 | 回执 BLOB 与游标全部持久化；测试 `test_restart_replays_same_bytes_and_seq` 关进程重开验证 |
| Docker Compose 启动，/docs 演示 | `docker compose up --build` 后访问 `http://localhost:8000/docs`，WAV 接口可直接选文件上传 |

### 关键语义

- **序号体系**：主节目块序号 `block_index` 与全局播出序号 `seq` 均从 **0** 开始。
- **更正锚点**：`after_index` 必须是已上传且 `is_sentence_end=true` 的主块；
  该句末块播出之后、下一个主块之前，整条更正插入。
- **WAV 切块规则**：服务端按字节顺序每 32000 字节（1.0 秒）切一块，原样保留样点；
  最后一块可以不足 1 秒，且**只有末块**带句末标记。例如 2.5 秒录音 → 3 块
  （1000ms / 1000ms / 500ms，仅第 3 块 `is_sentence_end=true`）。
- **WAV 接收与挂接两阶段**：接收阶段音频块只进 `correction_uploads(_blocks)`
  暂存表，对播出机不可见、不占句末名额、不阻塞领块；整份 WAV 校验通过后才在
  播出锁内做挂接裁决。任一步失败（空录音 / 格式不符 / 截断 / 锚点已领出 /
  已有更正）都整条退回并清空暂存，空着的句末可立即重传。
- **更正时效**：锚点句末块已被播出机领出（写入 `deliveries`）后再提交，
  返回 409，避免改写已播内容。
- **封口**：`POST /broadcasts/{id}/seal` 声明节目上传完毕。未封口时即使已传块全部领完，
  也只返回 `waiting`（可能还有后续块）；封口且主节目与全部更正领完才返回 `ended`。
- **撤回**：仅在该播出尚未发出任何音块时允许；撤回幂等，撤回后一切写操作 410、领块 410。
- **请求号作用域**：按播出隔离，不同播出可复用同一请求号。

## 2. 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/broadcasts` | 建播出（可自带 `broadcast_id`） |
| POST | `/broadcasts/{id}/blocks` | 上传一个主节目 PCM 块 |
| POST | `/broadcasts/{id}/corrections` | 整批提交一条更正（JSON/Base64，锚定句末块） |
| POST | `/broadcasts/{id}/corrections/wav` | 流式上传 WAV 更正（multipart：`after_index` + `file`） |
| POST | `/broadcasts/{id}/seal` | 封口（可选校验块总数） |
| POST | `/broadcasts/{id}/withdraw` | 首块前撤回 |
| POST | `/broadcasts/{id}/pull` | 领块：`audio` / `waiting` / `ended` |
| GET  | `/broadcasts/{id}` | 播出状态与游标 |
| GET  | `/broadcasts/{id}/events` | 受理事件流水（核对受理先后，含 WAV 退回原因） |
| GET  | `/events` | 全局事件流水 |

### WAV 上传请求示例（curl）

```bash
# 锚定主节目句末块 3；服务端按 1 秒切块，末块可不足 1 秒
curl -X POST "http://localhost:8000/broadcasts/bc-1/corrections/wav" \
  -F "after_index=3" \
  -F "file=@correction.wav;type=audio/wav"
```

成功响应：

```json
{
  "status": "ok",
  "correction_id": 2,
  "upload_id": "up-9f2c...",
  "after_index": 3,
  "blocks": 3,
  "pcm_bytes": 80000,
  "duration_ms": 2500
}
```

退回响应（HTTP 400/404/409，不新增待播更正）：

```json
{"detail": "音频截断：data 子块声明 200 字节尚未传完"}
```

`pull` 响应（`audio`）示例：

```json
{
  "status": "audio",
  "request_id": "req-003",
  "seq": 2,
  "kind": "correction",
  "block_index": 0,
  "is_sentence_end": false,
  "correction_id": 1,
  "duration_ms": 150,
  "pcm_base64": "...."
}
```

## 3. 本地运行（Docker）

```bash
docker compose up --build
# 打开交互文档
open http://localhost:8000/docs      # Linux: xdg-open ...
# 健康检查
curl http://localhost:8000/
```

SQLite 数据文件位于命名卷 `radio-data`（容器内 `/data/radio.db`），重启容器数据保留。
Compose 固定 **单 uvicorn worker**：进程内按播出加锁，配合 SQLite 写事务保证受理顺序。

## 4. 本地运行（无 Docker）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
RADIO_DB_PATH=./data/radio.db uvicorn app.main:app --port 8000
```

## 5. 一键演示与自测

演示脚本只用标准库，会造 PCM 正弦音与 WAV 文件、上传、分别用 JSON / WAV
两种方式挂更正、领块并断言播出顺序、重放请求号、演示 waiting、撤回与 WAV 退回：

```bash
python scripts/demo.py http://127.0.0.1:8000
```

自测套件（含重启持久化、并发受理、PCM 边界、WAV 流式切块、有界内存、
截断退回、领块抢先、重启清理等 42 个用例）：

```bash
pip install -r requirements.txt pytest httpx python-multipart
PYTHONPATH=. pytest tests/ -q
```

## 6. 目录结构

```
app/
  main.py       FastAPI 路由与应用工厂（含 WAV multipart 接口）
  service.py    播出领域服务（状态机、事务、并发锁、WAV 两阶段挂接）
  db.py         SQLite 连接与建表（WAL，含 WAV 暂存表）
  wav.py        有界内存的流式 WAV 解析器（按 1 秒切块）
  pcm.py        PCM 约束与校验
  schemas.py    Pydantic 模型
scripts/demo.py 端到端演示（标准库，含手写 multipart WAV 上传）
tests/          pytest 套件与夹具
Dockerfile / docker-compose.yml / requirements.txt
```

## 7. 并发与持久化设计

- 单 worker 事件循环 + 每播出 `asyncio.Lock`：同播出的上传/更正/撤回/领块严格串行，
  锁获取顺序即 HTTP 受理顺序；不同播出互不阻塞。
- **WAV 接收不持锁**：长录音的流式接收与落库发生在播出锁之外，播出机领块
  全程不被阻塞；只有整份验完后的挂接裁决进入锁，与领块按受理先后竞争。
- 写事务一律 `BEGIN IMMEDIATE`，WAL 模式下读写不互斥、写入串行，崩溃后事务原子回滚。
- WAV 暂存块每块独立自动提交，解析器不累积音频；进程崩溃留下的 `receiving`
  暂存在重启时清理（它们从未受理，不占句末名额）。
- 领块在**同一事务**内写回执、推进游标并记事件，提交后才序列化响应体，
  因此慢客户端下载不会卡住后续请求。
- `deliveries` 同时保存请求号、序号与 PCM BLOB，重放与重启都不需要重算状态机。
