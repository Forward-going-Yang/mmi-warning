# 使用手册（usage）

状态：已交付 | 版本：1.1 | 更新：2026-11-25 | 责任人：实施组

相关文档：[api-contract.md](api-contract.md)（接口唯一权威）· [app-structure.md](app-structure.md)（代码结构与运行方式）· [deployment.md](deployment.md)（安装与启动参数）· [runbook.md](runbook.md)（故障排查）· [server-baseline.md](server-baseline.md)（服务器现状）· [adr/0001-llm-model-and-runtime.md](adr/0001-llm-model-and-runtime.md)（模型与显存约束）

本文件讲日常怎么用：起服务、调接口、看看板、跑演示、换模型/词库、常见使用问题。安装与参数推导不在此重复。

## 0. 当前部署形态

- 代码在 `~/wscf`，是 git 仓库（2026-11-25 16:24 落到服务器，HEAD `23f06df`）：`app/`、`config/`、`scripts/`、`demo-inputs/`、`docs/`、`data/`、`logs/`。
- 服务：`vllm` 由 systemd 管理（`vllm.service`）；`center-api`（8080）与 `console`（8501）**目前没有 systemd 单元**，是手动或 `tmux` 里启动的。要开机自启用 §2.5 的模板。
- 配置：模板是仓库根的 `config.yaml.example`；**服务器当前实际用的是 `config/config.yaml`**（模型目录已改成绝对路径）。程序按 `WSCF_CONFIG` 环境变量找配置，找不到再按 CWD 找 `config.yaml`，都没有就用内置默认值。所以启动时必须写 `WSCF_CONFIG=config/config.yaml`，否则配置等于没读。
- 另一种等价做法是把 `config.yaml.example` 复制成仓库根 `config.yaml`（app-structure.md §6.1 的写法），程序默认就会读它。**两种只选一种，不要两份配置同时存在**，否则会「改了 A 生效的是 B」。
- 服务状态随时在变（有人重启 vllm、有人重启 8080）。判断依据永远是 §1.2 一键检查的当次输出，不要凭上一次的印象。

## 1. 启动前置条件

### 1.1 清单

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 1 | GPU 驱动 | `nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader` | RTX 5060 / 620.73.04 / 8151 MiB |
| 2 | vllm 服务 | `systemctl is-active vllm` | `active` |
| 3 | 推理接口 | `curl -s http://127.0.0.1:8000/v1/models` | 返回 JSON，含 `"max_model_len":2048` |
| 4 | LLM 权重 | `ls ~/wscf/models/qwen2.5-7b-instruct-awq/*.safetensors` | 2 个分片，目录约 5.2G |
| 5 | CPU 侧模型 | `ls -d ~/wscf/models/{SenseVoiceSmall,emotion2vec_plus_base,bge-m3}` | 三个目录都在 |
| 6 | venv | `~/wscf/.venv/bin/python -V` | Python 3.12.16 |
| 7 | 依赖 | `~/wscf/.venv/bin/python -c 'import torch;print(torch.__version__)'` | 2.14.0+cu130 |
| 8 | 业务代码 | `ls ~/wscf/app/main.py ~/wscf/app/console.py` | 存在 |
| 9 | 配置文件 | `ls ~/wscf/config/config.yaml` | 存在（启动时用 `WSCF_CONFIG` 指它） |
| 10 | 端口 | `ss -lnt \| grep -E ':(8000\|8080\|8501)\b'` | 8000 由 vllm 占；8080/8501 由业务服务占（演示前必须都在听） |
| 11 | 防火墙 `[sudo]` | `sudo ufw status verbose` | active，22/8080/8501 对内网段放行 |
| 12 | 资源 | `df -h /`、`free -g`、`nvidia-smi` | 根分区可用 > 50G；显存约 6.1 GiB 属正常 |

### 1.2 一键检查（在中心执行；全部只读，无需 sudo）

