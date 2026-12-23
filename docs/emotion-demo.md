# 情绪基线 Demo（录音 → 建基线 → 看偏高偏低）

状态：可用（2026-12-04） | 适用：单机验证、现场校准、算法调参
相关：[emotion-baseline.md](emotion-baseline.md) · [emotion-baseline-integration.md](emotion-baseline-integration.md) · [Demo 代码](../scripts/emotion_demo.py)

## 1. 它做什么

一个人、一台设备、一个距离，先录 5 段「平常状态」的话当**个人基准线**；
之后再说话，程序把当前声音和基准线比，输出**四维偏离**和**情绪倾向**：

    音高 Pitch     182.0 Hz  (基准 155.0)  +17.4%  ↑ 升高        z=+2.10
    语速 Rate        4.8 音节/秒 (基准 3.9)  +23.1%  ↑ 升高        z=+1.40
    音量 Loudness  -21.3 dB   (基准 -27.9)  +6.6 dB ↑ 显著升高    z=+2.80
    语调 Intonation  34.0 Hz  (基准 22.0)  +54.5%  ↑ 升高        z=+2.30
    整体偏离分 2.46（正常范围内）

    【情绪倾向】焦虑 52% ＞ 愤怒 21% ＞ 平静 15%
      依据：音高升高、语速升高、停顿增多、音高波动增大

**这不是情绪分类器**，是「相对你自己平时」的偏离检测器；**愤怒 / 喜悦** 在声学上
几乎不可分（都表现为音高升、语速升、音量升），程序会明确标出「声学重叠，需结合内容」。

## 2. 每段录多久、录几段

| 项 | 建议 | 原因 |
|---|---|---|
| 每段时长 | **5~10 秒，推荐 6 秒** | 短于 0.8 秒会被质量门控直接丢弃；只有 1~2 秒时 F0/停顿统计不稳 |
| 段数 | **5 段起步，8~10 段更稳** | 少于 5 段基线 quality=insufficient，偏离分只能参考 |
| 总时长 | 5 段约 **30~50 秒语音** | 整套流程 2~3 分钟（含说话间隔） |
| 内容 | 正常说话，别刻意压低或提高 | 基线要代表「你平常的样子」 |
| 环境 | 同一房间、同一距离、同一台设备 | 换任意一项，旧基线作废 |

### 3.4 录完自动发布到生产基线（2026-12-06 起）

在 **wscf-node(.156)** 的仓库根目录运行，加 `--publish` 即可把基线直接写入生产基线库
`sy_data/emotion_baselines/<sha1(node_id)[:20]>.json`，边缘下一段音频自动生效（无需重启）：

    cd /home/wscf/wscf
    /home/wscf/miniconda3/envs/wscf/bin/python scripts/emotion_demo.py \
        --board http://192.168.1.100 --fetch 7 --publish

- `--node-id`：目标节点，默认读仓库根目录 `edge.yaml` 的 `node_id`（如 cell-07-bed-01），其次用档案名；
- 发布后打印 `✓ 已发布基线：node_id=... quality=... samples=...`；
- 基线写入即生效（边缘每段重新读文件）；portal 设备页也能看到该节点基线；
- 不在 .156 上运行时，发布只写本机 `sy_data/emotion_baselines`（无生产效果）。

## 3. 三种录音来源

### 3.1 本机麦克风

    bash scripts/run_emotion_demo.sh
    # 或
    .venv-portal/bin/python scripts/emotion_demo.py

交互（采集阶段和测试阶段命令一致）：

| 命令 | 作用 |
|---|---|
| 回车 | 从本机麦克风录一段，**再按回车停止**；录音中 **p=暂停、c=继续** |
| f | 从板子（WiFi）录一段（需要固件带 /record，见 §3.2） |
| l | **列出所有样本**：序号 / 时间 / 时长 / 音高 / 音量 / 音节率 / 是否可用 |
| d N | 删除第 N 段（文件一起删） |
| r N | 重录第 N 段（回车=本机麦，f=板子），替换后建议按 b 重建基线 |
| p | **暂停整个流程**（样本与基线已落盘，回车回来继续） |
| b | 用当前所有样本重建基线 |
| s | 看状态（样本数 / 基线 / 本机设备 / 板子在线情况） |
| c | 清空全部样本和基线 |
| a | 追加一段样本并重建基线（测试阶段；会先问：回车=本机麦，**f=板子**） |
| q | 退出（数据自动保存） |

> 本机实测提示：这台笔记本的内置模拟输入录出来全是 0（dummy 麦克风），
> Demo 会明确提示「这段是静音」。要真录请插 USB 麦克风，或走 §3.2 板子。

### 3.2 板子 WiFi 采集（不用插 USB）

板子（XIAO ESP32-S3 Sense，192.168.1.100）只要通电联网，就可以直接向它要音频：

    curl "http://192.168.1.100/record?seconds=6"           # 返回 JSON（audio_b64）
    .venv-portal/bin/python scripts/emotion_demo.py --fetch 6

Demo 里按 **f** 也是走这条路：拉一段 → 存 WAV → 加进样本或直接打分。

