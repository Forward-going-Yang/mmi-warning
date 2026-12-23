# 边缘服务部署

状态：已迁移 | 版本：1.1 | 更新：2026-12-05 | 责任人：边缘组

> **2026-12-05**：边缘已从 .164（uw）迁到 **wscf-node(.156)**；.164 的 wscf-edge/wscf-edge-ingest 已 stop + disable。
> .156 上两个服务已 enabled+active：wscf-edge（KWS+PANNs+ASR+情绪）、wscf-edge-ingest（:8765 节点音频接入）；
> portal 的 WSCF_EDGE_API 指向本机 8765；固件 EDGE_URL 已改为 http://192.168.1.156:8765/v1/node/audio。

相关文档：[deployment.md](deployment.md) · [api-contract.md](api-contract.md) · [architecture.md](architecture.md) · [models.md](models.md) · [deploy-workflow.md](deploy-workflow.md)

本文件只描述边缘侧（UW 主机）的部署、配置、自检与排障。中心侧见 [deployment.md](deployment.md)；事件字段以 [api-contract.md](api-contract.md) §3.1 为唯一权威。

## 1. 运行形态与边界

~~~
USB 麦克风 hw:1,0  ──arecord──┐
                              ├─> capture（16 kHz 单声道 float32）
wav 回放（演示） ─────────────┘
                                      │
                                      v
                            trigger（能量双门限，2 s 预录）
                                      │ 4 s 片段（最长 60 s）
                                      v
                      kws（sherpa-onnx KeywordSpotter）
                      aed（PANNs CNN14，0.96 s 滑窗，16k→32k 重采样）
                                      │ 命中
                                      v
                     cache（AES-256-GCM，7 天滚动）
                                      │
                                      v
                     reporter（POST {center_url}/v1/events）
~~~

- 边缘只做采集、切片段、KWS/AED 识别、加密缓存与上报；不做整句转写、不做语义判断、不调用 LLM、不访问 center_url 以外地址。
- 事件 type 只取契约枚举：keyword / acoustic / segment。边缘自身只产出 keyword 与 acoustic；help/tamper/fall/heart 已随传感器类字段于 2026-12-05 删除。
- 片段先加密落盘，再上报。上报失败进入加密 outbox，网络恢复后自动补发；中心不可达不会阻塞采集。
- 能量触发但 KWS/AED 均未命中的片段只做加密留档、不上报（事件枚举没有 energy，避免无证据事件污染中心）。

## 2. 环境准备

边缘目标环境：Ubuntu 22.04、Python 3.10.12、16 核 / 15 GiB、USB 采集设备 card 1。用户 uw 具备 sudo，但服务以 uw 身份运行。

### 2.1 系统包

~~~bash
sudo apt update
sudo apt install -y alsa-utils libsndfile1 python3-pip python3-cryptography rsync
~~~

- alsa-utils 提供 arecord；libsndfile1 是 soundfile 的底层库；python3-cryptography 提供 AES-256-GCM（Ubuntu 22.04 自带 3.4.8，已验证可用）。
- 若系统包不可装，可改用 pip：python3 -m pip install --user cryptography。

### 2.2 Python 依赖（pip --user）

注意：本机装有 anaconda，交互 shell 里的 python3 可能指向 anaconda。边缘服务必须使用系统 Python 3.10 与用户目录包。先确认：

~~~bash
which python3            # 期望 /usr/bin/python3
/usr/bin/python3 -V      # 期望 Python 3.10.12
~~~

安装（版本由 pip 按 Python 3.10 解析，不强绑中心机的 3.12 版本号）：

~~~bash
/usr/bin/python3 -m pip install --user -U pip
/usr/bin/python3 -m pip install --user sherpa-onnx onnxruntime soundfile numpy PyYAML
# 网络慢时加镜像（边缘已实测可用阿里云）：
# /usr/bin/python3 -m pip install --user -i https://mirrors.aliyun.com/pypi/simple/ \
#   --trusted-host mirrors.aliyun.com sherpa-onnx onnxruntime soundfile numpy PyYAML
~~~

验证（四项都必须导入成功）：

~~~bash
/usr/bin/python3 - <<'PY'
import numpy, soundfile, yaml, sherpa_onnx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
print("numpy", numpy.__version__)
print("soundfile", soundfile.__version__)
print("sherpa_onnx", getattr(sherpa_onnx, "__version__", "ok"))
print("yaml", yaml.__version__)
PY
~~~

说明：本仓库代码不依赖 requests（上报用标准库 urllib）；不依赖 sounddevice（默认 arecord 后端），需要时再单独安装。

### 2.3 采集设备

