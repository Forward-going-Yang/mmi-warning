# 边缘处理器基线（as-built）

状态：已交付 | 版本：1.0 | 更新：2026-11-25 | 责任人：实施组

记录边缘盒 UN-LAB-HS12G 的实际交付状态。与 [edge-deployment.md](edge-deployment.md) 的区别：后者讲怎么装，本文件讲现在是什么样。

## 1. 主机

| 项 | 值 |
|---|---|
| SSH 别名 | `uw` |
| 地址 | 192.168.1.164 |
| 系统 | Ubuntu 22.04.5 LTS，内核 6.8.0-138-generic |
| 架构 | x86_64 |
| CPU | 16 核 |
| 内存 | 15 GiB |
| 存储 | NVMe 938G，已用 358G / 可用 533G |
| 用户 | `uw`，在 sudo、docker、audio 组 |
| 音频设备 | `hw:1,0`（USB Audio and HID），arecord 实测可采 16 kHz 单声道 |

## 2. 运行时环境

| 项 | 值 |
|---|---|
| 系统 Python | 3.10.12 |
| pip | 22.0.2（系统） |
| 依赖安装方式 | `pip3 install --user`（无 venv，系统 Python 直接可用） |
| 站点目录 | `~/.local/lib/python3.10/site-packages` |

已装库：

| 库 | 版本 |
|---|---|
| sherpa-onnx | 2.0.3（含 sherpa-onnx-core） |
| onnxruntime | 1.23.2 |
| numpy | 2.2.6 |
| soundfile | 0.14.0 |
| requests / PyYAML | 系统自带（Ubuntu 22.04） |

依赖清单见仓库 `requirements-edge.txt`。

## 3. 网络

| 目标 | 可达性 |
|---|---|
| 中心 API `http://192.168.1.142:8080` | 可达，POST /v1/events 实测 201 |
| `pypi.tuna.tsinghua.edu.cn` | 可达，用于装依赖 |
| `mirrors.aliyun.com` 的 pypi 包索引 | 索引可达，但**下载实测卡死 6 分钟零进度**，不要用 |
| `pypi.org` / 清华根索引 `/simple/` | 不可达或超慢 |
| GitHub / registry-1.docker.io / ghproxy.net | 不可达 |
| `hf-mirror.com` | 可达 |
| Docker | 已装 29.1.3，用户可免 sudo，但镜像仓库不可达，暂不用 |

## 4. 目录布局

| 路径 | 内容 |
|---|---|
| `~/wscf` | git 仓库，与开发机同一提交 |
| `~/wscf/models` | KWS 与 AED 模型，共 579 MB |
| `~/wscf/data/cache` | AES-256-GCM 加密片段与 outbox，权限 700 |
| `~/wscf/logs` | 服务日志 |
| `~/.config/wscf/edge.env` | `WSCF_CACHE_KEY`，权限 600 |
| `~/wscf/edge.yaml` | 运行期配置（已 gitignore） |

## 5. 模型

| 模型 | 路径 | 大小 |
|---|---|---|
| KWS Zipformer 3.3M（中文） | `models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01` | 36 MB |
| PANNs CNN14（声学事件） | `models/panns-cnn14-audioset` | 313 MB |
| ~~CED audio-tagging base~~（已弃用） | `models/sherpa-onnx-ced-base-audio-tagging` | 543 MB |

自中心 `models/` 打包传输，sha256 `4d6db55c…4ffea65` 校验一致。

## 6. 服务

| 项 | 值 |
|---|---|
| systemd 单元 | `wscf-edge.service`（文件/麦克风识别循环）与 `wscf-edge-ingest.service`（接收节点音频），**均 enabled + active** |
| 节点接入端口 | 8765，`POST /v1/node/audio`，白名单 192.168.1.0/24 |
| 音频上传开关 | `Environment=WSCF_UPLOAD_AUDIO=1`（事件附带音频，中心才能转写） |
| 运行用户 | `uw`，`SupplementaryGroups=audio` |
| 启动脚本 | `python3 -m edge.main --config edge.yaml` |
| 依赖 | `After=network-online.target`，`Restart=on-failure` |
| 安装方式 | `sudo bash deploy/install-edge.sh`（幂等，可重复执行） |
| 密钥注入 | `EnvironmentFile=/home/uw/.config/wscf/edge.env` |
| 重启验证 | 已通过：整机重启后自动拉起，约 20 秒开始产出，0 失败单元 |
| 常态资源 | CPU 约 13%，常驻内存约 480 MB |

### 6.1 当前运行参数

| 键 | 值 | 说明 |
|---|---|---|
| `audio.source` | `file` | 演示用回放模式 |
| `audio.input` | `models/sherpa-onnx-kws-.../test_wavs/*.wav` | 模型自带音频，仓库内无 demo 音频时用它 |
| `audio.loop` | `true` | 循环播放 |
| `audio.realtime` | **`true`** | 必须为 true，否则空转跑飞（见 §6.2） |
| `kws.keywords` | `config/keywords.zh.txt` | 233 条中文关键词（2026-11-26 扩容，原 17 条备份为 `keywords_min17.zh.txt.bak`） |

