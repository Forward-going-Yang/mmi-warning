# XIAO ESP32S3 Sense 感知节点固件

状态：**已在实板联调通过（2026-11-28）**；声学链路 PDM→边缘KWS→中心L1→推送 已验证。

| 项 | 结果 |
|---|---|
| 编译器 | arduino-cli 1.6.0 + `esp32:esp32@4.0.0`（XIAO_ESP32S3） |
| 编译结果 | **成功**：1,082,896 B（32% Flash），全局变量 48,528 B（14% RAM） |
| 产物 | `build/xiao_esp32s3_sense.ino.merged.bin`（8.0 MB，从 0x0 烧） |
| 上板验证 | **已通过**：录音/触发/上传/边缘KWS/中心L1/推送 全链路 |

## 0. ⚠ 改 EDGE_URL 后必须重算镜像校验（2026-12-06 踩坑记录）

直接用二进制替换固件里的 URL 字符串（同长度）会**破坏 ESP 镜像的 checksum + 尾部 SHA256**，
板子会启动循环：`E: esp_image: Checksum failed. Calculated 0xfc read 0xfd`。

正确做法二选一：
1. 改源码重新编译（推荐）；
2. 或按下面流程修补并重算（本次已用方法 2 救回，产物 `build/xiao_esp32s3_sense.ino.merged-repaired.bin`）：
   - merged bin 布局：bootloader 0x0 / 分区表 0x8000 / otadata 0xE000 / **app0 0x10000**；
   - app0 镜像末尾：checksum 字节（约 0x12229F）+ 32B SHA256；
   - 改 URL 后把 checksum 字节改成 bootloader 报的 "Calculated" 值，
     再对 `app0_start .. checksum+1` 重算 SHA256 写入原位置；
   - 若 OTA 数据区（0xE000）残留旧状态导致仍不启动，把 0xE000 整段写 0xFF 强制回 app0。

## 0.1 从 .156 通过 USB 刷写（板子插在 .156 时）

```bash
# 一次性
/home/wscf/miniconda3/envs/wscf/bin/pip install esptool
# 刷写（板子 USB 在 /dev/ttyACM0，需 sudo）
echo 123456 | sudo -S -p '' /home/wscf/miniconda3/envs/wscf/bin/python -m esptool \
  --chip esp32s3 -p /dev/ttyACM0 -b 460800 write-flash 0x0 /home/wscf/xiao_esp32s3_sense_merged_156_repaired.bin
```
刷完复位后看 `curl http://192.168.1.100/status`：`uploads` 增长、`last_http_code=200`、`up_dropped` 不再增长即正常。

## 1. 硬件

| 项 | 值 |
|---|---|
| 板卡 | Seeed Studio XIAO ESP32S3 **Sense**（带 PDM 麦克风 + 摄像头 + SD 槽） |
| 芯片 | ESP32-S3，双核 240 MHz，8 MB PSRAM（Sense 版） |
| 麦克风 | 板载 PDM，**CLK=GPIO42，DATA=GPIO41** |
| 采样 | 16000 Hz / 16-bit / 单声道（模型要求，不可改） |
| 联网 | 2.4 GHz Wi-Fi（不支持 5 GHz） |

## 2. 固件在做什么

```text
PDM 麦克风 → 20 ms 分帧 → 高通 150 Hz → 算 RMS
   ├─ 未触发：写入 2 秒环形缓冲（PSRAM）
   └─ 越过触发门限（-40 dBFS 且 比底噪高 10 dB，连续 3 帧）
        ↓ 立刻开始录制（预录 2 秒已生效，无冷却）
        录满 4 秒（2s 预录 + 2s）→ 发首传
        ├─ 边缘没命中（need_extended=false）→ 立刻停止，本段结束
        └─ 边缘命中（need_extended=true）→ 继续录
             ├─ 静音满 2 秒 → 发续传（首传之后的音频）
             └─ 到 60 秒上限 → 发续传
```

> **没有冷却机制**：能量到阈值就开始录，前一段发完下一段可立即开始。
> 代价：持续嘈杂环境会连续录制/上传（这是按需求刻意保留的行为）。

关键参数都在文件头部宏里：门限、预录、上限、URL、NODE_ID。

## 3. 编译（两种方式任选）

### A. Arduino IDE / arduino-cli（推荐先用这个）

本仓库已内置离线工具链（`.tools/`，已 gitignore）。**必须用下面命令编译**（带 PSRAM 参数）：