~~~bash
arecord -l
# card 1: HID [USB Audio and HID], device 0: USB Audio [USB Audio]
# 即 hw:1,0；拔插后 card 号可能变化，以 arecord -l 为准

# 2 秒自测（应生成 16 kHz 单声道 wav 且退出码 0）
arecord -q -t wav -f S16_LE -r 16000 -c 1 -D hw:1,0 -d 2 /tmp/mic-test.wav
file /tmp/mic-test.wav
~~~

若报 Permission denied：

~~~bash
sudo usermod -aG audio uw
# 重新登录后生效；systemd 单元已配置 SupplementaryGroups=audio
~~~

本机实测 uw 对 /dev/snd/pcmC1D0c 有 ACL 读写权限，arecord 直接可用；上述组配置作为兜底。

## 3. 模型拷贝

模型只在中心机准备好（禁止边缘联网下载，C-01）。从中心把两个目录拷到边缘同路径 ~/wscf/models/。

在边缘机执行（中心可达，拉取方式）：

~~~bash
mkdir -p ~/wscf/models
rsync -av --progress xb@192.168.1.142:~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01 ~/wscf/models/
rsync -av --progress xb@192.168.1.142:~/wscf/models/panns-cnn14-audioset ~/wscf/models/
~~~

或在中心机执行（推到边缘）：

~~~bash
rsync -av --progress ~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01 \
  uw@192.168.1.164:~/wscf/models/
rsync -av --progress ~/wscf/models/panns-cnn14-audioset \
  uw@192.168.1.164:~/wscf/models/
~~~

拷贝后校验文件齐全：

~~~bash
ls ~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/
# 必需：tokens.txt、encoder/decoder/joiner-epoch-12-avg-2-chunk-16-left-64.onnx
# 可选：*.int8.onnx（kws.int8=true 时使用）、keywords.txt（自带示例，不用作中文词表）
ls ~/wscf/models/panns-cnn14-audioset/   # 必须含 model.onnx + model.onnx.data + class_labels_indices.csv
# 必需：model.onnx、class_labels_indices.csv（AudioSet 521 类）
du -sh ~/wscf/models/sherpa-onnx-kws-* ~/wscf/models/sherpa-onnx-ced-*
# 期望 KWS 约 36 MB，PANNs 约 313 MB
~~~

模型目录必须与 edge.yaml 的 kws.model_dir / aed.model 一致；不需要改文件名。边缘与中心没有 SSH 互信时，用 U 盘拷贝上述两个目录到 ~/wscf/models/ 效果相同，仍禁止边缘联网下载。

## 4. 配置

### 4.1 生成配置与密钥

~~~bash
cd ~/wscf
cp edge.yaml.example edge.yaml
python3 -c 'import secrets; print(secrets.token_hex(32))'   # 生成 64 位十六进制密钥
mkdir -p ~/.config/wscf && chmod 700 ~/.config/wscf
printf 'WSCF_CACHE_KEY=%s\n' '<上一步输出>' > ~/.config/wscf/edge.env
chmod 600 ~/.config/wscf/edge.env
~~~

- 密钥只存在于环境变量/EnvironmentFile，不写 edge.yaml、不进日志、不落盘。缺失或长度不对时服务拒绝启动并给出修复命令。
- 密钥文件放在仓库外（~/.config/wscf/edge.env），避免误提交；edge.yaml 本身也不含密钥，但包含现场 IP/节点编号，同样作为运行期文件管理，不要提交。
- 更换密钥后旧加密片段/outbox 无法解密，需先清空 data/cache（服务启动时也会提示解密失败）。

### 4.2 配置项

键名与 [deployment.md](deployment.md) §5.2 对齐；下表同时列出实现所需的扩展键。相对路径按启动进程工作目录解析（systemd 固定 /home/uw/wscf）。