### 6.2 已知陷阱：`realtime: false` 会空转跑飞

文件模式默认按最高速消费音频，不按真实时间节奏。配上 `loop: true` 会形成「瞬间消费完一整段音频」的循环，触发持续、片段封顶 60 秒：

| 现象 | 正常值 | 异常值 |
|---|---|---|
| CPU | 约 13% | 425% |
| 缓存增长 | 60 秒约 368 KB | 50 秒 69 MB |
| 片段时长 | 4 - 11 秒 | 反复 60000 ms 封顶 |

处理：`sed -i 's/realtime: false/realtime: true/' edge.yaml` 后 `sudo systemctl restart wscf-edge`，并清理 `~/wscf/data/cache/*`。

### 6.3 无关失败单元

Ubuntu 自带 `apport-autoreport.service` 会在服务器上失败，与本项目无关。已 `systemctl mask`：

```bash
sudo systemctl disable --now apport.service apport-autoreport.service
sudo systemctl mask apport.service apport-autoreport.service
sudo systemctl reset-failed
```

## 7. 关键约束

| 项 | 说明 |
|---|---|
| 采样率 | 固定 16 kHz，改其他值会被配置校验拒绝 |
| 关键词格式 | 拼音 token 必须来自模型 `tokens.txt`，声母与带调韵母分开（如 `j iù m ìng @救命`）。用 `xiao3` 数字声调格式会被拒绝 |
| 音频输入 | `file` 模式需目录中存在 wav；`mic` 模式用 `hw:1,0` |
| 上报 | 仅访问 `center_url`，公网地址默认拒绝 |
| 片段 | 边缘加密留档 7 天滚动；`clip_ref` 指向边缘本地文件，中心不能直接回放（见 edge-deployment.md §7.2） |

## 8. 已执行验证

| ID | 项 | 结果 |
|---|---|---|
| E-01 | 依赖可用 | 通过：sherpa-onnx 2.0.3 / onnxruntime 1.23.2 / soundfile 0.14.0 / numpy 2.2.6 全部 import 成功 |
| E-02 | 自检 | 通过：`--selftest` 7 项 PASS（配置/加密缓存/能量触发/KWS/AED/上报端点） |
| E-03 | 能量触发 | 通过：标准 4020 ms 片段，3 帧不触发 / 4 帧触发，70 s 持续声封顶 60000 ms，稳定噪声 0 误触发 |
| E-04 | KWS 真实命中 | 通过：4.wav 命中「女儿」offset 3060 ms，conf 0.80 |
| E-05 | 加密留档 | 通过：片段落盘 147917 B，目录 700 / 文件 600 |
| E-06 | 上报中心 | 通过：POST /v1/events 201 Created，中心日志来源 192.168.1.164 |
| E-07 | 中心生成线索 | 通过：C-000007，level 3 / low（单关键词无上下文，符合分级规则） |
| E-08 | 无命中不上报 | 通过：0.wav 触发但无 KWS/AED 命中，仅加密留档，reported=0 |
| E-09 | 非法 token 拒绝 | 通过：`he`（应为 `h e`）被校验拦截并给出格式提示 |
| E-10 | 自启动 | 通过：整机重启后 `wscf-edge` 自动 active，20 秒内产出日志 |
| E-11 | 资源占用 | 通过：常态 CPU 约 13%，内存约 480 MB |
| E-12 | 失败单元 | 通过：mask apport 后为 0 |
| E-13 | 节点音频接入 | 通过：`POST /v1/node/audio` 返回 200，/health 正常，8765 监听 |
| E-14 | 节点→中心全链路 | 通过：正常音频 events=0（0.56 s）；异常音频 events=1、reported=1（3.67 s） |
| E-15 | 中心转写 | 通过：线索 C-000046 证据含 `text/transcript` 整句转写原文 |

## 9. 运维

```bash
# 状态与日志
systemctl status wscf-edge
journalctl -u wscf-edge -f
tail -f ~/wscf/logs/edge.log

# 重启
sudo systemctl restart wscf-edge

# 自检
set -a; . ~/.config/wscf/edge.env; set +a
cd ~/wscf && python3 -m edge.main --config edge.yaml --selftest

# 干跑（不上报中心）
python3 -m edge.main --config edge.yaml --once --no-report
```

## 10. 遗留项

| 项 | 影响 | 建议 |
|---|---|---|
| 未配置 SSH 公钥 | 只能密码登录 | 录入运维公钥 |
| 麦克风实时链路未整链验证 | 只验证了 arecord 可采集 | 接真实麦克风后把 `audio.source` 改 `mic`、`device: hw:1,0` |
| 当前跑的是模型自带测试音频 | 不是监所场景素材 | 换成 `demo-inputs/audio/*.wav` 前需先生成演示音频 |
| 片段不在中心 | 中心无法回放边缘证据 | 正式版由中心拉取或改上传策略 |
| 关键词覆盖 | 已扩至 233 条（2026-11-26） | 继续按现场语料扩充，改词表不需重训 |
