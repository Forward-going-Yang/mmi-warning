# 手动驱动全链路（不用脚本也能跑）

状态：可用 | 版本：1.0 | 更新：2026-11-25 | 责任人：研发组

本文件让你不用任何封装脚本，直接用 curl / python 一条条把链路走通。每跳都给出：**发给谁、发什么、期望返回、失败了看哪**。

相关文档：[api-contract.md](api-contract.md) · [edge-deployment.md](edge-deployment.md) · [demo-flow.md](demo-flow.md)

## 0. 链路与地址

```
模拟节点/开发机         边缘 wscf-node(.156)           判断机 xb(.142)
192.168.1.177  --HTTP-->  192.168.1.156:8765  --HTTP-->  192.168.1.142:8080
（你的开发机）            edge.ingest_server              wscf-api
                               |                              |
                          KWS + AED + ASR(SenseVoice)     黑话 + 词表 + 三员投票
                          + 情绪(基线偏离)                 分级 + 线索
                          加密缓存 7 天                    |
                                                  portal .156:8501 / 8502
```

| 跳 | 谁发给谁 | 协议 | 地址 |
|---|---|---|---|
| 1 | 节点 -> 边缘 | HTTP POST JSON（音频 base64） | `http://192.168.1.156:8765/v1/node/audio` |
| 2 | 边缘内部 | - | KWS + AED + ASR/情绪，加密落盘 |
| 3 | 边缘 -> 判断机 | HTTP POST JSON（事件契约） | `http://192.168.1.142:8080/v1/events` |
| 4 | 你 -> 判断机 | HTTP GET | `http://192.168.1.142:8080/v1/clues` |
| 5 | 浏览器 -> portal | HTTP | `http://192.168.1.156:8501` |

## 1. 前置：确认三件事

```bash
# 1) 边缘识别服务在跑（节点音频的接收端）
curl -s http://192.168.1.156:8765/health
# 期望 {"ok":true,"data":{"status":"ok",...}}

# 2) 判断机在跑，各模型就绪
curl -s http://192.168.1.142:8080/v1/health
# 期望 ready=true，llm/vector/db 等 true

# 3) 两段测试音频在边缘上存在
ssh wscf@192.168.1.156 'ls -l ~/wscf/demo-inputs/audio/*.wav'
```

任一项失败：边缘看 [edge-deployment.md](edge-deployment.md)，中心看 [runbook.md](runbook.md)。

## 2. 启动边缘接入服务

### 2.1 用 systemd（生产形态）

```bash
ssh wscf@192.168.1.156 'sudo systemctl status wscf-edge-ingest'
ssh wscf@192.168.1.156 'sudo systemctl restart wscf-edge-ingest'
ssh wscf@192.168.1.156 'journalctl -u wscf-edge-ingest -f'
```

### 2.2 前台跑（排查用）

```bash
ssh wscf@192.168.1.156 'set -a; . ~/.config/wscf/edge.env; set +a; cd ~/wscf && python3 -m edge.ingest_server --config edge.yaml'
```

> 必须带密钥环境变量，否则会拒绝启动并提示生成方法。监听端口由 `edge.yaml` 的 `ingest.port` 决定（默认 8765）。

## 3. 第 1 跳：模拟节点发音频给边缘

### 3.0 在开发机上跑（最省事，推荐）

脚本 `scripts/send_node_audio.py` 放在**开发机**上，测试音频也放开发机，直接发给边缘。零第三方依赖（只用 Python 标准库），开发机不需要装 numpy/soundfile/requests。

```bash
# 默认发 demo-inputs/audio/demo-anomaly.wav 到 192.168.1.156:8765
python3 scripts/send_node_audio.py

# 指定自己的音频
python3 scripts/send_node_audio.py --file ~/我的录音.wav

# 只算能量和报文大小，不发送
python3 scripts/send_node_audio.py --file 测试.wav --dry-run

# 换边缘地址 / 换节点号 / 调门限 / 重复发
python3 scripts/send_node_audio.py --edge http://192.168.1.156:8765 --node cell-03-bed-02 --threshold-db -40 --repeat 3
```