```bash
cd ~/Games/WSCF
bash scripts/build_node.sh
```

> ⚠️ 关键：XIAO 板型默认**不开 PSRAM**，必须加 `--build-property build.defines=-DBOARD_HAS_PSRAM --build-property build.psram_type=opi`；
> 否则 2 秒环形缓冲 + 60 秒片段申请不到内存（启动会打印 `PSRAM 分配失败`）。
> 注：`psramFound()` 可能显示 0（标志位问题），但 `spiram_total=8388608` 说明 8 MB 实际可用。

已踩过的坑：

1. `.ino` 文件名必须与目录同名（`xiao_esp32s3_sense.ino`）
2. core 4.0.0 的 `ESP_I2S` 库只提供 `I2SClass`，**需自己实例化** `I2SClass i2s;`
3. HOME 只读：需 `ARDUINO_DIRECTORIES_DATA` 指向工作区，并设 `build_cache.path`


### B. PlatformIO

见 `platformio.ini`（需 pioarduino 的 Arduino 3.x 平台）。

## 4. 烧录

```bash
# 板子插到开发机（USB-C 数据口），确认串口
PYTHONPATH=.tools/flash python3 -c "from serial.tools import list_ports;print([p.device for p in list_ports.comports()])"

# 用 arduino-cli 烧（自动处理分区）
arduino-cli upload -p /dev/ttyACM0 --fqbn esp32:esp32:XIAO_ESP32S3 firmware/xiao_esp32s3_sense

# 或直接用已编译的 merged bin
PYTHONPATH=.tools/flash python3 -m esptool --chip esp32s3 -p /dev/ttyACM0 -b 921600 \
  write-flash 0x0 build/xiao_esp32s3_sense.ino.merged.bin
```

**串口权限**（Linux 常见坑）：

```bash
sudo usermod -aG dialout $USER      # 重新登录生效
# 或临时：
sudo chmod 666 /dev/ttyACM0
```

## 4.1 采基线：/record 接口（2026-12-04）

固件新增一个只读接口，用来在**不插 USB** 的情况下从板子取一段原始音频：

    GET http://<板子IP>/record?seconds=6     # seconds 1~20，默认 6

返回 JSON（分块传输）：

    {"node_id":"cell-07-bed-01","sample_rate":16000,"channels":1,
     "audio_format":"pcm_s16le","seconds":6.00,"level_dbfs":-24.3,
     "audio_b64":"<base64 PCM>"}

行为与口径：

- 采集走与流式上传**同一个 I2S 通道 + 同一个高通滤波 + 同一个固定增益 4.0x**，
  所以用它采的基线可以给在线监测用；
- 录制期间主循环被占用，**这几秒的流式切片会缺一段**（不会补发）；
  人工采基线可接受，别在值守/演示时频繁触发；
- 一次最长 20 秒（PSRAM：20s ≈ 640 KB），更长的请分段；
- 只读，不改任何状态、不落盘、不影响触发与上报逻辑。

电脑端直接用仓库里的 Demo 拉：

    .venv-portal/bin/python scripts/emotion_demo.py --board http://192.168.1.100 --fetch 6

**刷机只需一次**（USB-C），之后板子通电联网即可反复无线采集；
本机没有串口设备时无法代刷，需在有板子的机器上执行 §4 的命令。

## 5. 联调验收（对着 `docs/node-integration.md` §8）

| # | 操作 | 期望 |
|---|---|---|
| 1 | 正常说话（不含词表） | 串口无 `[trig]`，边缘 `events=0` |
| 2 | 说「救命」 | `[trig]` → `[http] primary ok` → 中心 L1 + 双角色推送 |
| 3 | 摔玻璃杯 | AED 命中 → 中心 L2 |
| 4 | 说「今晚开饭」 | 黑话探针 → 中心按作息 L2 或留档 |
| 5 | 断网 30 秒 | 重试记录；恢复后补发（正式版） |

## 6. 已知未做（到货后按需补）

| 项 | 说明 |
|---|---|
| 离线队列 | 现在只重试 3 次；建议写 SD 卡或 NVS 环形队列 |
| 心跳 | 边缘暂无 `/v1/node/heartbeat`，看板看不到节点在线状态 |
| 时间同步 | 固件**不发送 ts**（已改为由边缘按接收时刻打点）；后续接 SNTP 后可发真实时刻 |
| 两级续传的“静音提前结束” | 现在续传到触发片段实际长度，未做“最多 60 秒”的二次延长 |
| 功耗 | 未做休眠/降频，Sense 常开约 100–150 mA |
## 7. 编译工具链的获取（开发机网络受限）