**前提**：板子固件要带 /record 接口（2026-12-04 版本起）。刷机流程：

    # ① 板子用 USB-C 插到有工具链的机器（只需这一次）
    bash scripts/build_node.sh
    arduino-cli upload -p /dev/ttyACM0 --fqbn esp32:esp32:XIAO_ESP32S3 firmware/xiao_esp32s3_sense
    # 或直接用编译产物
    PYTHONPATH=.tools/flash python3 -m esptool --chip esp32s3 -p /dev/ttyACM0 -b 921600 \
      write-flash 0x0 build/xiao_esp32s3_sense.ino.merged.bin

    # ② 之后永远不用 USB：板子通电联网，电脑这边直接
    .venv-portal/bin/python scripts/emotion_demo.py --board http://192.168.1.100 --fetch 6

注意：

- 板子每录一段会**暂停流式上传 N 秒**（/record 直接占用采集主循环），这段时间的音频不会进 KWS/事件链；
  采基线是人工动作，可接受；别在演示或值守时频繁触发。
- 一次最长 20 秒（PSRAM 限制：20s ≈ 640 KB）。
- 采基线必须用**这颗麦克风**（板载 PDM，CLK=42 / DATA=41，固定增益 4.0x），
  和在线监测同一路信号，基线才可比。

### 3.3 现成 WAV（离线导入）

    .venv-portal/bin/python scripts/emotion_demo.py --wav-dir ./my_baseline_wav
    .venv-portal/bin/python scripts/emotion_demo.py --test-wav ./test.wav

- 目录里所有 .wav 依次作为基线样本（建议 ≥5 段，同一环境录）。
- --test-wav 用已保存的基线给单个文件打分并退出，适合脚本化。
- 只支持 16bit PCM WAV；双声道取均值、任意采样率自动重采样到 16k。

### 3.4 自检（不需要麦克风/板子）

    .venv-portal/bin/python scripts/emotion_demo.py --selftest

合成「平静 / 高能 / 低能 / 焦虑」四组信号验证四维与情绪规则，输出 PASS/FAIL。
改阈值或规则后先跑这个。

## 4. 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| --device | 自动探测 | 本机 parecord 的 source 名/序号，或 arecord 的 -D |
| --board | http://192.168.1.100 | 板子地址 |
| --board-seconds | 6 | 板子每段录几秒（1~20） |
| --fetch N | 0 | 从板子连采 N 段：无基线时攒基线，有基线时逐段打分 |
| --profile 名字 | 上次用的 | 使用哪个档案（建档见 §4.1） |
| --list-profiles | — | 列出所有档案（样本数/可用数/基线质量/更新时间） |
| --export 文件 | — | 导出当前档案 JSON（加 --export-audio 连 WAV 一起打包） |
| --import 文件 | — | 导入档案 JSON（重名自动加后缀，不覆盖） |
| --delete-profile 名字 | — | 删除指定档案（不能删当前在用的） |
| --samples N | 5 | 建议基线段数 |
| --dir PATH | sy_data/emotion_demo | 数据目录（现场数据根，见 sy_data/README.md） |
| --wav-dir PATH | — | 批量导入 WAV 当基线样本 |
| --test-wav PATH | — | 给单个 WAV 打分 |
| --selftest | — | 合成音频自检 |
| --no-tail | 关 | 关闭尾音趋势估计 |

## 4.1 多档案：保留多个人的基线

一个人/一台设备一个**档案（profile）**，互不干扰。默认档案叫 default。

数据目录（每个人一套）：

    sy_data/emotion_demo/
    ├── active_profile.txt          上次用的档案名
    ├── exports/                    px 导出的 JSON
    └── profiles/
        ├── default/
        │   ├── profile.json        元信息：名字/备注/创建时间/更新时间
        │   ├── samples/            基线样本 WAV（列表编号 = 这里顺序）
        │   ├── tests/              测试录音（不混进样本）
        │   ├── samples.jsonl       每段特征（重建基线用这个，不重算音频）
        │   └── baseline.json       基线（每特征 median + 1.4826*MAD）
        └── 张三/ …                 另一个人的档案

命令（交互模式里输入）：

| 命令 | 作用 |
|---|---|
| pl | 列出所有档案（当前哪个、样本数、可用数、基线质量、更新时间） |
| pn 名字 | 新建并切换到空档案 |
| ps 名字 | 切换到已有档案（不存在会自动新建） |
| pr 新名字 | 给当前档案改名（目录一起改） |
| pd 名字 | 删除整个档案（含 WAV）；不能删当前在用的 |
| px [文件] | 导出当前档案；不加文件名就自动存到 exports/ |
| px 文件 --audio | 导出时把 WAV 一起打包进 JSON（base64） |
| pi 文件.json | 导入一个档案（重名自动变成 名字_2，绝不覆盖） |

**两种模式与自动切换**：程序分「采集」（攒样本）和「测试」（打分）两种模式，
提示符分别是 `(采集) >` 和 `(测试) >`。