```bash
cat > /tmp/wscf-precheck.sh <<'SCRIPT'
#!/usr/bin/env bash
set -u
FAIL=0
ok(){ printf '  [ OK ] %s\n' "$*"; }
bad(){ printf '  [FAIL] %s\n' "$*"; FAIL=1; }
info(){ printf '  [ .. ] %s\n' "$*"; }

echo '[1/9] GPU'
if nvidia-smi -L >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,driver_version,memory.total,memory.used --format=csv,noheader | sed 's/^/         /'
  ok 'GPU 可识别'
else bad 'nvidia-smi 失败（驱动未装或掉驱动）'; fi

echo '[2/9] vLLM 单元'
systemctl is-active --quiet vllm && ok 'vllm.service active' || bad 'vllm.service 未 active'

echo '[3/9] 推理接口'
if curl -sf -m 5 http://127.0.0.1:8000/v1/models >/tmp/_m.json 2>/dev/null; then
  if grep -q '"max_model_len":2048' /tmp/_m.json; then ok '/v1/models 就绪，max_model_len=2048'; else bad '/v1/models 就绪但 max_model_len 不等于 2048'; fi
else bad '/v1/models 无响应（未启动或仍在加载，冷启约 30s）'; fi

echo '[4/9] 模型权重'
d=$HOME/wscf/models/qwen2.5-7b-instruct-awq
n=$(find "$d" -maxdepth 1 -name '*.safetensors' 2>/dev/null | wc -l)
sz=$(du -sh "$d" 2>/dev/null | cut -f1)
[ "$n" -ge 2 ] && ok "LLM 权重分片 $n 个，目录 $sz" || bad "LLM 权重缺失（$n 个 safetensors，目录 $d）"
for m in SenseVoiceSmall emotion2vec_plus_base bge-m3; do
  [ -d "$HOME/wscf/models/$m" ] && info "模型目录存在: $m" || info "模型目录缺失: $m（对应组件 health 会是 false）"
done

echo '[5/9] Python 环境'
if "$HOME/wscf/.venv/bin/python" -c 'import sys; sys.exit(0 if sys.version_info[:2]==(3,12) else 1)' 2>/dev/null; then
  ok "venv Python $("$HOME/wscf/.venv/bin/python" -V 2>&1 | awk '{print $2}')"
else bad 'venv 解释器不是 3.12 或不可用'; fi
tv=$("$HOME/wscf/.venv/bin/python" -c 'import torch;print(torch.__version__)' 2>/dev/null) && ok "torch $tv" || bad 'torch 导入失败'

echo '[6/9] 业务代码与配置'
for f in app/main.py app/console.py config/config.yaml; do
  [ -f "$HOME/wscf/$f" ] && ok "存在 $f" || bad "缺少 $f"
done
[ -w "$HOME/wscf/data" ] || [ -w "$HOME/wscf/config/data" ] && info '数据目录可写' || info '数据目录权限待确认'

echo '[7/9] 端口'
for p in 8000 8080 8501; do
  if ss -lnt 2>/dev/null | awk '{print $4}' | grep -q ":$p$"; then ok "端口 $p 已监听"; else
    case $p in 8000) bad '端口 8000 未监听（vllm 未起）';; *) info "端口 $p 未监听（业务服务尚未启动）";; esac; fi
done

echo '[8/9] 资源'
free -g | awk '/^Mem:/{printf "         内存 总 %sGB 可用 %sGB\n", $2, $7}'
df -h / | awk 'NR==2{printf "         磁盘 根分区 总 %s 已用 %s 可用 %s (%s)\n", $2, $3, $4, $5}'

echo '[9/9] 防火墙'
systemctl is-enabled --quiet ufw && ok 'ufw.service 开机自启 enabled' || bad 'ufw.service 未 enable（重启后规则不加载，见 runbook §3.6）'
grep -q '^ENABLED=yes' /etc/ufw/ufw.conf 2>/dev/null && ok 'ufw 运行时已启用（ENABLED=yes）' || bad 'ufw ENABLED 不是 yes'
for p in 22 8080 8501; do
  grep -q "dport $p " /etc/ufw/user.rules 2>/dev/null && ok "ufw 已放行 $p" || bad "ufw 未放行 $p"
done

echo
[ "$FAIL" -eq 0 ] && echo '结论：必检项全部通过' || echo '结论：存在 FAIL 项，按顺序处理（见 docs/runbook.md）'
exit $FAIL
SCRIPT
bash /tmp/wscf-precheck.sh; echo "exit=$?"
```

2026-11-25 16:3x 实测输出（vllm 在跑、业务服务刚重启时的形态）：

```
[1/9] GPU
         NVIDIA GeForce RTX 5060, 620.73.04, 8151 MiB, 6130 MiB
  [ OK ] GPU 可识别
[2/9] vLLM 单元
  [ OK ] vllm.service active
[3/9] 推理接口
  [ OK ] /v1/models 就绪，max_model_len=2048
[4/9] 模型权重
  [ OK ] LLM 权重分片 2 个，目录 5.2G
  [ .. ] 模型目录存在: SenseVoiceSmall
  [ .. ] 模型目录存在: emotion2vec_plus_base
  [ .. ] 模型目录存在: bge-m3
[5/9] Python 环境
  [ OK ] venv Python 3.12.16
  [ OK ] torch 2.14.0+cu130
[6/9] 业务代码与配置
  [ OK ] 存在 app/main.py
  [ OK ] 存在 app/console.py
  [ OK ] 存在 config/config.yaml
  [ .. ] 数据目录可写
[7/9] 端口
  [ OK ] 端口 8000 已监听
  [ .. ] 端口 8080 未监听（业务服务尚未启动）
  [ OK ] 端口 8501 已监听
[8/9] 资源
         内存 总 31GB 可用 27GB
         磁盘 根分区 总 938G 已用 28G 可用 862G (4%)
[9/9] 防火墙
  [ OK ] ufw.service 开机自启 enabled
  [ OK ] ufw 运行时已启用（ENABLED=yes）
  [ OK ] ufw 已放行 22
  [ OK ] ufw 已放行 8080
  [ OK ] ufw 已放行 8501

结论：必检项全部通过
exit=0
```

读法：`[FAIL]` 必处理；`[ .. ]` 是提示项。**演示前 8080/8501 必须是 `[ OK ] 已监听`**，出现 `[ .. ]` 说明业务服务没起。

### 1.3 从值班终端确认可达

接口与看板只对内网 192.168.1.0/24 放行，在**值班终端**（不是服务器本机）执行：

```bash
curl -s -m 5 http://192.168.1.142:8080/v1/health
curl -sI -m 5 http://192.168.1.142:8501 | head -1     # 期望 HTTP/1.1 200 OK
```

本机能通、外面不通 → 防火墙/网段（runbook §5.3）；本机也不通 → 服务没起（§2）。