开发机实测：**CPU/磁盘/内存都够**（i5-1155G7 8 线程、292 GB 可用、可用内存约 1.9 GB），
但 **下载带宽是瓶颈**：

| 源 | 实测速度 |
|---|---|
| GitHub（ESP32 工具链） | **3 KB/s**（318 MB 需数十小时） |
| Espressif 中国镜像 | 404 / 不可用（工具链文件名不匹配） |
| 中心机拉 GitHub | 342 B/s |

因此工具链需要从别处获取，三选一：

| 方案 | 做法 |
|---|---|
| **A. Windows 上编译（推荐）** | 装 Arduino IDE + `esp32 by Espressif` core，打开 `xiao_esp32s3_sense.ino`，选 `XIAO_ESP32S3`，编译/上传；或导出 `.merged.bin` 给 Linux 用 esptool 烧 |
| **B. 拷贝 core 目录** | 任意网络好的机器执行 `arduino-cli core install esp32:esp32`，把生成的 `packages/esp32` 整个目录拷到开发机 `.tools/arduino15/packages/`，之后可本地编译 |
| **C. 给开发机配代理** | `export https_proxy=http://<proxy>:<port>` 后重跑 `.tools/install_core.sh`（脚本已备好） |

工具链装好后，本地编译/烧录：

```bash
bash .tools/install_core.sh          # 若用方案 C
bash scripts/flash_node.sh /dev/ttyACM0
```

## 8. 与板子文档的对照（引脚/参数已核实）

| 项 | 板子文档 | 本固件 | 一致性 |
|---|---|---|---|
| 麦克风引脚 | GPIO41=DATA、GPIO42=CLK | `i2s.setPinsPdmRx(42, 41)` | ✅ |
| 采样 | 16 kHz 最稳定（官方） | `SAMPLE_RATE 16000` | ✅ |
| 位深/声道 | 仅 16 bit / 单声道 | PCM16 单声道 | ✅ |
| 预录 | 2 秒 ≈ 64000 字节 | 环形缓冲 2 秒（PSRAM） | ✅ |
| 上传方式 | 官方例程为 UDP 推流 | **HTTP + 两级回传**（见 docs/node-integration.md §1.1） | ⚠️ 有意差异 |
| 防误触发 | 静音期 + 连续多次超限 | 连续 3 帧（60ms）+ 释放迟滞 500ms | ✅ |
| 功耗 | Wi-Fi active ≈100 mA，500 mAh 撑 4–5 h | 未做低功耗（见 §7.2） | ⚠️ 待解决 |

## 9. 功耗提醒（板子文档的核心结论）

节点要「一直听」就无法深度睡眠：

| 电池 | 预估续航 |
|---|---|
| 500 mAh | 4–5 小时 |
| 2000 mAh | 18–20 小时 |

三个现实方案：大电池轮换、有线供电（监室点位更现实）、只在高风险时段开启（牺牲覆盖率）。
## 10. 离线工具链清单（自己编译时缺什么）

### 方式一：Windows Arduino IDE（最省事）

1. 装 Arduino IDE 2.x
2. 开发板管理器 URL：`https://espressif.github.io/arduino-esp32/package_esp32_index.json`
   （国内慢可试 `https://dl.espressif.cn/dl/package_esp32_index.json`）
3. 安装 `esp32 by Espressif Systems`（4.0.0 或 3.x）
4. 打开 `firmware/xiao_esp32s3_sense/xiao_esp32s3_sense.ino`，改 4 个配置：
   `WIFI_SSID` / `WIFI_PASS` / `EDGE_URL` / `NODE_ID`
5. 开发板选 **XIAO_ESP32S3**，端口选 COM，上传
6. 若要在 Linux 侧烧：编译时导出 `.merged.bin` 给开发机

### 方式二：把工具链拷到开发机（我在 Linux 编译）

开发机已有 `arduino-cli 1.6.0` 与 `esptool 5.7.0`，只缺 ESP32 平台。需要这 4 个文件：

| 文件 | 大小 | 放到开发机路径 |
|---|---|---|
| `esp32-core-4.0.0.zip` | 60 MB | `.tools/arduino-dl/` |
| `xtensa-esp-elf-15.2.0_20251204-x86_64-linux-gnu.tar.gz` | 318 MB | 同上 |
| `esp32s3-libs-4.0.0.zip` | 79 MB | 同上 |
| `esptool-v5.3.1-linux-amd64.tar.gz` | 80 MB | 同上 |