**改默认路径**：打开脚本顶部改这一行即可，不用每次敲参数。

```python
DEFAULT_AUDIO = "demo-inputs/audio/demo-anomaly.wav"
```

脚本会自动处理三件事：

| 能力 | 说明 |
|---|---|
| 格式规整 | 立体声自动混单、任意采样率线性重采样到 16 kHz、16-bit PCM 打包 |
| 能量门限 | 算 RMS dBFS，低于 `--threshold-db`（默认 -45）就当作节点未越限，不上传 |
| 结果解读 | 打印关键词命中表、声学事件、并解释 `events` / `reported` 的含义 |

**实测输出**（开发机 192.168.1.177 → 边缘 192.168.1.156）：

```
音频: demo-inputs/audio/demo-anomaly.wav
原始: 16000 Hz / 1 声道 / 16-bit / 6400 ms
RMS 能量: -22.03 dBFS（节点门限 -45.00 dBFS）
报文: 266.9 KB（其中音频 base64 266.7 KB）
[发送] POST http://192.168.1.156:8765/v1/node/audio（node=cell-07-bed-01）
[返回] 耗时 3577.3 ms
HTTP 200  accepted=True  segments=1  events=1  reported=1
  关键词命中：4 条
    词               置信度  offset_ms
    救命            0.800        860
    别打了           0.800       2160
    来人            0.800       3360
    别打了           0.800       5360
  结论：已上报中心，去查线索：curl -s http://192.168.1.142:8080/v1/clues?limit=3
```

换成正常音频：

```
HTTP 200  accepted=True  segments=1  events=0  reported=0
  关键词命中：0 条
  结论：边缘两路都没命中，只加密留档、未上报（属正常，不是故障）
```

脚本自带三类错误提示：

| 情况 | 提示 |
|---|---|
| 文件不存在 | 列出三种处理方式（改路径 / 从中心 scp / 自己录音转 wav） |
| 不是 wav | 指出 RIFF 头缺失，并给出 ffmpeg 转换命令 |
| 连不上边缘 | 列五步排查（服务状态 / 端口 / curl / 地址 / 白名单） |

> 报文约 267 KB（base64 后有 1/3 膨胀）。4 秒片段约 170 KB，局域网无压力；弱网环境建议关掉 `WSCF_UPLOAD_AUDIO`。

### 3.1 在边缘机上跑（备选）

```bash
# 在边缘机上执行
ssh wscf@192.168.1.156 'cd ~/wscf && python3 scripts/simulate_node.py \
  --file demo-inputs/audio/demo-anomaly.wav \
  --edge http://127.0.0.1:8765 \
  --node cell-07-bed-01 \
  --timeout 180'
```

脚本会先算 RMS 能量（模拟节点阈值判断），再上传，并打印返回的关键词/声学事件命中。

### 3.2 不用脚本，直接 curl

音频必须 **16 kHz 单声道 16-bit WAV**。先转 base64：

```bash
# 在任意能读到该 wav 的机器上
B64=$(base64 -w0 demo-anomaly.wav)
```

再发：

```bash
curl -s -X POST http://192.168.1.156:8765/v1/node/audio \
  -H 'Content-Type: application/json' \
  -d @- <<JSON
{
  "node_id": "cell-07-bed-01",
  "ts": 1795600000000,
  "energy_db": -22.03,
  "sample_rate": 16000,
  "channels": 1,
  "audio_format": "wav",
  "audio_b64": "${B64}",
  "meta": {"room": "cell-07"}
}
JSON
```

### 3.3 期望返回

```json
{
  "ok": true,
  "data": {
    "accepted": true,
    "node_id": "cell-07-bed-01",
    "segments": 1,
    "events": 1,
    "kws": [
      {"word": "救命", "conf": 0.8, "offset_ms": 860},
      {"word": "别打了", "conf": 0.8, "offset_ms": 2160}
    ],
    "aed": [],
    "reported": 1
  },
  "error": null
}
```