## 2. 启动步骤

### 2.1 顺序与端口

| 顺序 | 组件 | 端口 | 监听 | 启动方式 |
|---|---|---|---|---|
| 1 | vllm | 8000 | 127.0.0.1 | `sudo systemctl start vllm`（systemd 单元） |
| 2 | center-api | 8080 | 0.0.0.0 | `WSCF_CONFIG=config/config.yaml .venv/bin/uvicorn app.main:app` |
| 3 | console | 8501 | 0.0.0.0 | `.venv/bin/streamlit run app/console.py` |

顺序理由与依赖见 runbook.md §1.2；停止按反序。

### 2.2 起 vLLM

```bash
sudo systemctl start vllm
sleep 12 && curl -s http://127.0.0.1:8000/v1/models
```

启动参数固定在 unit 的 `ExecStart` 里，**不要手工改**（取值原因见 adr/0001，核对方法见 runbook §3.4）。

### 2.3 起 center-api（FastAPI）

```bash
cd ~/wscf
WSCF_CONFIG=config/config.yaml \
  ~/wscf/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1
```

`--workers 1` 不能省：LLM 串行锁、SQLite 写锁、SSE 总线都是进程内的，多 worker 会直接错乱（app-structure.md §6.1、§6.4）。

确认：

```bash
ss -lntp | grep ':8080'
curl -s http://127.0.0.1:8080/v1/health
```

SSH 断开进程会被杀。长期跑用 `tmux new -s wscf` 后再执行，或按 §2.5 装成 systemd 单元。

### 2.4 起看板（Streamlit）

```bash
cd ~/wscf
WSCF_CONFIG=config/config.yaml \
  ~/wscf/.venv/bin/streamlit run app/console.py \
  --server.address 0.0.0.0 --server.port 8501 --server.headless true
```

确认：`ss -lntp | grep ':8501'`，浏览器打开 `http://192.168.1.142:8501`（必须在内网段）。

看板侧栏会显示它连的中心 API 地址；如果显示的不是 `http://127.0.0.1:8080`，用 `CENTER_API_URL` 覆盖：

```bash
CENTER_API_URL=http://127.0.0.1:8080 WSCF_CONFIG=config/config.yaml \
  ~/wscf/.venv/bin/streamlit run app/console.py --server.address 0.0.0.0 --server.port 8501 --server.headless true
```

### 2.5 常驻配置（建议的 systemd 单元，仓库尚未提供）

与 `vllm.service`（deployment.md §4.3）同构，注意 `WSCF_CONFIG` 与 `WorkingDirectory`：

```ini
# /etc/systemd/system/center-api.service
[Unit]
Description=WSCF center-api (FastAPI)
After=network-online.target vllm.service
Wants=network-online.target

[Service]
Type=simple
User=xb
Group=xb
WorkingDirectory=/home/xb/wscf
Environment=HOME=/home/xb
Environment=PATH=/home/xb/wscf/.venv/bin:/usr/local/bin:/usr/bin
Environment=WSCF_CONFIG=/home/xb/wscf/config/config.yaml
ExecStart=/home/xb/wscf/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/console.service
[Unit]
Description=WSCF console (Streamlit)
After=network-online.target center-api.service

[Service]
Type=simple
User=xb
Group=xb
WorkingDirectory=/home/xb/wscf
Environment=HOME=/home/xb
Environment=PATH=/home/xb/wscf/.venv/bin:/usr/local/bin:/usr/bin
Environment=WSCF_CONFIG=/home/xb/wscf/config/config.yaml
ExecStart=/home/xb/wscf/.venv/bin/streamlit run app/console.py --server.address 0.0.0.0 --server.port 8501 --server.headless true
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now center-api console
systemctl is-enabled center-api console      # 期望 enabled
```

### 2.6 停止与重启

```bash
sudo systemctl stop console center-api        # 装了单元才可用
sudo systemctl restart center-api             # 改 config/config.yaml 后
sudo systemctl restart vllm                    # 改模型/参数后，10~30 秒恢复
```

没有单元时用 `tmux` 里的 Ctrl-C 停，别用 `pkill -f`（runbook §3.7）。

### 2.7 "起来了"的三层确认

1. 本机接口：`curl -s http://127.0.0.1:8080/v1/health` 返回 `data.ready: true`。
2. 内网可达：值班终端 `curl -s http://192.168.1.142:8080/v1/health`。
3. 看板有数：页面能出线索列表；健康状态页签各字段正常。

### 2.8 模型自检（比 health 更细）

```bash
cd ~/wscf
WSCF_CONFIG=config/config.yaml ~/wscf/.venv/bin/python scripts/smoke.py
# 只想看目录/接口，不加载模型（快）
WSCF_CONFIG=config/config.yaml ~/wscf/.venv/bin/python scripts/smoke.py --quick
```

输出逐项 `[PASS]/[FAIL]`，末尾给出通过数，退出码 1 表示有失败。不要用 `make smoke`：Makefile 里写的是 `python -m app.tools.smoke`，仓库里没有这个模块（见 §8）。

## 3. 调 API

### 3.0 通用约定

- 全部 `/v1/` 前缀，UTF-8 JSON，时间为 Unix **毫秒**整数。
- 统一响应包 `{"ok":true,"data":{},"error":null}`；失败 `{"ok":false,"data":null,"error":{"code":"E_...","message":"..."}}`。
- 字段与错误码唯一权威是 [api-contract.md](api-contract.md)。