下载地址（GitHub 慢的话前面加 `https://ghfast.top/`）：

```text
https://github.com/espressif/arduino-esp32/releases/download/4.0.0/esp32-core-4.0.0.zip
https://github.com/espressif/crosstool-NG/releases/download/esp-15.2.0_20251204/xtensa-esp-elf-15.2.0_20251204-x86_64-linux-gnu.tar.gz
https://github.com/espressif/arduino-esp32/releases/download/4.0.0/esp32s3-libs-4.0.0.zip
https://github.com/espressif/esptool/releases/download/v5.3.1/esptool-v5.3.1-linux-amd64.tar.gz
```

拷进去后执行：

```bash
bash .tools/install_min_core.sh   # 会校验并安装（离线复用已下载文件）
arduino-cli compile --fqbn esp32:esp32:XIAO_ESP32S3 firmware/xiao_esp32s3_sense
```

> 开发机已实测：GitHub 直连 3 KB/s、幽灵加速 `ghfast.top` 约 500 KB/s；
> 乐鑫中国镜像和常见 ghproxy 大多不可用（404/超时）。
## 11. 第一次自己烧（照抄版）

> 目标：改 WiFi → 编译 → 烧录 → 看到串口日志。预计 15 分钟（编译 1 分钟，下载已就绪）。

### 第 1 步：改配置（4 个宏）

用编辑器打开 `firmware/xiao_esp32s3_sense/xiao_esp32s3_sense.ino`，改文件顶部：

```cpp
static const char *WIFI_SSID = "你的WiFi名";      // 必须 2.4GHz
static const char *WIFI_PASS = "你的WiFi密码";
static const char *EDGE_URL  = "http://192.168.1.164:8765/v1/node/audio";
static const char *NODE_ID   = "cell-07-bed-01";
```

改完保存。

### 第 2 步：接板子 + 给权限

```bash
# 板子插 USB-C 数据口（不是充电线）
ls -l /dev/ttyACM*
# 如果提示权限不足：
sudo usermod -aG dialout $USER    # 然后注销重登，或新开终端
# 临时方案：
sudo chmod 666 /dev/ttyACM0
```

### 第 3 步：编译

```bash
cd ~/Games/WSCF
export ARDUINO_DIRECTORIES_DATA=$PWD/.tools/arduino15
.tools/arduino-cli/arduino-cli compile \
  --fqbn esp32:esp32:XIAO_ESP32S3 \
  --output-dir build \
  firmware/xiao_esp32s3_sense
```

成功时应看到：

```
Sketch uses 1082896 bytes (32%) of program storage space.
```

### 第 4 步：烧录 + 看日志

```bash
bash scripts/flash_node.sh /dev/ttyACM0
```

脚本会：读芯片 → 烧 8 MB merged bin → 打开串口监视。

**预期串口输出**：

```
[boot] XIAO ESP32S3 Sense node
[boot] PDM 16k 单声道就绪
[wifi] ok ip=192.168.1.xxx
```

拍手或说话测试：

```
[trig] -32.5 dBFS，开始录制
[http] primary ok bytes=152881 need_ext=0
```

### 第 5 步：确认中心收到

在开发机另开终端：

```bash
curl -s 'http://192.168.1.142:8080/v1/clues?limit=3' | head -c 600
```

看板：<http://192.168.1.142:8501> → 实时线索。

## 12. 常见问题（自己跑时对照）

| 现象 | 原因 | 处理 |
|---|---|---|
| `ls /dev/ttyACM*` 没有 | 线是充电线 / 板子没进串口模式 | 换数据线；按住 BOOT 插 USB 再松开 |
| `Permission denied: '/dev/ttyACM0'` | 不在 dialout 组 | `sudo usermod -aG dialout $USER` 后重登 |
| `Failed to connect to ESP32-S3` | 板子没进下载模式 | 按住 BOOT → 点 RESET → 松开 BOOT → 重新烧 |
| 编译报 `ESP_I2S does not name a type` | 用了老版 core（2.x） | 必须 `esp32:esp32@4.0.0`（本项目已内置） |
| 编译报 `Cannot create build cache directory` | HOME 只读/无权限 | 已配 `build_cache.path`，确认 `ARDUINO_DIRECTORIES_DATA` 指向 `.tools/arduino15` |
| `[wifi] fail` 反复重试 | 连了 5 GHz / 密码错 | 换 2.4 GHz；核对密码 |
| 有 `[trig]` 但无 `[http]` | 边缘地址错 / 边缘没起 | `curl http://192.168.1.164:8765/health` 确认 |
| `[http] primary ok` 但中心无线索 | 边缘没上报成功 | 看边缘日志 `journalctl -u wscf-edge --since '-5 min'` |