| 字段 | 含义 | 怎么读 |
|---|---|---|
| `kws` | 关键词命中（边缘 KWS） | 有内容说明关键词那一路通了 |
| `aed` | 声学事件命中（尖叫/撞击/玻璃/金属摩擦） | 需要真实录音才会触发，见 §7 |
| `events` | 本次生成的事件条数 | 0 表示两路都没命中，只加密留档 |
| `reported` | 成功上报中心的条数 | **0 但 events>0 说明中心不可达**，去查第 3 跳 |

### 3.4 实测耗时（重要）

| 音频时长 | 处理耗时（实测） | 说明 |
|---|---|---|
| 5.4 s（正常，无命中） | **0.56 s** | 没有命中就直接返回 |
| 6.4 s（异常，4 条关键词命中） | **3.67 s** | 含 KWS 全片流式 + AED 多窗 + 加密落盘 + 上报 |

> 实测数据来自系统启动的 `wscf-edge-ingest` 服务（模型已预热）。首次冷启动或模型未驻留时会明显更慢（曾观测到 18 秒），所以 `simulate_node.py` 默认超时 15 秒仍可能偏紧，建议显式加 `--timeout 180`。

> 架构文档里写的「边缘识别 0.5~1 秒」是目标值，当前 CPU 实测为 1~4 秒量级。

## 4. 第 2 跳：边缘识别（自动，看日志）

```bash
ssh wscf@192.168.1.156 'tail -f ~/wscf/logs/edge-ingest.log'
```

期望看到：

```
INFO edge.kws KWS 命中: 救命 offset≈860 ms conf=0.80
INFO edge.kws KWS 命中: 别打了 offset≈2160 ms conf=0.80
INFO edge.cache 片段落盘: clip_ref=BOX01/20261125/183251_001.wav
INFO __main__ INGEST node=cell-07-bed-01 kws=4 aed=0 events=1 reported=1 status=200
```

## 5. 第 3 跳：边缘上报中心（自动，看中心日志）

```bash
ssh xb 'journalctl -u wscf-api -n 20 --no-pager | grep events'
# 期望  "POST /v1/events HTTP/1.1" 201 Created
```

判断机收到后：事件已带边缘 `text`（ASR）与 `emotion`，直接做黑话检索 → 词表/语义 → 三员投票 → 分级；缺 text 时本地 ASR 兜底。

## 6. 第 4 跳：查结果（你自己发请求）

### 6.1 查最新线索

```bash
curl -s 'http://192.168.1.142:8080/v1/clues?limit=3' | python3 -m json.tool | head -40
```

关注字段：`clue_id`、`level`（1/2/3）、`confidence`、`risk_dir`、`status`。

### 6.2 查某条线索的证据（含转写原文）

```bash
curl -s http://192.168.1.142:8080/v1/clues/C-000025 | python3 -m json.tool
```

`evidence` 里会有这几类（实测）：

```
[acoustic/emotion]  声学情绪模型判定为…
[text/transcript]   整句转写：「救命啊，别打了，快来人，求求你们别打了。」   <-- 转文字在这里
[text/keyword]      边缘关键词「救命」命中，置信度 0.90。
[text/keyword]      转写文本命中显式危险表述「救命」，疑似存在风险迹象。
```

### 6.3 直接按事件查

```bash
ssh xb 'python3 -c "import sqlite3;c=sqlite3.connect(\"/home/xb/wscf/data/wscf.db\");[print(r) for r in c.execute(\"select event_id,type,trigger,node_id from events order by ts desc limit 5\")]"'
```

## 7. 第 5 跳：可视化

### 7.1 两个看板：实时 / 历史

打开 portal：后台 `http://192.168.1.156:8501`（需登录 900001/123456），大屏 `http://192.168.1.156:8502`（免登录）。

| 入口 | 看什么 | 用途 |
|---|---|---|
| 后台 · 犯人/线索 | 线索级别、证据、三员投票、复核 | 复盘、审计、查旧线索 |
| 后台 · 设备管理 | 设备/基线/绑定关系 | 校准与运维 |
| 大屏 8502 | 三栏：犯人与消息、实时转写、预警 | 演示时看新消息实时出现 |

> 旧 Streamlit 看板（`wscf-console`，8501）已停用，portal 接管 8501/8502。

### 7.2 实时看板