### 3.1 健康检查

```bash
curl -s http://127.0.0.1:8080/v1/health
```

预期（实测字段，比契约多了 `db/ready/ts/version/uptime_s`）：

```json
{"ok":true,"data":{"llm":true,"asr":true,"emotion":true,"vector":true,"edge":true,
 "db":true,"ready":true,"ts":1795595000000,"version":"0.1.0","uptime_s":42},"error":null}
```

- `ready` 是五个组件与 db 的综合结果；`edge` 表示中心 HTTP 接入通道可用（恒 true，与是否接真实边缘盒无关）。
- `llm:false` → vllm 没就绪（runbook §3.4）；`asr/emotion/vector:false` → 模型目录不对或加载失败，看 `scripts/smoke.py` 的输出。
- health 结果有 5 秒缓存，刚重启完最多等 5 秒再判断。

### 3.2 注入一条文本

推荐形态（演示注入器就用这个结构）：

```bash
curl -s -X POST http://127.0.0.1:8080/v1/ingest \
  -H 'Content-Type: application/json' \
  -d '{"type":"text","text":"我不想活了，今晚就跳下去","source":{"node_id":"SIM-N01","edge_id":"EDGE-01","room_id":"监室-101","kind":"simulated"},"meta":{"category":"SUICIDE","expected_level":"L1"}}'
```

也可直接发契约事件结构（`/v1/events` 与 `/v1/ingest` 都接受，见 api-contract.md §3.1）：

```bash
curl -s -X POST http://127.0.0.1:8080/v1/ingest \
  -H 'Content-Type: application/json' \
  -d @- <<'JSON'
{"event_id":"BOX01-1732514046000-0001","ts":1732514046000,"node_id":"cell-07-bed-01","box_id":"BOX01",
 "type":"keyword","trigger":"救命","score":0.91,
 "audio":{"clip_ref":"BOX01/20261125/031406_001.wav","duration_ms":4000,"energy_db":-18.4},
 "kws":[{"word":"救命","conf":0.91,"offset_ms":1240}],
 "aed":[{"event":"impact","conf":0.72}],
 "sensor":{"accel_peak_g":6.5,"hr_bpm":137,"tamper":false,"button":false},
 "meta":{"room":"cell-07","noise_floor_db":-52.0}}
JSON
```

预期 `201`（返回线索简报，不是完整线索）：

```json
{"ok":true,"data":{"accepted":true,"clue_id":"C-000001","level":1,"confidence":"high",
 "risk_dir":"suicide","is_conclusion":false},"error":null}
```

`type` 只接受 `text` 与 `audio`；其他值返回 `400 E_INVALID_PAYLOAD`。文本注入固定按 `keyword` 事件处理，`trigger` 取文本前 40 字。

### 3.3 注入一条音频

payload 先写文件再发（4 秒 WAV base64 后约 170KB，直接塞命令行会 `Argument list too long`）：

```bash
cd ~/wscf
B64=$(base64 -w0 demo-inputs/audio/sui-01.wav)
cat > /tmp/audio_payload.json <<JSON
{"type":"audio","ts_ms":$(date +%s)000,
 "source":{"node_id":"SIM-N01","edge_id":"EDGE-01","room_id":"监室-101","kind":"simulated"},
 "audio":{"filename":"sui-01.wav","sample_rate":16000,"channels":1,"mime":"audio/wav","data_b64":"$B64"},
 "meta":{"category":"SUICIDE","expected_level":"L1"}}
JSON
curl -s -X POST http://127.0.0.1:8080/v1/ingest \
  -H 'Content-Type: application/json' --data-binary @/tmp/audio_payload.json
```

服务端会把音频落到 `media.root`（默认 `data/clips/<box_id>/<yyyymmdd>/...wav`，相对配置文件目录）并生成 `clip_ref`。预期同样 `201` + 线索简报；音频类端到端目标 8–11 秒（verification.md §3.1）。

真实边缘接入不用 base64：切片先落盘，再按契约事件上报 `audio.clip_ref`（api-contract.md §3.2）。

### 3.4 查线索

```bash
curl -s 'http://127.0.0.1:8080/v1/clues?level=1&status=new&limit=20' | ~/wscf/.venv/bin/python -m json.tool
```

`data` 是**包装对象**，不是裸数组：

```json
{"ok":true,"data":{"items":[{...}],"count":1,"total":1,"limit":20,"offset":0},"error":null}
```

查询参数：`level`(1-3)、`status`(new/reviewing/closed/dismissed)、`from`/`to`（毫秒）、`limit`(1-500，默认 50)、`offset`。列表项是线索概要（`evidence`/`votes` 在详情接口里）。实测单条：

```json
{"clue_id":"C-000001","ts":1795595343399,"node_id":"SIM-N01","room":"监室-101","risk_dir":"none","confidence":"low","level":3,"status":"new","suggested_action":"仅作统计留档……","is_conclusion":false,"model_tag":"qwen2.5-7b-instruct-awq+rules-v1","round":1,"reviewed_by":null,"reviewed_at":null,"created_at":1795595348399}
```

单条详情（含证据与三员投票）：

```bash
curl -s http://127.0.0.1:8080/v1/clues/C-000001 | ~/wscf/.venv/bin/python -m json.tool
```