## 13. 不需要你做的

- 不用装 Arduino IDE（工具链已在 `.tools/`）
- 不用装驱动（Linux 自带 CDC-ACM）
- 不用手动进下载模式（esptool 会自动复位）
## 14. 固件修复记录（2026-11-28，首次上板前）

| 问题 | 修复 |
|---|---|
| `ts` 用 `millis()`（上电秒数）发送 | **省略 ts**，由边缘用收到时刻打时间戳；否则中心会当成 1970 年 → 夜间判断 → 黑话误升 L2 |
| 请求体用 `String` 拼接（4 秒 b64≈171 KB，内部 RAM 只剩 ~279 KB） | 请求体改为 **PSRAM 缓冲 + `http.POST(buf,len)`**，避免第一次触发就 OOM |
| 烧录脚本找旧文件名 `xiao_node.ino.merged.bin` | 改为 `xiao_esp32s3_sense.ino.merged.bin`，并支持回退到内置 `arduino-cli` |

> 凭据提醒：`WIFI_SSID/WIFI_PASS` 改完**不要提交进 git**；仓库里始终保留 `CHANGE_ME` 占位符。

## 15. 已知未做（更新）

| 项 | 说明 |
|---|---|
| SNTP 对时 | 固件不发送 `ts`，由边缘打时间戳（已实现）；后续接 SNTP 可发真实时刻 |
| 离线队列 | 现在只重试 3 次；建议写 SD 卡或 NVS 环形队列 |
| 续传二次延长 | 续传只发触发片段实际长度，未做「最多 60 秒」的二次延长 |
| 功耗 | 未做休眠/降频，Sense 常开约 100–150 mA |
## 16. 2026-11-28 实板联调记录

首次上板（MAC `a4:cb:8f:d3:27:50`，8MB Flash / 8MB PSRAM）实测：

```text
[boot] XIAO ESP32S3 Sense node（仅音频，不用摄像头）
[boot] CPU 80 MHz, PSRAM found=0 size=0
[psram] heap8bit=8708028 spiram_total=8388608 spiram_free=8386096
[psram] ring=0x3c1009d0 clip=0x3c1105d4 (need ring=64000 clip=1920000 bytes)
[boot] PDM 16k 单声道就绪
[trig] -23.6 dBFS（阈值 -45.0 / 底噪 -59.9），开始录制
[wifi] ok ip=192.168.1.100
[seg] 达到上限 128000 字节，先发首传
[http] 待发送 128000 字节 PCM（8.0 秒）
[http] primary ok bytes=341541 need_ext=0
```

边缘侧日志：

```text
INGEST node=cell-07-bed-01 ip=192.168.1.100 bytes=341541 elapsed_ms=744 kws=0 aed=0 events=0 status=200
```

修复/调整：

| 项 | 说明 |
|---|---|
| PSRAM | 板型默认关闭，编译必须带 `-DBOARD_HAS_PSRAM` + `psram_type=opi`（已封装到 `scripts/build_node.sh`） |
| 自适应门限 | 环境底噪高（-24 dBFS）会一直触发：改为 `max(-45, 底噪+8dB)`，连续 3 帧才触发 |
| 强制首传 | 噪声环境可能永不静音：录满 8 秒先发首传，不再无限等静音 |
| 冷却 | 每次上报后 10 秒冷却，避免连续刷流量 |
| 省电 | CPU 80 MHz、WiFi modem sleep、不初始化摄像头/SD |
| 等 WiFi | 触发后最多等 12 秒 WiFi 就绪再发，避免开机丢第一批 |
## 17. 怎么确认板子在录音、在转发（常用命令）

### 17.1 看板子自己的串口（开发机，最直接）

```bash
cd ~/Games/WSCF
PYTHONPATH=.tools/flash python3 -m serial.tools.miniterm /dev/ttyACM0 115200
```

看到 `[trig] ... 开始录制` → `[seg] 静音收尾` → `[http] primary ok` 就是「录到并传出去了」。