- 采集模式：回车 / f 都是**把这段加进样本**；按 b 建基线后进入测试模式。
- 测试模式：回车 / f 是**打分**（存到 tests/，不进样本）；按 a 才追加样本。
- **切到没有基线的档案（pn / ps）会自动回到采集模式**，不会出现"录了但没入库"的情况；
  切到已有基线的档案则留在测试模式。

命令行等价写法：

    .venv-portal/bin/python scripts/emotion_demo.py --list-profiles
    .venv-portal/bin/python scripts/emotion_demo.py --profile 张三
    .venv-portal/bin/python scripts/emotion_demo.py --profile 张三 --export exports/zhangsan.json --export-audio
    .venv-portal/bin/python scripts/emotion_demo.py --import exports/zhangsan.json
    .venv-portal/bin/python scripts/emotion_demo.py --delete-profile 李四

导出文件格式（JSON，format = wscf-emotion-baseline）：

    {
      "format": "wscf-emotion-baseline",
      "version": 1,
      "exported_at": 1796359,
      "profile": {"name": "张三", "note": "", "created_at": 1796350},
      "baseline": {"version": 1, "sample_count": 7, "quality": "ok", "feature_stats": {...}},
      "samples": [
        {"ts": 1796351, "features": {...}, "wav_b64": "…", "wav_name": "board001_xxx.wav"}
      ]
    }

**不带 --audio 时只有特征和基线**：足够在别的机器上重建评分，文件很小（几十 KB）；
带 --audio 时样本 WAV 也打包进去（7 段约 1 MB），适合整份备份/交接。

兼容旧数据：老版本把 samples/ + baseline.json 直接放在 data/emotion_demo/ 根目录（2026-12-04 起统一迁到 sy_data/emotion_demo/），
新版本第一次运行会**自动迁移**成 profiles/default/，不用手动搬。

## 5. 怎么读结果

| 字段 | 含义 | 注意 |
|---|---|---|
| 四维 z | 相对个人基线的稳健标准分，(当前值 − 基线中位)/尺度，单维显示截到 ±4 | z>0 = 比平时高/快/响/起伏大 |
| 接近基准 | 绝对值 < 1.0 | 日常说话落在这里是正常的 |
| 升高/降低 | 1.0 ≤ 绝对值 < 2.5 | |
| 显著升高/显著降低 | 绝对值 ≥ 2.5 | |
| 整体偏离分 | 全部特征中绝对值最大的 3 项 z 的均值（与主链路同口径） | ≥5.0 明显偏离，≥7.0 显著偏离 |
| 情绪倾向百分比 | 规则匹配度经 softmax 锐化后的相对值 | **不是概率**，只用来排序 |

情绪规则与需求里的表一致：

| 状态 | 音高 | 语速 | 音量 | 语调 | 额外证据 |
|---|---|---|---|---|---|
| 愤怒 | 显著升高 | 加快 | 增大 | 起伏剧烈 | — |
| 喜悦 | 升高 | 加快 | 增大 | 起伏大、尾音上扬 | 尾音趋势 > +2Hz |
| 悲伤 | 降低 | 减慢 | 减弱 | 平缓、尾音下沉 | — |
| 焦虑 | 升高 | 显著加快 | 可能增/减 | 起伏不定 | 长停顿增多、f0 抖动增大 |
| 平静 | 接近基准 | 接近基准 | 接近基准 | 平稳 | — |

**尾音趋势**：最后 25% 有声帧的基频均值 − 前 40% 的均值。
愤怒/喜悦并列时，上扬偏喜悦、下沉偏愤怒、不明显就并列展示。

## 6. 边界（一定要知道）

能：相对本人的四维偏离、偏离方向、在已有基线时的情绪倾向排序。

不能：

- 不命名情绪（不会给出「就是愤怒」），只给倾向；
- 不分正负效价：愤怒和兴奋都可能是「偏高」；
- 识别不了**伪装平静**：刻意压低声音时偏离分很低，但「未偏离」不能排除风险；
- 多说话人、电视广播、强混响下 F0 不可靠；
- 换人 / 换设备 / 换房间 / 换距离 → 基线作废，必须重采；
- 环境噪声底变化会改变 VAD 与 SNR 门控，安静房间的基线拿到嘈杂环境会整体偏高。

## 7. 和主链路的关系

- Demo 用的是同一套 app/emotion_baseline.py（特征/基线/评分）与
  app/emotion_profile.py（四维/情绪），调好的阈值可以直接搬到中心机；
- 中心机基线在 sy_data/emotion_baselines/ 下按设备 key 存 JSON，由 8501 后台的 /live 页（admin 构建内，非独立 8503 服务）或设备管理页校准保存，
  流水线按 node_id 读取；
- Demo 基线在 sy_data/emotion_demo/profiles/<档案名>/baseline.json，两者不自动共享（设备页「从档案导入」可一键搬过去）；
  要搬进主链路，用 emotion_store.save_baseline() 或走 /live 重新校准。

## 8. 换设备要重采吗

要。基线定义里包含「同一颗麦克风的频响、同一增益、同一距离」，换设备等于换尺子。
所以：本机麦克风采的基线不能给板子用；换板子要重新录 5 段以上。
这也是流水线按 node_id 存基线的原因：一台设备一份基线。