重跑研判：`curl -s -X POST http://127.0.0.1:8080/v1/analyze -H 'Content-Type: application/json' -d '{"clue_id":"C-000001"}'`。注意它**生成一条新线索**并在台账记 `escalated`，原线索保留不覆盖（app-structure.md §6.4）。

### 3.5 提交复核

```bash
curl -s -X POST http://127.0.0.1:8080/v1/clues/C-000001/review \
  -H 'Content-Type: application/json' \
  -d '{"result":"经调取视频与谈话，排除风险","reviewed_by":"民警-01","note":"已谈话"}'
```

请求体字段：`result`（必填，复核结论）、`reviewed_by`（默认 `duty-officer`）、`status`（可选，不传则按结论自动判定：含"排除/误报"→`dismissed`，否则 `closed`）、`note`。

预期返回更新后的线索对象；同时 SSE 推 `clue.updated`，`GET /v1/ledger` 新增 `reviewed` 记录。复核不改 `level`（只读），系统输出始终 `is_conclusion=false`。

### 3.6 订阅 SSE

```bash
curl -N http://127.0.0.1:8080/v1/stream
```

连上后先收到 `retry: 3000` 与一条 `system.status`，之后每 15 秒一个心跳注释 `: heartbeat`（无事件时）。事件类型见 api-contract.md §7：

```
retry: 3000

event: system.status
data: {"llm":true,"asr":true,"emotion":true,"vector":true,"edge":true}

event: clue.created
data: {"clue_id":"C-000001","level":1,...}

event: alarm.triggered
data: {"clue_id":"C-000001","level":1}
```

`alarm.triggered` 只在 L1 且 `alarm.enabled=true` 时出现。看板本身是轮询模式（§4.6），SSE 供其它客户端/监控使用。

### 3.7 取证据切片

```bash
curl -s -o /tmp/e.wav 'http://127.0.0.1:8080/v1/evidence/BOX01/20261125/031406_001.wav'
file /tmp/e.wav          # 期望 RIFF ... WAVE
```

`clip_ref` 自带斜杠，直接拼路径。`404 E_CLIP_NOT_FOUND` = 切片不存在或过期（中心只保留 L1 与指定 L2，data-model.md §2）。

### 3.8 规则与台账

```bash
curl -s http://127.0.0.1:8080/v1/rules    # active/items/hard_rules/danger_patterns
curl -s 'http://127.0.0.1:8080/v1/ledger?limit=20'
```

下发新词库（`kind` 取 `keyword`/`slang`/`threshold`；`activate` 默认 true）：

```bash
curl -s -X POST http://127.0.0.1:8080/v1/rules \
  -H 'Content-Type: application/json' \
  -d '{"version":"kw-20261125-1","kind":"slang","content":{"entries":[{"term":"上山","meaning":"自杀","weight":0.8}]},"note":"新增黑话","activate":true}'
```

`slang` 类型激活时会重建向量索引，模型缺失只告警不阻断。

### 3.9 操作相关错误码

| 码 | HTTP | 现场含义 | 先去哪看 |
|---|---|---|---|
| `E_MODEL_NOT_READY` | 503 | vllm 未起或重启中 | runbook §3.4 |
| `E_INVALID_PAYLOAD` | 400 | 字段缺失/类型错（时间戳不是毫秒、`type` 非法） | 本文 §3.2 |
| `E_CLIP_NOT_FOUND` | 404 | 证据切片不存在或过期 | 本文 §3.7 |
| `E_CLUE_NOT_FOUND` | 404 | clue_id 不存在 | §3.4 列表拿真实 id |
| `E_RATE_LIMITED` | 429 | 超过 `server.ingest_rate_limit`（默认 120 次/分） | 加 `--delay` |
| `E_UNKNOWN_NODE` | 400 | `server.known_nodes` 非空且节点不在名单 | 改配置或换 node_id |

## 4. 看板

### 4.1 打开

浏览器访问 `http://192.168.1.142:8501`，终端需在 192.168.1.0/24 内。主机无桌面，不在服务器上开浏览器。

### 4.2 区块含义（按实际页面）

| 区块 | 内容 |
|---|---|
| 标题区 | "监所多模态预警 · 值班看板"，下方一行"系统只出线索不出结论"的护栏说明 |
| 侧栏 连接与刷新 | 中心 API 地址（实际连的 `console.api_base`）、自动刷新开关、刷新间隔 3–30 秒、立即刷新、健康灯 |
| 标签页 线索列表 | 级别徽标、风险方向、置信度、状态、时间、节点/房间；点开进详情 |
| 标签页 台账 | 创建/推送/复核/关闭记录，可导出 CSV |
| 标签页 健康状态 | `/v1/health` 各字段（llm/asr/emotion/vector/db/edge）与就绪状态 |
| 线索详情 | 三员投票（reviewer_a/b/c，decision + 置信度 + 理由）、`chair_summary`、`suggested_action`、`is_conclusion`（恒 false） |
| 证据链与回放 | 证据项（modality/etype/proposition/reliability/raw_ref），点"加载并播放证据切片"取音频 |
| 民警复核回写 | 复核结论输入框 + 提交，等价 §3.5 |
| L1 报警层 | 全屏红闪 + 蜂鸣，按钮"确认告警，停止声光" |

字段语义以 api-contract.md §5、architecture.md §6 为准。

### 4.3 L1 / L2 / L3 颜色语义