### 17.2 看边缘是否收到（边缘机，实时）

```bash
ssh uw
cd ~/wscf && bash scripts/watch_node.sh 192.168.1.100
```

每收到一次上传打印一行：`bytes=... kws=... aed=... events=...`。

### 17.3 看某几条录音的内容（边缘机）

```bash
ssh uw
cd ~/wscf
set -a; . ~/.config/wscf/edge.env; set +a
python3 scripts/board_clip_report.py -n 5 --export
```

输出：时间 / 时长 / RMS / 大小 / KWS / AED，并导出最新一条到 `/tmp/board_latest.wav`。

### 17.4 看中心是否出线索

```bash
curl -s 'http://192.168.1.142:8080/v1/clues?limit=3'
```

或看板 <http://192.168.1.142:8501>。

## 18. 板子是不是实时转录？

**不是。** 板子只做三件事：采集 → 触发 → 上传。

| 环节 | 在哪做 |
|---|---|
| 录音 / 触发 / 上传 | **板子** |
| 关键词 KWS / 声学事件 AED | **边缘盒** |
| 整句转写（ASR） | **中心**（SenseVoice） |
| 语义研判 / 分级 / 推送 | **中心** |

且中心转写只在「边缘 KWS/AED 命中并上报」时才发生；不命中的音频留在边缘加密缓存，不上传中心。

## 19. 采集机制与参数（2026-11-28：去掉冷却）

### 19.1 机制（按需求文档：预录 + 首传 + 续传）

| 阶段 | 时长 | 说明 |
|---|---|---|
| 预录 | 2 秒 | 环形缓冲，触发瞬间已包含触发前 2 秒 |
| 首传 | 4 秒 | 2 秒预录 + 2 秒实时；发边缘识别 |
| 续传 | ≤ 60 秒 | 边缘命中后继续录，**静音满 2 秒就发**；60 秒只是硬上限 |
| 冷却 | **无** | 能量到阈值立即开始下一段 |

### 19.2 触发参数

| 参数 | 值 | 说明 |
|---|---|---|
| `TRIGGER_DBFS` | **-40 dBFS** | 绝对门限（略敏感） |
| 自适应余量 | 底噪 + **10 dB** | 稳态噪声不触发 |
| `TRIGGER_FRAMES` | **3 帧（60ms）** | 防咳嗽/关门 |
| `RELEASE_DBFS` / 余量 | -45 dBFS / 底噪+6 dB | 续传结束判静音 |
| `RELEASE_FRAMES` | **100 帧（2 秒）** | 静音满 2 秒就结束并发送 |
| 首传长度 | **4 秒**（`PRIMARY_MS`） | 2s 预录 + 2s |
| 续传上限 | **60 秒**（`MAX_CLIP_MS`） | 超过截断 |

### 19.3 调参指南

| 想要 | 改什么 |
|---|---|
| 更容易触发 | `TRIGGER_DBFS` → -45/-50 |
| 更少误报 | `TRIGGER_DBFS` → -35，或余量 10→14 |
| 首传更长 | `POST_ROLL_MS` → 3000（首传变 5 秒） |
| 续传更长 | `MAX_CLIP_MS` → 120000（需确认边缘 `continuation_max_s`） |
| 更抗突发噪声 | `TRIGGER_FRAMES` → 4 |

### 19.4 边缘侧配套（已改）

`edge/config.py` 的 `continuation_ttl_s` 从 **8 秒** 改为 **65 秒**：
节点可能录到 60 秒才发续传，8 秒等待会导致边缘提前用首段兜底（并让续传到不了）。

### 19.5 已修：续传 410（request_id 解析 bug）

固件解析 `request_id` 时写死 `p += 15`，而前缀 `"request_id":"` 只有 **14** 个字符，
导致 request_id 少首字母（`req-xxx` → `eq-xxx`）→ 边缘 410 丢续传。已改 `strlen()`。

### 19.6 [stat] 是什么

```text
[stat] up=90s rssi=-40dBm heap=264320 psram_free=6375052 temp=39.4C trig=0 up_ok=0 code=0
```

每 30 秒一行的**运行状态**（不是冷却）：

| 字段 | 含义 |
|---|---|
| `up` | 运行秒数 |
| `rssi` | WiFi 信号 |
| `heap` / `psram_free` | 内部内存 / PSRAM 剩余 |
| `temp` | 芯片温度（40–70 °C 正常） |
| `trig` / `up_ok` | 累计触发次数 / 成功上报次数 |
| `code` | 最近一次 HTTP 状态码（200 正常） |

