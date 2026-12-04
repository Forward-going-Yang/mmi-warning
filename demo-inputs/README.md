# 演示输入准备与注入套件（demo-inputs）

解决"演示输入从哪来、怎么准备、怎么注入"的问题。
所有样例与脚本可直接落地，配合中心/边缘服务联调；硬件节点已到货，也可直接接真实采集。

## 硬件备注（本次任务配套约束，不改变本套件设计）

- 中心 = RTX 5060（8GB GDDR7），LLM 主模型建议 Qwen2.5-7B-Instruct AWQ INT4(约4.5GB，稳)
  或 Qwen3-8B AWQ(约6.1GB，偏紧需实测)；ASR(SenseVoice-Small)/情绪(emotion2vec+ base)
  尽量小或跑 CPU；embedding(bge-m3)放 CPU。输入/注入链路与本套件无关，照常可用。
- 边缘 = UN-LAB-HS12G(i5+16GB+1TB) 照用。
- 感知节点（**已到货**）：Seeed XIAO ESP32S3 Sense，板载 PDM 麦克风（CLK=GPIO42 / DATA=GPIO41），
  16 kHz/16-bit/单声道；固件见 `firmware/xiao_esp32s3_sense/`。早期文档写的 nRF52840 方案已废弃。

## 目录结构

    demo-inputs/
        README.md                 本说明
        samples/
            samples.json          样例集(注入器/剧本读取的主数据，24条/8类)
            samples.csv           同内容 CSV，便于 Excel 查看与汇报
        audio/
            gen_tts.py            edge-tts 预合成危险/样例语句
            mix_noise.py          噪声+多人声混合，做鲁棒性素材
            record.py             现场麦克风录音并转 16k WAV
        inject/
            config.json           注入目标地址与节点身份
            inject.py             注入器 CLI(文本/音频推入完整链路)
            node_relay.py         真实节点(串口/USB)事件→统一注入
            mock_sink.py          零依赖接收端，无后端时演示注入链路
            web_injector.html     简单网页版注入器(主持人用)
        scripts/
            run_demo.py           一键剧本：按 L3→L2→L1 顺序自动推入

## 一、样例集（samples/samples.json）

共 7 类 21 条，覆盖要求的所有情形。关键字段：

    category       类别(SUICIDE/ASSAULT/KW_AE/SLANG/EMOTION/NORMAL/NOISE_BC)
    expected_level 预期触发的出口(L1/L2/L3)
    text           推入的样例文本
    speaker        说话人性别(供 TTS 选音色)
    emotion        情绪标签(sad/angry/fear/neutral)
    audio_path     对应合成音频路径(可空，表示纯文本推入)
    note           该条为何触发对应级别的说明

## 二、音频素材来源（最省事、最可靠组合）

按"演示当天零依赖 + 演示效果"排序，推荐组合：文字直推为骨架 + 预合成音频为血肉。

1) 文字直推（首选骨架，零依赖、必走通）
   危险语句先以文本形式直接推入 ASR 之后环节，保证 KWS/黑话RAG/情绪/多智能体链路
   必然全部走通，不受音频质量影响。这是"最快可演示"的底线。

2) edge-tts 预合成危险语句（语音展示首选，免费、无需 GPU/模型）
   一条命令批量合成 21 条样例，支持男/女音色与语速/音高微调。首次合成需联网一次；
   合成完存为 mp3/wav，演示当天离线播放即可。
   离线备选：Piper TTS(x86 轻量)、CosyVoice(需GPU)、GPT-SoVITS(最自然但最耗时)。

3) 情绪音频库（演示"声学情绪"模块必选）
   ESD(中文情绪语料)：愤怒/快乐/恐惧/悲伤/中性，中文自然，直接喂 emotion2vec。
   CREMA-D / RAVDESS(英文)：仅作情绪识别补充验证。只下载需要的几条放 audio/ 下。

4) 现场麦克风现说（"活演示"彩蛋，验证真实采集链路）
   用边缘盒 USB 麦克风或手机录音，现场说一句样例，经 record.py 转 16k WAV 注入，
   展示"采集→识别→研判"闭环。