浏览器打开 `http://192.168.1.156:8501`：

| 区块 | 看什么 |
|---|---|
| 线索列表 | 级别徽标（L1 红 / L2 琥珀 / L3 绿）、置信度、风险方向、状态 |
| 证据区 | transcript / keyword / emotion 各类证据 |
| 三员投票 | 语义侧 / 感知侧 / 交叉盲审的判定与理由 |
| 台账 | 线索创建、复核、关闭记录 |
| 复核 | 提交处置结论，回写状态 |

### 7.3 导出 HTML 报告

```bash
ssh xb 'cd ~/wscf && ~/wscf/.venv/bin/python scripts/make_report.py --out demo-inputs/report.html'
# 拉回本地
# 或直接在中心用浏览器打开 file:///home/xb/wscf/demo-inputs/report.html
```

报告含：L1/L2/L3 计数卡、线索明细表、台账最近 30 条。

## 8. 两段音频对照（演示核心）

| 步骤 | 命令 | 期望 |
|---|---|---|
| 基线 | `curl -s '.../v1/clues?limit=1'` | 记下 `total` |
| 正常 | `simulate_node.py --file demo-normal.wav` | `events=0 reported=0`，线索数不变 |
| 异常 | `simulate_node.py --file demo-anomaly.wav` | `events>=1 reported>=1`，线索数 +1~2 |
| 分级 | 查线索详情 | 救命 → L1/high；来人 → L3/low |

实测（2026-11-25，经节点→边缘→中心完整链路）：

| 步骤 | 线索总数 | 返回 |
|---|---|---|
| 起始 | 45 | - |
| A 正常音频 | **45**（不变） | `events=0 reported=0`，耗时 0.56 s |
| B 异常音频 | **46**（+1） | `events=1 reported=1`，耗时 3.67 s |

新增线索 C-000046：`level=1`、`confidence=high`，三员投票全部 `support`，`is_conclusion=false`，证据含：

```
[text/keyword]     边缘关键词「救命」命中，置信度 0.80。
[text/keyword]     边缘关键词「别打了」命中，置信度 0.80。
[text/keyword]     边缘关键词「来人」命中，置信度 0.80。
[text/transcript]  整句转写：「救命啊，别打了，快来人，求求你们别打了。」
[acoustic/emotion] 声学情绪模型判定为开心（happy，置信度 0.99），疑似存在情绪异常。
[text/keyword]     转写文本命中显式危险表述「救命」，疑似存在风险迹象。
```

## 9. 排查表

| 现象 | 大概率原因 | 处理 |
|---|---|---|
| 节点请求超时 | 识别耗时 10-20 秒 | 加 `--timeout 180` |
| 返回 400 `E_BAD_AUDIO` | 不是 16k 单声道 | `ffmpeg -i in.wav -ar 16000 -ac 1 out.wav`（或在有声卡机器用 `record.py`） |
| 返回 403 | 来源 IP 不在白名单 | 改 `edge.yaml` 的 `ingest.allow_cidrs` |
| `events=0` 一直无命中 | 音频里没有关键词 | `--verbose` 看 KWS 日志；或降低 `kws.keywords_threshold`（0.25 → 0.15） |
| `reported=0` 但 `events>0` | 边缘连不上中心 | 中心执行 `curl /v1/health`；查 ufw 是否放行 8080；查 `center_url` |
| 中心没有转写证据 | 未开启音频上传 | 见 §10 |
| 看板打不开 | portal 未启动 | `ssh wscf@192.168.1.156 'systemctl status wscf-portal-admin'` |

## 10. 让中心能转写：开启音频上传

默认边缘只传事件元数据（省流量），音频留在边缘加密缓存，中心拿不到就没法转写。需要转写时打开开关：

```bash
# 在边缘服务单元里加环境变量（或运行前 export）
export WSCF_UPLOAD_AUDIO=1
```

打开后事件会带 `audio.data_b64`，中心落盘并自动 ASR 转写，证据里出现 `etype=transcript` 项。

> 代价：单次上报体积从几百字节涨到约 200-300 KB（4 秒片段）。弱网或大批量场景建议按需开启。