## 20. 监控板子：没有 SSH，用状态页 + 串口（2026-11-28 实测）

> **ESP32-S3 不是 Linux，没有 SSH、没有 systemd、没有文件系统可登录。**
> 监控方式有三种，按方便程度排序：

### 20.1 HTTP 状态页（最方便，远程即可）

固件在 80 端口开了状态接口：

```bash
curl -s http://192.168.1.100/status
```

实测返回：

```json
{"node_id":"cell-07-bed-01","uptime_s":7,"wifi":true,"ip":"192.168.1.100",
 "rssi_dbm":-41,"heap_free":262396,"psram_free":6374948,"temp_c":44.4,
 "triggers":1,"uploads":1,"last_http_code":200}
```

| 字段 | 含义 | 正常范围 |
|---|---|---|
| `wifi` / `rssi_dbm` | 网络状态 / 信号 | true；-30 ~ -70 dBm（>-75 偏弱） |
| `heap_free` | 内部内存剩余 | > 80 KB |
| `psram_free` | PSRAM 剩余 | > 5 MB |
| `temp_c` | **芯片温度** | 40–70 °C 正常；> 80 °C 会自动降频 |
| `triggers` / `uploads` | 累计触发 / 成功上报 | 持续增长说明在工作 |
| `last_http_code` | 最近一次上报状态码 | 200 正常；0 表示连不上边缘 |

重启板子（等同断电重开，不丢固件）：

```bash
curl -s http://192.168.1.100/reboot
```

### 20.2 串口（最直接，需 USB）

```bash
cd ~/Games/WSCF
PYTHONPATH=.tools/flash python3 -m serial.tools.miniterm /dev/ttyACM0 115200
```

每 30 秒自动打印一行状态：

```text
[stat] up=120s rssi=-41dBm heap=262396 psram_free=6374948 temp=44.4C trig=3 up_ok=2 code=200
```

### 20.3 边缘日志（看网络侧收到了什么）

```bash
ssh uw
cd ~/wscf && bash scripts/watch_node.sh 192.168.1.100
```

## 21. 怎么算“正常运行”

| 检查 | 命令 | 期望 |
|---|---|---|
| 板子在线 | `ping 192.168.1.100` | 通 |
| 板子状态 | `curl -s http://192.168.1.100/status` | `wifi:true`、`temp_c` 40–70、`last_http_code:200` |
| 在录音/上传 | 串口看到 `[trig]`/`[http] primary ok` | `uploads` 持续增长 |
| 边缘收到 | `bash scripts/watch_node.sh` | 有 `INGEST ... bytes=...` |
| 中心出线索 | `curl .../v1/clues?limit=3` | 命中时出现 L1/L2 |

## 22. 正常关机 / 重启

ESP32 **没有操作系统**，不存在“关机流程”：

| 操作 | 方法 | 说明 |
|---|---|---|
| 断电 | 直接拔 USB / 断 5V | **安全**：固件不做本地持久化写入，不会损坏数据 |
| 重启 | `curl http://192.168.1.100/reboot` 或按板上 RESET | 重启后自动重连 WiFi、自动继续工作 |
| 停止工作 | 断电即可 | 无后台进程、无需卸载 |

> 唯一注意：断电前正在上传的片段会丢（最多 8 秒），重发依赖边缘的 outbox 机制（板子端暂未做本地缓存）。

## 23. 板子实测成功记录（2026-11-28）

```text
板子录音 → 边缘 KWS 命中「开饭」→ 中心线索 L1 → 推送值班民警 + 带班领导
转写：「…别迟到了，今晚上我们可要开饭。」
证据链：边缘关键词/黑话/时段异常（今晚）/累计升级
```

说明声学链路（PDM → 高通 → AGC → HTTP → 边缘 KWS → 中心 ASR/研判 → 分级推送）已全线打通。
## 24. 板子自己的 HTTP 接口（192.168.1.100，共 3 个）

> 板子是 ESP32-S3，**没有 FastAPI/Swagger**（堆只有约 260 KB，跑不动 Swagger UI）。
> 只有 3 个极简路由，够看运行状态：

| 接口 | 返回 | 用途 |
|---|---|---|
| `GET /` | HTML 状态页（5 秒自动刷新） | **浏览器直接打开就能看** |
| `GET /status` | JSON | 给脚本/监控用 |
| `GET /reboot?confirm=1` | JSON | 重启；**缺 confirm=1 返回 400**（防误触/浏览器预取） |