| 键 | 默认值 | 说明 |
|---|---|---|
| center_url | http://192.168.1.142:8080 | 上报地址，只允许内网/回环；公网 IP 需 reporter.allow_public_ip=true |
| node_id | cell-07-bed-01 | 事件 node_id，感知节点编号 |
| box_id | BOX01 | 事件 box_id，同时用于 clip_ref/event_id 前缀 |
| audio.source | file | file（wav 回放）/ mic（USB 麦克风） |
| audio.input | demo-inputs/audio/*.wav | 文件模式路径、目录或通配符；--once 只取第一个 |
| audio.device | hw:1,0 | arecord 设备；按 arecord -l 修改 |
| audio.mic_backend | arecord | arecord / sounddevice（后者需额外安装） |
| audio.sample_rate | 16000 | 固定 16 kHz，改其他值会被配置校验拒绝 |
| audio.loop | true | 文件模式循环播放（常驻演示） |
| audio.realtime | false | 文件模式按真实时间节奏送帧（演示时改 true） |
| kws.enabled | true | 关闭后跳过 KWS |
| kws.model_dir | ~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01 | KWS 模型目录 |
| kws.keywords | config/keywords.zh.txt | 关键词文件（UTF-8，拼音 token + @中文） |
| kws.model_prefix | epoch-12-avg-2-chunk-16-left-64 | 模型文件前缀；也可用 epoch-99-avg-1-chunk-16-left-64 |
| kws.int8 | false | true 时使用 *.int8.onnx |
| kws.keywords_threshold | 0.25 | 触发阈值，越大越难触发 |
| kws.keywords_score | 1.0 | 关键词加权分，越大越容易进入 beam |
| kws.default_conf | 0.8 | 2.0.3 不返回后验分，kws[].conf 用它作标称值 |
| kws.detection_latency_ms | 640 | 估算 kws[].offset_ms 的检测滞后 |
| aed.enabled | true | 关闭后跳过 AED |
| aed.model | ~/wscf/models/panns-cnn14-audioset/model.onnx | PANNs CNN14 onnx（需同目录 model.onnx.data 与 class_labels_indices.csv） |
| aed.labels | 空 | 空则取 model 同目录 class_labels_indices.csv |
| aed.hop_ms | 300 | 滑窗步长；窗长固定 960 ms |
| aed.top_k | 10 | 每窗取前 K 个 AudioSet 标签做映射 |
| aed.min_conf | 0.35 | 低于该值不写入 aed[]（中心 acoustic_hit 阈值为 0.5） |
| aed.max_audio_s | 4.0 | 只分析前 4 s，避免 60 s 片段占满 CPU |
| acoustic_channel.enabled | true | 声学通道特征开关（窄带 300–3400 Hz / 手机音质 / 对讲回声 → `phone_call` tag，纯 numpy 无模型） |
| acoustic_channel.min_confidence | 0.55 | 综合置信度门槛；命中才写事件 `meta.acoustic_channel`，供判级作场景提示 |
| cache.dir | data/cache | 加密缓存目录（clips/ 与 outbox/） |
| cache.retain_days | 7 | 滚动保留天数 |
| crypto.key_env | WSCF_CACHE_KEY | AES-256-GCM 密钥环境变量名 |
| trigger.frame_ms | 30 | 能量帧长，也是采集块长 |
| trigger.pre_roll_s / post_roll_s | 2.0 / 2.0 | 快通道 4 s 片段 |
| trigger.max_clip_s | 60 | 续传上限 |
| trigger.noise_floor_percentile | 20 | 噪声地板取 P20 |
| trigger.floor_window_s | 5.0 | 噪声地板统计窗 |
| trigger.initial_floor_db | -55 | 启动初期/静音不足时的初始地板 |
| trigger.open_db | 10 | 触发门限 = 地板 + open_db（建议 6~12） |
| trigger.close_db | 6 | 释放门限 = 地板 + close_db（必须小于 open_db） |
| trigger.trigger_frames | 4 | 连续超限帧数（3~5） |
| trigger.release_frames | 15 | 连续低于释放门限多少帧后收尾 |
| reporter.timeout_s / retries / backoff_s | 5 / 3 / 1.0 | 上报超时、尝试次数、退避基数 |
| reporter.allow_public_ip | false | 默认拒绝公网 center_url |
| reporter.outbox_enabled / outbox_max | true / 500 | 断线缓存开关与上限 |
| reporter.flush_interval_s | 300 | 补发检查周期 |
| inference.enabled | true | 采集/推理解耦开关；false=回退旧行为（识别在采集线程同步执行，会重新丢音频，仅故障回退用） |
| inference.workers | 1 | 推理线程数；KWS/AED 引擎非线程安全，handle_segment 内部串行锁，workers>1 不提升识别吞吐（预留） |
| inference.queue_max | 32 | 有界队列长度；满时按 drop_policy 丢弃并计数 segments_dropped（60 s 片段约 3.8 MB/个） |
| inference.drop_policy | oldest | 队列满策略：oldest=丢最旧、保留刚发生的片段（默认）；newest=丢新到片段 |
| log.level | INFO | 日志级别 |

兼容说明：docs/deployment.md §5.2 中的旧键名 cache.key_env 仍可读取；crypto.key_env 优先。inference.* 为 2026-11-27 修复「采集缓冲吃满丢音频」新增，旧 edge.yaml 不写该段时使用默认值（enabled=true / workers=1 / queue_max=32 / drop_policy=oldest）。

### 4.3 现场调参建议

- 首次部署保持默认 trigger 参数，先看日志里的 floor/open 与触发频率。误触发多：调大 open_db（如 12）或 trigger_frames；漏触发：调小 open_db（如 8）或 initial_floor_db 贴合现场底噪。
- 持续噪声（如风扇）会被 P20 地板吸收，不会持续触发；突发喊叫会越过门限。
- aed.min_conf 降低会增加声学事件数量与误报；中心侧 acoustic_hit 阈值固定 0.5，边缘上报 0.35~0.5 的条目只作研判参考。
- acoustic_channel：现场先用真实电话/亲情电话/律师通道/对讲录音各 ≥20 条复核 `confidence` 分布，再定 `min_confidence`（建议 0.5~0.65）；关闭该节或旧版边缘不报字段时，判级自动降级为纯内容判断，不报错。
- 丢音频排查：日志每 30 s 输出一条 `采集运行：blocks=... segments_queued=... segments_dropped=... queue_depth=...`。若 `segments_dropped` 持续增长或出现「推理队列已满」告警，说明识别长期跟不上采集：先调大 `inference.queue_max`（内存换缓冲），再排查 `aed.max_audio_s` / 模型耗时。`inference.enabled=false` 可立即回退旧同步行为（仅故障回退用，回退后会重新丢音频）。

## 5. systemd 安装

~~~bash
cd ~/wscf
mkdir -p logs
sudo cp deploy/wscf-edge.service /etc/systemd/system/wscf-edge.service
sudo systemctl daemon-reload
sudo systemctl enable --now wscf-edge
systemctl status wscf-edge --no-pager
~~~

- 单元模板：User=uw、After=network-online.target、Restart=on-failure、日志 append 到 ~/wscf/logs/edge.log、EnvironmentFile=-/home/uw/.config/wscf/edge.env。
- 若仓库不在 /home/uw/wscf 或用户名不同，先修改单元的 User/Group/WorkingDirectory/ExecStart 与日志路径。
- 查看日志：

~~~bash
tail -f ~/wscf/logs/edge.log
journalctl -u wscf-edge -n 100 --no-pager
~~~

- 重新部署代码（bundle 分发流程见 deploy-workflow.md）：

~~~bash
sudo systemctl restart wscf-edge
~~~

- 日志轮转建议（/etc/logrotate.d/wscf-edge）：

~~~
/home/uw/wscf/logs/*.log {
    weekly
    rotate 8
    missingok
    notifempty
    copytruncate
}
~~~

## 6. 自检

### 6.1 编译与静态检查

~~~bash
cd ~/wscf
/usr/bin/python3 -m py_compile edge/*.py && echo COMPILE_OK
~~~

py_compile 不导入 sherpa-onnx，可在没有模型/没有设备的机器上先跑；本仓库已验证 Python 3.10 与 3.14 均可编译。

### 6.2 服务自检（不联网）

~~~bash
cd ~/wscf
export WSCF_CACHE_KEY=$(grep -oP 'WSCF_CACHE_KEY=\K.*' ~/.config/wscf/edge.env)
/usr/bin/python3 -m edge.main --selftest
echo EXIT=$?
~~~

期望输出（各项 PASS，退出码 0）：

~~~
== wscf-edge selftest 0.1.0 ==
配置: /home/uw/wscf/edge.yaml
[PASS] 配置       center_url=http://192.168.1.142:8080 node=cell-07-bed-01 box=BOX01
[PASS] 加密缓存     AES-256-GCM 片段/outbox 加解密正常，clip_ref=BOX01/20261125/164901_001.wav
[PASS] 能量触发     合成验证通过：标准 4020 ms、3/4 帧门限、70 s 持续封顶 60000 ms、稳定噪声 0 误触发
[PASS] KWS      加载成功，关键词 248 条（救命、救命啊、救救我、快救我、来人…）
[PASS] AED      加载成功；四类映射 scream(尖叫)=7类 impact(撞击)=4类 glass_break(玻璃破碎)=3类 metal_scrape(金属摩擦)=5类
[PASS] 音频输入     首块 480 采样 float32 单声道，峰值 0.xxx
[PASS] 上报端点     端点校验通过：http://192.168.1.142:8080/v1/events（自检不发起网络请求）
SELFTEST PASS（0 项失败）
~~~

自检覆盖：配置校验、密钥与 AES-GCM 往返、合成音频触发（标准 4 s、3/4 帧门限、60 s 封顶、稳定噪声 0 误触发）、KWS 模型与 248 条关键词逐 token 校验、AED 模型加载与四类 AudioSet 映射对照、采集首块格式、上报端点白名单。自检不发起任何网络请求；音频输入检查只读文件首块，mic 模式直接跳过、不占用采集设备。若 audio.input 未匹配到文件，该项显示“跳过（...）”，不算失败。

关于四类声学事件的真实命中：仓库内没有 scream/glass/impact/metal 的真实音频素材，自检只验证模型可加载、滑窗推理可执行、映射表与 class_labels_indices.csv 完全对齐。真实四类命中需用现场录音按第 6.3 节 --once 验证；不要用合成正弦波判断检测能力。

### 6.3 单文件联调（--no-report 不上报中心）

--once 只支持 audio.source=file；mic 模式请用 systemd 常驻运行。加 --no-report 后只做本地识别与加密缓存，不发网络、不写 outbox，适合在中心未就绪时验证采集与模型。

~~~bash
cd ~/wscf
export WSCF_CACHE_KEY=$(grep -oP 'WSCF_CACHE_KEY=\K.*' ~/.config/wscf/edge.env)
/usr/bin/python3 -m edge.main --once --no-report --config edge.yaml --log-level DEBUG
~~~

日志中应看到：触发 -> 片段完成 -> KWS/AED -> 加密落盘 -> dry-run（事件未发送）。去掉 --no-report 后同样流程会真正 POST 到 {center_url}/v1/events，失败则进 outbox。

### 6.4 上报中心

~~~bash
curl -s http://192.168.1.142:8080/v1/health
# 边缘侧只发事件，不读取中心其他接口
~~~

把 edge.yaml 的 center_url 指向中心后启动服务，命中事件会出现在中心 /v1/clues（keyword 触发词为显式危险词时按硬信号直通 L1）。事件结构已在开发环境用中心 EventIn 模型校验通过。

### 6.5 节点音频接入（ingest）联调

节点 --HTTP 音频--> 边缘 --事件 JSON--> 中心的链路由 `edge/ingest_server.py` 提供：
节点只在越过能量门限后上传片段；边缘复用同一套 KWS/AED、加密缓存与上报链路，
事件随后在中心生成线索。协议与错误码见 [api-contract.md](api-contract.md) §3.0。

#### 6.5.1 启动 ingest 服务

前台启动（首次联调推荐，方便直接看日志）：

~~~bash
cd ~/wscf
export WSCF_CACHE_KEY=$(grep -oP 'WSCF_CACHE_KEY=\K.*' ~/.config/wscf/edge.env)
/usr/bin/python3 -m edge.ingest_server --config edge.yaml
~~~

启动成功的关键日志（实测）：

~~~
INFO __main__ 节点音频接入服务就绪：http://0.0.0.0:8765/v1/node/audio（健康检查 /health，白名单 127.0.0.1/32,192.168.1.0/24，serialize=True，max_bytes=4194304）
~~~

另开一个终端确认健康检查（HTTP 200）：

~~~bash
curl -s http://127.0.0.1:8765/health
# {"ok":true,"data":{"status":"ok","uptime_s":136,"segments":1,"events":1},"error":null}
~~~

常驻运行用 `deploy/wscf-edge-ingest.service`；`deploy/install-edge.sh` 会与 wscf-edge 一起安装启用：

~~~bash
sudo bash deploy/install-edge.sh
systemctl status wscf-edge-ingest --no-pager
tail -f ~/wscf/logs/edge-ingest.log
~~~

- 两个服务共用 edge.yaml、密钥与 data/cache，可同时运行；`ingest.enabled=false` 时 ingest 启动即退出。
- 端口被占用时可临时覆盖：`--host 127.0.0.1 --port 8766`（此时模拟节点 --edge 也要相应改端口）。
- 来源 IP 白名单见 `ingest.allow_cidrs`，默认 `127.0.0.1/32` 与 `192.168.1.0/24`；不做其他鉴权（内网 MVP）。

#### 6.5.2 用 simulate_node.py 模拟节点

~~~bash
/usr/bin/python3 scripts/simulate_node.py --file demo-inputs/audio/demo-anomaly.wav \
  --edge http://127.0.0.1:8765 --node cell-07-bed-01 --box BOX01
~~~

实测输出（6.4 s 音频，约 3.2 s 返回）：

~~~
音频: demo-inputs/audio/demo-anomaly.wav（16000 Hz 单声道 16-bit，6400 ms，204844 字节）
RMS 能量: -22.03 dBFS（节点门限 -45.00 dBFS）
[1/1] POST http://127.0.0.1:8765/v1/node/audio（node=cell-07-bed-01，ts=1795602974286）
HTTP 200，耗时 3160.8 ms
响应：accepted=True segments=1 events=1 reported=1 reporter_error=None
  关键词命中：4 条
    词                   置信度  offset_ms
    救命                0.800        860
    别打了               0.800       2160
    来人                0.800       3360
    别打了               0.800       5360
  声学事件：0 条
    （无）
~~~

异常素材命中「救命 / 别打了 / 来人」，`events=1`；发送 normal 素材：

~~~bash
/usr/bin/python3 scripts/simulate_node.py --file demo-inputs/audio/demo-normal.wav \
  --edge http://127.0.0.1:8765 --node cell-07-bed-01 --box BOX01
~~~

实测返回 `events=0 reported=0`，脚本提示“本次无 KWS/AED 命中：边缘仅加密留档、未生成事件
（events=0，属正常）”。此时边缘仍会把片段加密落盘，但不会产生事件与线索。

其它参数：

- `--threshold-db 0`：RMS 低于门限，打印“未越限，节点不上传”，退出码 0（模拟节点不触发）。
- `--repeat 2`：间隔 1 s 连发两次；`--dry-run`：只打印将发送的报文摘要，不发请求。
- `--timeout` 默认 120 s：边缘 CPU 上 4~7 s 片段做 KWS + AED 约需 3~20 s；不要用 5~15 s 的超时，
  否则客户端先断开、边缘日志会出现“客户端提前断开”（请求可能仍在服务端完成）。
- 连接失败会打印“服务是否启动 / 端口是否放行 / 地址是否写错 / 来源是否在白名单”四步排查，退出码 1。

#### 6.5.3 用 curl 直接发

6.4 s 音频的 base64 约 273 KB，直接塞进命令行会触发 `E2BIG`（参数列表过长），
先写请求文件再用 `--data-binary`：

~~~bash
cd ~/wscf
/usr/bin/python3 - <<'PY'
import base64, json
raw = open('demo-inputs/audio/demo-anomaly.wav', 'rb').read()
payload = {
    "node_id": "cell-07-bed-01",
    "sample_rate": 16000,
    "channels": 1,
    "audio_format": "wav",
    "audio_b64": base64.b64encode(raw).decode("ascii"),
    "meta": {"room": "cell-07"},
}
json.dump(payload, open('/tmp/node-audio.json', 'w', encoding='utf-8'), ensure_ascii=False)
PY

curl -s -X POST http://192.168.1.164:8765/v1/node/audio \
  -H 'Content-Type: application/json' \
  --data-binary @/tmp/node-audio.json
~~~

实测响应（截取，`reported=1` 表示已送达中心）：

~~~json
{"ok":true,"data":{"accepted":true,"node_id":"cell-07-bed-01","segments":1,"events":1,
 "kws":[{"word":"救命","conf":0.8,"offset_ms":860},{"word":"别打了","conf":0.8,"offset_ms":2160},
        {"word":"来人","conf":0.8,"offset_ms":3360}],"aed":[],"reported":1,"reporter_error":null},
 "error":null}
~~~

错误响应同样是通用结构 `{"ok":false,"error":{"code":...}}`。常见错误码：

- `400 E_INVALID_PAYLOAD`：JSON 非法、缺 node_id/sample_rate/channels/audio_b64、字段类型错误。
- `400 E_BAD_AUDIO`：非 16 kHz、非单声道、非 16-bit PCM、坏 base64、空音频。
- `413 E_PAYLOAD_TOO_LARGE`：超过 `ingest.max_bytes`（默认 4 MiB）。
- `403 E_FORBIDDEN`：来源 IP 不在 `ingest.allow_cidrs`。
- `500 E_INTERNAL`：未分类内部错误，查 `logs/edge-ingest.log`。

#### 6.5.4 核对边缘与中心

- 边缘 `/health` 的 `segments`/`events` 是 ingest 进程启动以来的累计值：正常音频后
  segments +1、events 不变；异常音频后两者都 +1。
- 每个音频请求打印一行结构化日志，便于核对字节数、耗时与命中数：

~~~
2026-11-25 18:36:17 INFO __main__ INGEST node=cell-07-bed-01 ip=127.0.0.1 bytes=273316 elapsed_ms=3155.9 kws=4 aed=0 events=1 reported=1 status=200
~~~

- 到中心查新增线索（实测）：

~~~bash
curl -s 'http://192.168.1.142:8080/v1/clues?limit=5' | python3 -m json.tool
# 2026-11-25 18:36 实测：
# C-000028  ts=1795602974286  node=cell-07-bed-01  level=1  confidence=high
# 证据含「救命/别打了/来人」三条边缘关键词 + 语义侧结果，chair_summary 标注硬信号 L1
~~~

- 请求 `meta` 会合并进事件 meta：用 `meta.room=cell-07` 直发后，中心线索
  `C-000029` 的 `room=cell-07`，可据此确认透传生效。
- `events>0` 且 `reported=0`：看响应 `reporter_error`。中心不可达时事件写入加密
  outbox、网络恢复后自动补发；中心返回 4xx 属载荷错误，不会重试，需按边缘日志排查。

## 7. 运行行为与契约映射

### 7.1 事件生成规则

| 识别结果 | 事件 type | trigger | score | 附带数组 |
|---|---|---|---|---|
| KWS 命中（可同时有 AED 命中） | keyword | 置信度最高的命中词（中文显示词） | 该词 conf | kws[]，命中 AED 时同时带 aed[] |
| 仅 AED 命中 | acoustic | scream / impact / glass_break / metal_scrape | 最高类别置信度 | aed[] |
| 两者都未命中 | 不上报 | - | - | 仅加密留档 |

- kws[].conf 是标称值（sherpa-onnx 2.0.3 不暴露后验分），kws[].offset_ms 为“检测帧时长 - 640 ms”的估算；两者都在 meta 中标注来源，便于中心判断证据强度。
- aed[] 只写契约字段 event/conf；各窗峰值偏移写在 meta.aed_offsets，不进契约数组。
- sensor 不写入：边缘盒自身没有三轴/心率/防拆/按键信号；该字段与 heart/fall 事件已于 2026-12-05 删除。
- 实际事件示例（开发环境 --once 实测，已通过中心 EventIn 校验）：

~~~json
{
  "event_id": "BOX01-1795596553944-0001",
  "ts": 1795596553944,
  "node_id": "cell-07-bed-01",
  "box_id": "BOX01",
  "type": "keyword",
  "trigger": "蒋友伯",
  "score": 0.8,
  "audio": {"clip_ref": "BOX01/20261125/164913_001.wav", "duration_ms": 4620, "energy_db": -23.07},
  "kws": [
    {"word": "蒋友伯", "conf": 0.8, "offset_ms": 1160},
    {"word": "女儿", "conf": 0.8, "offset_ms": 3060}
  ],
  "meta": {
    "source": "4.wav",
    "edge_version": "0.1.0",
    "noise_floor_db": -59.02,
    "frame_db": -62.05,
    "pre_roll_ms": 2000,
    "post_roll_ms": 2000,
    "extended": true,
    "truncated": true,
    "kws_threshold": 0.25,
    "kws_conf_source": "nominal",
    "aed_hop_ms": 300,
    "aed_window_ms": 960,
    "aed_min_conf": 0.35,
    "clip_cached": true
  }
}
~~~

说明：无 AED 命中时事件不带 aed 字段（契约中该字段可选）；有 AED 命中时会同时出现 aed[]。

### 7.2 片段与加密缓存

- clip_ref 遵循契约 {box_id}/{yyyymmdd}/{hhmmss}_{seq}.wav；磁盘文件为 cache.dir/clips/<clip_ref>.enc。
- WAV 为 16 kHz 单声道 PCM16；加密格式 MAGIC("WSCF1") + 12 B nonce + AES-256-GCM 密文（AAD 为 clip_ref），文件 0600、目录 0700。
- 服务每小时检查一次并删除 mtime 超过 cache.retain_days 的片段与 outbox；启动时也清理一次。
- 文件开头不足 2 s 预录素材时，片段会短于 4 s（--once 回放演示常见）；常驻麦克风链路在稳定运行后为标准 4 s。
- 两机部署下中心拿不到边缘本地片段：契约只要求事件 JSON 与片段元数据，中心 /v1/evidence 播放的是中心 media.root 下的切片。边缘片段用于本地留证/审计，取证时用 cache.load_clip 解密（需要同一 WSCF_CACHE_KEY）：

~~~bash
cd ~/wscf
export WSCF_CACHE_KEY=$(grep -oP 'WSCF_CACHE_KEY=\K.*' ~/.config/wscf/edge.env)
/usr/bin/python3 - <<'PY'
from edge.cache import Cache
c = Cache("data/cache", key_env="WSCF_CACHE_KEY")
y, sr = c.load_clip("BOX01/20261125/164913_001.wav")
print(sr, len(y), "samples")
PY
~~~

若后续需要中心直接回放边缘片段，可把 cache.dir 指到与中心 media.root 共享的卷，或在中心增加片段上传接口；当前实现不改契约。

### 7.3 断线重试

- 仅对网络错误、超时、HTTP 408/425/429/5xx 重试（reporter.retries 次，指数退避）。
- 重试仍失败的事件加密写入 outbox；启动时与每 flush_interval_s 秒尝试补发，按事件时间顺序，遇到网络错误立即停止并保留剩余。
- 4xx 视为载荷错误，直接丢弃并记录中心返回的 error.code/message，不入 outbox（避免毒丸事件反复重发）。

## 8. 常见报错

| 现象 | 原因 | 处理 |
|---|---|---|
| 环境变量 WSCF_CACHE_KEY 未设置 | 未加载密钥环境文件或 systemd EnvironmentFile 路径错 | 生成 64 位十六进制密钥写入 ~/.config/wscf/edge.env（600），手动运行先 export；单元里确认 EnvironmentFile=-/home/uw/.config/wscf/edge.env |
| 缓存密钥长度非法 | 用了口令/截断的密钥 | 用 python3 -c 'import secrets;print(secrets.token_hex(32))' 重新生成；不要用短口令 |
| 缺少 cryptography | 系统未装 python3-cryptography 且 user site 无 cryptography | sudo apt install python3-cryptography 或 /usr/bin/python3 -m pip install --user cryptography |
| KWS 模型文件缺失 | model_dir/prefix/int8 不匹配 | 核对目录内 tokens.txt 与 encoder/decoder/joiner-<prefix>[.int8].onnx；不要漏掉 -chunk-16-left-64 后缀 |
| 关键词文件第 N 行含非法拼音 token | 用了 xiao3 数字声调或拼音 token 不在 tokens.txt | 本模型用带调拼音、声母韵母分开，如 j iù m ìng @救命；参照 config/keywords.zh.txt，逐 token 对照模型 tokens.txt |
| 关键词文件编码错误 | 非 UTF-8 | 保存为 UTF-8（无 BOM）；注释行以 # 开头会被自动过滤成 prepared 副本 |
| AED 映射表中的 AudioSet 类名不在标签文件 | 模型/标签版本不一致 | 用中心同源 panns-cnn14-audioset 的 model.onnx + model.onnx.data + class_labels_indices.csv 整目录拷贝 |
| AED 加载失败 | PANNs 外部权重缺失 | 确认 model.onnx.data 与 model.onnx 同目录（缺权重时计算图只有 80 KB，加载会报错）；引擎用 onnxruntime 直连，不再走 sherpa AudioTagging |
| 音频输入失败: audio.input 未匹配到可读音频 | 路径/通配符错，或边缘没有演示 wav | 用绝对路径；演示素材从中心 demo-inputs/audio 拷贝；--once 只处理第一个文件 |
| arecord 采集中断 ... Device or resource busy | 设备被 pulseaudio/其他进程占用，或 card 号变化 | fuser -v /dev/snd/pcmC1D0c 查占用；arecord -l 确认 hw:1,0；必要时暂停 pulseaudio |
| Permission denied /dev/snd/... | uw 不在 audio 组且无 ACL | sudo usermod -aG audio uw 后重新登录；单元已带 SupplementaryGroups=audio |
| 启动失败: center_url 指向公网地址 | 默认只允许内网/回环 | 改内网地址；确有必要才设 reporter.allow_public_ip=true |
| 上报 HTTP 400 E_INVALID_PAYLOAD | 事件字段不符合中心版本契约 | 查日志里中心返回 message；确认中心与边缘同一提交；400 不会重试也不入 outbox |
| 上报网络异常 Connection refused / timed out | 中心未启动、IP/端口错、防火墙 | curl 中心 /v1/health；事件会留在 outbox，恢复后自动补发；outbox 达到 outbox_max 会丢最旧事件 |
| ModuleNotFoundError: numpy/sherpa_onnx 在 systemd 下出现 | 包装到了 anaconda 或别的 Python | 单元用 /usr/bin/python3，依赖用 /usr/bin/python3 -m pip install --user；确认 which python3 |
| 磁盘占用增长 | 长时间无命中但能量触发频繁，片段持续落盘 | 查看 du -sh data/cache；缩短 cache.retain_days 或调高 trigger.open_db 降低触发频率 |
| 事件已上报但中心线索级别低 | 边缘只命中单路证据 | 属中心判级逻辑（architecture §6）；边缘不参与分级，不要为了提级伪造 score/type |

## 9. 与中心联调检查清单

1. timedatectl status 显示系统时钟同步（事件 ts 与中心时间线一致，否则线索时间会偏）。
2. arecord -l 能看到 card 1，2 秒录音成功。
3. /usr/bin/python3 导入 numpy/soundfile/sherpa_onnx/cryptography 成功。
4. 两个模型目录文件齐全，du 大小与中心一致。
5. edge.yaml 的 center_url/node_id/box_id 与中心登记一致；密钥环境变量可读。
6. python -m edge.main --selftest 全 PASS。
7. 单文件 --once 能看到触发、KWS/AED 命中、加密落盘。
8. systemctl status wscf-edge 为 active，日志无 Traceback。
9. 中心 /v1/health 正常；命中后 /v1/clues 出现新线索，事件字段与 §7.1 一致。
10. 拔网线 1 分钟再恢复：日志出现 outbox 写入与补发，中心最终收到事件。
11. 7 天后 data/cache 中超期片段被自动清理（或手工把某文件 mtime 调老验证 purge）。