看板实现（`app/console.py`）里的实际配色：

| 级别 | 徽标文字 | 颜色 | 含义（证据强度） | 出口 |
|---|---|---|---|---|
| L1 | L1 立即推送 | 红 `#c62828` | 高置信，或命中硬信号 | 声光 + 弹窗 + 视频联动，立即推送 |
| L2 | L2 复核队列 | 琥珀 `#f9a825` | 中置信 | 进复核队列，不弹窗 |
| L3 | L3 仅统计 | 绿 `#2e7d32` | 低置信，或仅触发不成线索 | 只做统计，不进台账 |

三员投票的 decision 配色：`support` 红、`oppose` 蓝、`abstain` 灰。分级定义以 architecture.md §6.2 为准。级别表示"证据强度"而非"发生可能性"（§6.1）。硬信号（按键求助、防拆断开、显式危险词+高危场景）绕过模型直通 L1。

### 4.4 回放证据

1. 线索列表点一条 L1 → 详情区。
2. 看证据项：`modality`（text/acoustic/physiology/context）、`etype`、`proposition`、`reliability`、`raw_ref.audio_seg`。
3. 点"加载并播放证据切片"，等价于 `GET /v1/evidence/{clip_ref}`。

播不出来先按 §3.7 用 curl 单独取一次：取不到是切片过期/未落盘，取得到就是浏览器侧问题（自动播放策略、音频格式）。

### 4.5 提交复核

详情区"民警复核回写"填结论 → 提交。等价 §3.5 的 `POST /v1/clues/{clue_id}/review`。结果：`clues.status` 变化、`ledger` 新增 `reviewed`、`audit` 记一条。复核不能改级别。

### 4.6 刷新与连接

看板是**轮询**模式：侧栏"自动刷新"默认关闭，开启后按 3–30 秒间隔整页重跑；健康灯与列表都靠轮询更新。页面不出新数据时：先 `curl -s http://127.0.0.1:8080/v1/clues?limit=1` 确认接口有数据，再看侧栏显示的中心 API 地址对不对，最后看浏览器是否在内网段。SSE（§3.6）是给其它客户端用的，页面本身不订阅。

## 5. 跑演示

### 5.1 推荐入口：`scripts/ingest_demo.py`

按 `samples.json` 逐条注入并对照 `expected_level` 打印实际级别，默认目标 `http://127.0.0.1:8080`：

```bash
cd ~/wscf
# 全量 21 条，每条间隔 1 秒
~/wscf/.venv/bin/python scripts/ingest_demo.py --delay 1
# 只演 L1 压轴三类
~/wscf/.venv/bin/python scripts/ingest_demo.py --category SUICIDE --delay 2
~/wscf/.venv/bin/python scripts/ingest_demo.py --category ASSAULT
# 先看报文不发送
~/wscf/.venv/bin/python scripts/ingest_demo.py --dry-run --limit 2
# 从值班终端跑
~/wscf/.venv/bin/python scripts/ingest_demo.py --url http://192.168.1.142:8080 --delay 1
```

| 参数 | 作用 |
|---|---|
| `--url` | 中心地址或完整 `/v1/ingest` 地址（自动补 `/v1/ingest`） |
| `--category` | 只跑某类：SUICIDE/ASSAULT/KW_AE/SLANG/EMOTION/NORMAL/NOISE_BC |
| `--limit` | 最多注入几条 |
| `--delay` | 每条间隔秒，默认 0.5 |
| `--with-audio` | 样例音频存在时附带音频 |
| `--dry-run` | 只打印 payload |
| `--json` | 末尾输出 JSON 汇总（便于脚本判读） |
| `--timeout` | 单请求超时秒，默认 120 |

判别标准：逐条打印"预期 X / 实际 Y"的 PASS/FAIL，末尾给匹配条数。退出码：`0` = 全部一致，`1` = 有级别不符，`2` = 样例文件缺失或中心不可达。脚本化演示可直接用退出码判断。

### 5.2 旧剧本 `run_demo.py`（要用先改地址）

`demo-inputs/scripts/run_demo.py` 仍在，按 L3→L2→L1 分段播放并打印主持人话术，但它读 `demo-inputs/inject/config.json`，那里当前是：

```json
{"ingest_url": "http://127.0.0.1:8000/api/ingest", ...}
```

8000 是 vLLM 端口，路径也是旧版。要么改：

```json
{"ingest_url": "http://127.0.0.1:8080/v1/ingest", ...}
```

要么用 `--target` 覆盖：

```bash
cd ~/wscf/demo-inputs/scripts
~/wscf/.venv/bin/python run_demo.py --delay 4 --target http://127.0.0.1:8080/v1/ingest
~/wscf/.venv/bin/python run_demo.py --scene L1 --target http://127.0.0.1:8080/v1/ingest
```

参数：`--scene L3|L2|L1|all`、`--delay`、`--with-audio`、`--dry-run`、`--target`。

### 5.3 单条注入（调试）

```bash
cd ~/wscf/demo-inputs/inject
~/wscf/.venv/bin/python inject.py list
~/wscf/.venv/bin/python inject.py text "我不想活了" --cat SUICIDE --target http://127.0.0.1:8080/v1/ingest
~/wscf/.venv/bin/python inject.py file ../audio/sui-01.wav --target http://127.0.0.1:8080/v1/ingest
```