实测：

```bash
curl -s http://192.168.1.100/status
# {"node_id":"cell-07-bed-01","uptime_s":7,"wifi":true,"ip":"192.168.1.100",
#  "rssi_dbm":-41,"heap_free":262964,"psram_free":6374804,"temp_c":45.4,
#  "triggers":0,"uploads":0,"last_http_code":0}

curl -s -o /dev/null -w '%{http_code}\n' http://192.168.1.100/reboot    # 400（保护生效）
curl -s http://192.168.1.100/reboot?confirm=1                          # 真正重启
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.1.100/docs     # 404（无 Swagger）
```

浏览器直接打开：<http://192.168.1.100/>

> 教训记录：早期 `/reboot` 没有确认参数，用 `curl -X HEAD` 试探时会误触发重启；现已改为必须 `?confirm=1`。

## 25. 板子 vs 中心的接口分工

| | 板子（192.168.1.100） | 中心（192.168.1.142:8080） |
|---|---|---|
| 框架 | ESP32 WebServer | **FastAPI** |
| 接口数 | **3 个**（`/`、`/status`、`/reboot?confirm=1`） | **23 个操作**（22 HTTP + 1 WS） |
| 文档 | 无 Swagger | **`/docs` Swagger UI**、`/redoc`、`/openapi.json` |
| 用途 | 看节点自己（温度/信号/触发数） | 线索、推送、规则、作息、人员 |
## 26. 采集与上传的并发（2026-11-28 改双核异步）

### 26.1 之前为什么阻塞

原实现是**单线程同步**：`post_pcm()` 调 `HTTPClient::POST` 时，PDM 不读帧。

| 项 | 实测/估算 |
|---|---|
| 单次上传（4 秒片段，LAN） | 0.3–1.5 秒 |
| 失败重试（3 次 × 1 秒） | 最多再 +3 秒 |
| 阻塞期间丢的音频 | **上传时长内的所有声音**（含触发） |

### 26.2 为什么不用共享锁

锁的持有时长 = 上传耗时。加锁后采集要么**等锁**（等同阻塞），要么**丢帧**（只是把问题换个形式）。
正确做法是**所有权移交**：采集侧把音频复制到独立 buffer，把指针入队；上传侧用完释放。

### 26.3 现在的架构

```text
core1（Arduino loop）：PDM 读取 → 高通 → RMS → 环形缓冲/片段 → 状态机
core0（upload_task）：队列取任务 → HTTP 上传 → 释放 buffer → 标记完成

队列：深度 3，元素为 UploadJob*（含 PSRAM 音频副本 + request_id）
通信：volatile done/ok/need_ext 标志（单生产者/单消费者，无需锁）
```

| 特性 | 说明 |
|---|---|
| 录制不中断 | 上传在 core0，PDM 采集在 core1 持续进行 |
| 不丢帧 | 上传期间的声音正常进环形缓冲 |
| 队列满 | 丢弃本段并计数（`up_dropped`），不会越积越多 |
| 内存 | 每次上传多一份 PSRAM 副本（4 秒 ≈128 KB，续传最多 1.8 MB） |

### 26.4 状态页新增字段

```json
"up_dropped": 0, "up_queue_waiting": 0
```

| 字段 | 含义 |
|---|---|
| `up_dropped` | 队列满导致丢弃的次数（应为 0） |
| `up_queue_waiting` | 队列里排队等待上传的任务数（0–3） |

[stat] 行也增加了 `drop=` 字段。

### 26.5 实测（2026-11-28）

```text
[stat] up=60s ... heap=251500 ... trig=0 up_ok=0 code=0 drop=0
```

堆从约 264 KB 降到约 251 KB（多了一个上传任务栈 + 队列），仍充裕。
## 27. 一键体检（含节点）

仓库根目录：

```bash
bash scripts/health_check.sh            # 网络/中心/边缘/节点/链路全查
bash scripts/health_check.sh --no-ssh   # 只查 HTTP（不依赖 ssh）
bash scripts/health_check.sh --json     # 输出 JSON，便于接监控
```

它会自动检查节点 `/status`（Wi-Fi、温度、内存、PSRAM、触发数、队列丢弃）以及
「节点最近有没有上报到边缘」，详见 [../docs/health-check.md](../docs/health-check.md)。