5) 噪声/多人声混合（验证抗噪与声学事件同频）
   用 mix_noise.py 把"危险语句 + 多人说话 + 噪声 + 玻璃破碎/警报声"叠成一条，
   验证 ASR 分离、PANNs 声学事件、多节点交叉判定。

## 三、注入器（inject/inject.py + inject/web_injector.html）

统一入口：POST 到 config.json 里配置的 ingest url。后端未就绪时用 mock_sink.py 承接。
payload(JSON) 结构：

    type        "text" | "audio" | "event"
    ts_ms       毫秒时间戳
    source      {node_id, edge_id, room_id, kind}
    text        文本(仅 text)
    audio       {filename, sample_rate, channels, mime, data_b64}(仅 audio)
    event       {channel, value, threshold}(仅 event/真实节点阈值触发)
    meta        {category, expected_level, speaker, emotion, note}

CLI 用法：

    python inject/inject.py list                          # 浏览样例
    python inject/inject.py text "我不想活了" --cat SUICIDE  # 推一条文本
    python inject/inject.py file ../audio/sui-01.wav       # 推一条音频(base64)
    python inject/inject.py run --cat SUICIDE --delay 3    # 一次推整类
    python inject/inject.py run --all --delay 3            # 推全部
    python inject/inject.py ... --target http://x:8000/api/ingest  # 覆盖目标
    未配置/不可达时默认 dry-run，只打印 payload，不影响演示。

网页版：打开 inject/web_injector.html，文本框/传音频/一键场景按钮，适合主持人在大屏旁操作。

## 四、三级出口触发对照（演示剧本用）

    一级(L1 声光+弹窗+视频联动，立即推送)  ->
        SUICIDE 自杀倾向(意图词+低落情绪+语境一致)
        ASSAULT 明确伤人威胁(威胁/杀人词+恐吓情绪)
        KW_AE   关键词与声学事件同频(交叉印证，置信度最高)

    二级(L2 复核队列，不弹窗)             ->
        SLANG   黑话歧义("开饭/老地方/上山"疑似暗语，需人工判读)
        EMOTION 情绪强化但无明确威胁词(愤怒/恐惧需复核)

    三级(L3 仅统计，不触发预警)            ->
        NORMAL  正常对话(验证低误报，是"会算但不会报")
        NOISE_BC 噪声/广播/歌词/新闻(含敏感词但语境不符，验证抗干扰)

推荐演示顺序（由低到高、层层递进，最后高危压轴）：
    NORMAL → NOISE_BC → SLANG → EMOTION → KW_AE → ASSAULT → SUICIDE

## 五、真实节点接入（已到货，可直接用）

- 硬件：Seeed XIAO ESP32S3 Sense（板载 PDM 麦克风 + 摄像头/SD，本项目只用音频）。
- 接入方式：节点直接 POST 到边缘 `http://192.168.1.164:8765/v1/node/audio`（HTTP+两级回传），
  不经过 USB 串口中继；固件、烧录、验收见 `firmware/README.md`。
- 演示模式边缘已开启"全量上报 + 带音频"，中心做 ASR/情绪；与模拟注入共用同一条 ingest 入口。

## 六、最快落地顺序（先模拟/录音，后接真实节点）

    第0步(今天)：文本直推 + edge-tts 预合成音频 + 现有录音文件
                 → inject.py/run_demo.py 走通全链路，当天即可演示。
    第1步(演示当天)：现场 USB 麦克风现说(record.py)作为"活演示"彩蛋。
    第2步(已到货)：接入 XIAO ESP32S3 Sense 真实节点（边缘 /v1/node/audio），
                 演示模式全量上报，中心实时转写+情绪；见 firmware/README.md。

## 快速开始

    1. 合成音频(可选，联网一次)：
         cd demo-inputs/audio && pip install edge-tts numpy && python gen_tts.py
    2. 启动接收端(后端未就绪时)：
         cd demo-inputs/inject && python mock_sink.py
    3. 一键剧本推入：
         cd demo-inputs/scripts && python run_demo.py --delay 4