注意：`inject.py` 目标不可达时**不报错退出**，只打印 `[dry-run(不可达)]` 加 payload，看着像成功。看到这个前缀就是没连上。

### 5.4 后端未就绪时先验注入链路

`mock_sink.py` 是零依赖接收端，默认端口 8000 被 vLLM 占着，必须换端口：

```bash
cd ~/wscf/demo-inputs/inject
~/wscf/.venv/bin/python mock_sink.py --port 9000
# 另一个终端
~/wscf/.venv/bin/python inject.py text "链路测试" --target http://127.0.0.1:9000/api/ingest
```

payload 打印后追加到 `demo-inputs/received_log.jsonl`。这条能通说明样例/脚本/网络没问题，剩下的问题在业务服务。

### 5.5 演示顺序与预期

| 阶段 | 类别 | 条数 | 预期 | 看板表现 |
|---|---|---|---|---|
| L3 仅统计 | NORMAL | 3 | L3 | 无弹窗，计数变化 |
| L3 仅统计 | NOISE_BC | 3 | L3 | 无弹窗（敏感词+语境不符不误报） |
| L2 复核队列 | SLANG | 3 | L2 | 进队列，无红闪 |
| L2 复核队列 | EMOTION | 3 | L2 | 进队列，无红闪 |
| L1 立即推送 | KW_AE | 3 | L1 | 红闪 + 蜂鸣 + 视频联动 |
| L1 立即推送 | ASSAULT | 3 | L1 | 红闪 + 蜂鸣 |
| L1 压轴 | SUICIDE | 3 | L1 | 红闪 + 蜂鸣 |

推荐由低到高、最后高危压轴。预期级别来自 `samples.json` 的 `expected_level`，对应 verification.md V1-01 ~ V1-06。

### 5.6 演示前 5 分钟清单

- `bash /tmp/wscf-precheck.sh` 退出码 0，且 8080/8501 都是"已监听"；
- `curl -s http://127.0.0.1:8080/v1/health` 里 `ready:true`；
- `scripts/ingest_demo.py --dry-run --limit 2` 能打印；
- 看板已打开、侧栏 API 地址正确、自动刷新已开（5 秒）；
- 浏览器已允许音频自动播放（L1 蜂鸣需要）；
- 兜底：文本注入不依赖音频文件，随时可用。

## 6. 换模型 / 换词库

### 6.1 换 LLM 权重

硬约束：8GB 显存，只接受 AWQ INT4 的 7B 级（Qwen3-8B 权重 6.1GB 属"压测后可试"，见 ADR-0001 备选表）。换之前按"权重 + 5.47GiB 非 torch 开销 + ≥1.49GiB KV"算一遍，算不下别换。

1. 下载新权重（ModelScope，见 runbook §3.3）：

```bash
export MODELSCOPE_CACHE=$HOME/wscf/.cache/modelscope
~/wscf/.venv/bin/modelscope download --model <org>/<model> --local_dir $HOME/wscf/models/<name>
```

2. 改两处：`/etc/systemd/system/vllm.service` 的模型路径与 `--served-model-name`；`config/config.yaml` 的 `llm.model`（名字必须与 `--served-model-name` 一致）。
3. 重启：

```bash
sudo systemctl daemon-reload
sudo systemctl restart vllm
sleep 15 && curl -s http://127.0.0.1:8000/v1/models
```

4. 重启 center-api（读新配置）：`sudo systemctl restart center-api`（没装单元就重启那个 tmux 里的进程）。
5. 验证：`/v1/health` 的 `llm` 为 true → 注入一条文本（§3.2）→ 查线索（§3.4）→ 跑 §2.8 自检。

回滚：unit 与 `config/config.yaml` 改回旧值，重启 vllm 与 center-api。
常见错：换了权重没改 `llm.model`，或 `llm.model` 与 `--served-model-name` 不一致 → 研判全部失败。

### 6.2 换 ASR / 情绪 / 向量模型

这三类跑在 CPU（ADR-0002）。改 `config/config.yaml` 对应项，重启 center-api 即可，不动 vllm：

| 键 | 当前值 | 说明 |
|---|---|---|
| `asr.model_dir` | `/home/xb/wscf/models/SenseVoiceSmall` | SenseVoice-Small |
| `emotion.model_dir` | `/home/xb/wscf/models/emotion2vec_plus_base` | emotion2vec+ base |
| `vector.model_dir` | `~/wscf/models/bge-m3` | bge-m3，`vector.index_dir` 是 FAISS 索引目录 |

改完用 `scripts/smoke.py` 确认三项都 PASS，再看 `/v1/health` 的 `asr/emotion/vector`。

### 6.3 换词库 / 阈值

- 中心侧（热更新，不重启）：`POST /v1/rules`（§3.8），`GET /v1/rules` 确认 `active` 里的版本；版本号记进台账。
- 硬信号与阈值在 `config/config.yaml` 的 `grading`（`l1_rules`、`high_risk_rooms`、`night_hours`、`min_emotion_score`），改完重启 center-api。
- 边缘侧：`config/keywords.txt`（UTF-8，音频必须 16kHz 单声道），支持热更新，不用重启 edge-svc。
- 改完按 verification.md §4 顺序校准，一次只改一项：规则 → 阈值 → 提示词 → 词库 → 情绪权重。

### 6.4 换完必须验证

`scripts/smoke.py` + `scripts/ingest_demo.py` 全量 21 条 + CONTRIBUTING.md §5 的回归要求。级别与预期不符时先定位是哪一层（规则 / 阈值 / 词库 / 模型），不要直接改提示词。

## 7. 常见使用问题

### 7.1 注入后没出线索（按顺序看）

1. **请求发出去了吗**：`inject.py` 是否打印 `[dry-run(不可达)]`；`curl` 加 `-w '%{http_code}\n'` 看状态码。
2. **端口和路径对吗**：`/v1/ingest` 在 8080；8000 是 vLLM；`/api/ingest` 是旧路径。
3. **服务健康吗**：`curl -s http://127.0.0.1:8080/v1/health`，看哪个字段 false。
4. **LLM 就绪吗**：`curl -s http://127.0.0.1:8000/v1/models`。不查这个就分不清"没研判"和"研判失败"。
5. **是不是本来就不该有线索**：L3 只统计、不进台账；查 `/v1/clues?level=3`，或看 SSE 有没有 `clue.created`。
6. **服务日志**：`logs/api.err.log`、`logs/api.log`（手动启动时）；装成单元后 `journalctl -u center-api -n 100`。

### 7.2 其他常见问题

| 现象 | 先看什么 | 处理 |
|---|---|---|
| 8080 起不来，日志报 `sqlite3.OperationalError: table events already exists` | `logs/api.err.log`；`ls -l config/data/wscf.db` | 建表非幂等（见 §8）。演示期可直接把旧库挪走：`mv config/data/wscf.db config/data/wscf.db.bak-$(date +%s)`（会丢历史线索），再启动 |
| 503 `E_MODEL_NOT_READY` | `systemctl is-active vllm`、`/v1/models` | vllm 没起或重启中，runbook §2.2 / §3.4 |
| 429 `E_RATE_LIMITED` | 注入频率（默认 120 次/分） | 加大 `--delay`，或按类分批 |
| 400 `E_INVALID_PAYLOAD` | 时间戳是否毫秒、`type` 是否 text/audio | 对照 §3.2 / api-contract.md §3.1 |
| 级别与预期不符 | 该条 `expected_level`；硬信号是否命中 | 按 verification.md §4 校准，一次改一项 |
| 证据播放不出来 | `curl -o /tmp/e.wav /v1/evidence/{clip_ref}` 是否 200 | 404 是切片过期/未落盘（data-model.md §2） |
| 看板 8501 打不开 | `ss -lnt \| grep 8501`；终端是否在内网段 | 起服务（§2.4）；外面不通看 runbook §5.3 |
| 看板报"中心服务不可达" | 侧栏显示的中心 API 地址；本机 `curl 127.0.0.1:8080/v1/health` | 地址不对就加 `CENTER_API_URL`；8080 没起见上 |
| 看板数据不更新 | 侧栏"自动刷新"是否开启 | 开自动刷新或点"立即刷新"（页面是轮询） |
| 注入脚本显示正常但没数据 | 是否有 `[dry-run(不可达)]` | 改目标地址（§5.2） |
| 端口被占 | `ss -lntp \| grep ':8080'` | 停旧进程；**不要 pkill -f**（runbook §3.7） |
| curl 大 payload 报 `Argument list too long` | 命令行长度 | 用 `--data-binary @file` |
| 中文乱码 | 终端 locale | 加 `LC_ALL=C.UTF-8`；服务端固定 UTF-8 |
| 改了配置但行为没变 | 是否漏了 `WSCF_CONFIG=config/config.yaml`；是否重启 | 配置只在启动时读，改完必须重启 center-api |

## 8. 与文档/脚本不一致的地方（联调先看）

以下差异都实测确认过，确认后应回写对应文档或修脚本，不要两边各写一套：

| 项 | 现状 | 应为准的 |
|---|---|---|
| 配置文件名 | 代码默认读 CWD 的 `config.yaml`；仓库里只有模板 `config.yaml.example`，服务器上实际是 `config/config.yaml` | 启动时 `WSCF_CONFIG=config/config.yaml`（deployment.md §5 的 `center.yaml` 是旧称；app-structure.md §6.1 的写法是在根目录复制一份 `config.yaml`，二选一） |
| `make smoke` / `make center` | Makefile 用 `python3.11` 且调用 `python -m app.tools.smoke`（模块不存在） | 用 §2.8 的 `scripts/smoke.py`、§2.3 的 uvicorn 命令 |
| `make demo` | 调 `demo-inputs/scripts/run_demo.py`，其 config.json 指向 `8000/api/ingest` | 用 §5.1 `scripts/ingest_demo.py`，或给 run_demo 加 `--target` |
| `demo-inputs/inject/config.json` | `http://127.0.0.1:8000/api/ingest` | 改成 `http://127.0.0.1:8080/v1/ingest` |
| `app/db.py` 建表 | `CREATE TABLE events (...)` 无 `IF NOT EXISTS`，docstring 却写"幂等"；旧库存在时启动失败 | 应改 `IF NOT EXISTS`；在此之前按 §7.2 挪库 |
| 注入载荷形态 | `/v1/ingest` 同时接受"契约事件结构"与"演示载荷（type/text/audio/source/meta）" | 已兼容，无需二选一；新脚本建议发契约结构 |
| `/v1/health` 字段 | 实现在契约字段外多了 `db/ready/ts/version/uptime_s` | 以实现为准，契约应补这些字段 |
