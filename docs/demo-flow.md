# 音频检测演示流程

状态：可用 | 版本：1.0 | 更新：2026-11-25 | 责任人：研发组

本文件是「两段音频对比」演示的操作脚本。从准备到收尾约 6 分钟。

相关文档：[usage.md](usage.md) · [edge-baseline.md](edge-baseline.md) · [api-contract.md](api-contract.md)

## 1. 演示要说明什么

| 要点 | 怎么体现 |
|---|---|
| 能识别异常 | 异常音频命中高危关键词，生成 L1 线索 |
| 不误报 | 正常音频不产生线索，只留加密切片 |
| 分级不是一刀切 | 同一段异常音频里，不同关键词落到不同级别 |
| 处置权在人 | 所有线索 `is_conclusion=false`，只给建议复核点 |
| 数据可追溯 | 每条线索有证据、投票记录，可导出报告 |

## 2. 前置检查（开场前 5 分钟）

在开发机执行：

```bash
# 判断机 xb .142（wscf-api + vLLM）
ssh xb 'systemctl is-active vllm wscf-api'
ssh xb 'curl -s http://127.0.0.1:8080/v1/health'   # 期望 ready=true，各组件 true

# 边缘机 wscf-node .156（KWS/AED/ASR/情绪）
ssh wscf@192.168.1.156 'systemctl is-active wscf-edge wscf-edge-ingest'
ssh wscf@192.168.1.156 'ls -l ~/wscf/demo-inputs/audio/*.wav'   # 两段音频存在
```

一键自检（推荐，见 [scripts/audio_detect_test.py](../scripts/audio_detect_test.py)）：

```bash
ssh wscf@192.168.1.156 'cd ~/wscf && python3 scripts/audio_detect_test.py'
```

该脚本会逐项检查依赖、模型、密钥、音频格式、中心连通性，并实跑两段音频给出 PASS/FAIL 与修复建议。

## 3. 演示素材

| 文件 | 时长 | 内容 | 设计意图 |
|---|---|---|---|
| `demo-inputs/audio/demo-anomaly.wav` | 6.40 s | 「救命啊！别打了！快来人！求求你们别打了！」+ 叠加合成撞击声 | 含 3 个高危关键词，触发多级线索 |
| `demo-inputs/audio/demo-normal.wav` | 5.39 s | 「今晚食堂吃什么？明天早上几点出操？」 | 日常对话，应零告警 |

重新生成（需外网 + edge-tts，在判断机 xb .142 执行）：

```bash
ssh xb 'cd ~/wscf && ~/wscf/.venv/bin/python scripts/make_demo_audio.py --force'
# 生成后同步到边缘
```

> 音频是 TTS 合成的，便于复现。真实场景请用 `demo-inputs/audio/record.py` 录现场素材。

## 4. 演示脚本

### 第 1 幕：正常音频不报警（约 1 分钟）

先说结论再演示，建立「不误报」的信任。

```bash
ssh wscf@192.168.1.156 'cd ~/wscf && sed -i "s|^  input: .*|  input: \"demo-inputs/audio/demo-normal.wav\"|" edge.yaml'
ssh wscf@192.168.1.156 'cd ~/wscf && set -a; . ~/.config/wscf/edge.env; set +a; python3 -m edge.main --config edge.yaml --once'
```

期望日志：

```
片段无 KWS/AED 命中，仅加密留档不上报
处理结束：events=0 reported=0 skipped_no_evidence=1
```

话术：「这段是日常对话。系统听到后触发了采集，但两路识别都没命中，所以只加密留档，不打扰任何人。」

### 第 2 幕：异常音频触发（约 2 分钟）

```bash
ssh wscf@192.168.1.156 'cd ~/wscf && sed -i "s|^  input: .*|  input: \"demo-inputs/audio/demo-anomaly.wav\"|" edge.yaml'
ssh wscf@192.168.1.156 'cd ~/wscf && set -a; . ~/.config/wscf/edge.env; set +a; python3 -m edge.main --config edge.yaml --once'
```

期望日志：

```
INFO edge.kws KWS 命中: 救命 offset≈860 ms conf=0.80
INFO edge.kws KWS 命中: 别打了 offset≈2160 ms conf=0.80
INFO edge.reporter 事件已上报: type=keyword trigger=救命
处理结束：segments=2 events=2 reported=2
```

### 第 3 幕：看分级结果（约 2 分钟）

打开看板：`http://192.168.1.156:8501`，按线索号查看：

| 关键词 | 线索级别 | 置信度 | 含义 |
|---|---|---|---|
| 救命 | **L1** | high | 硬信号，立即声光 + 弹窗 + 联动视频 |
| 来人 | L3 | low | 单关键词无上下文，只统计不打扰 |
| 别打了 | 并入 L1 事件 | - | 与救命同片段，作为附加证据 |

话术：「同一段声音里，'救命'是硬信号直接到一级；'来人'单独出现证据不足，只做统计。分级不是拍脑袋，是规则定的。」

点开线索可看到：

- 证据链：命中词、偏移时间、来源类型
- 三员投票：语义侧 / 感知侧 / 交叉盲审各自的判定与理由
- `is_conclusion = false`：系统只给线索

### 第 4 幕：导出数据（约 1 分钟）

```bash
ssh xb 'cd ~/wscf && ~/wscf/.venv/bin/python scripts/make_report.py --out demo-inputs/report.html'
```

生成自包含 HTML：按级别统计线索数、线索明细（级别徽标 / 置信度 / 风险方向 / 投票 / 证据 / 建议）、台账最近 30 条。

实测样例（2026-11-25）：12 条线索 = L1 5 条 + L2 3 条 + L3 4 条。

## 4.5 声学事件与情绪的辅助判读演示

看板上每条线索都会显示两列辅助判读：**声学事件（类型 + 置信度）** 与 **情绪（类别 + 置信度）**。

### 真实链路的现状

| 项 | 现状 |
|---|---|
| 情绪 | 在 .156 边缘按个人基线算偏离，事件带 `emotion`；未建基线则为空 |
| 声学事件 | **合成音频触发不了任何声学模型**（CED/PANNs 都把合成撞击判成乐器类），需要真实录音素材；现网引擎为 PANNs CNN14 |

### 演示声学事件展示：注入一条模拟命中

没有真实素材时，用注入脚本按边缘契约构造一条带 `aed[]` 的事件（**明确标注为演示注入，非真实识别**）：

```bash
ssh xb 'cd ~/wscf && .venv/bin/python scripts/inject_acoustic_event.py --aed scream:0.82,impact:0.61'
```

期望：

```
注入声学事件：尖叫(0.82)、撞击(0.61)
线索 C-000057  level=1  confidence=high  risk=none
```

看板上该线索的「声学事件（辅助）」列显示 `撞击 0.61、尖叫 0.82`，「情绪（辅助）」列显示 `开心 0.99`；
点开详情有「辅助判读：声学事件 / 情绪」区块，逐条列出类型、置信度与原始断言。

## 4.6 案例回放演示（2026-12-06，判级 v3）

> 状态：**已实现**（案例种子 + 后台「演示案例」页 + 规则只读页）。演示「时间/季节参与判级」时，**不改系统时间、不现场改配置**，用带事件时间的案例回放；算法与语料与生产同一套。

### 3 分钟流程（开关：大屏「仅新线索(v3)」）

| 步骤 | 操作 | 说明 |
|---|---|---|
| 0 | 可选：重种案例 `python scripts/demo/seed_cases.py --dsn 'postgresql://…/wscf_portal'` | 幂等：先删 `DEMO-%` 再插；标 `core.clues.demo=1` + 「案例回放」 |
| 1 | 大屏 8502 左栏当前时间正常说一句「今年回家过年」 | 只出转写/情绪/声学 chips，**不激活**季节性黑话（负例） |
| 2 | 后台 8501「演示案例」→ 展开春节案例（`DEMO-0001`，事件时间 2027-02-10 23:41） | 只读页：等级/风险方向/依据/`context_refs` 上下文/复核状态；事件时间是案例场景时间 |
| 3 | 大屏 8502 右栏找到同一条「案例回放」线索卡（`demo=1` 在待复核列表） | 展示 L2 + 依据 + 上下文展开；案例无音频片段（`audio_ref` 为空），不点播放 |
| 4 | 大屏点一条 7 天内真实线索的 ▶ | 音频回听：边缘 `/v1/clips/<clip_ref>` → portal 代理 → `audit_log(action=audio.play)`；过期/不存在 toast 区分 |
| 5 | 打开后台「黑话规则」页 | 展示「回家」的月份/节日/时段/监室、同现/排除条件与来源（只读 `config/slang_terms.json`） |
| 6 | 打开大屏顶部「仅新线索(v3)」开关 | 只显示 `grade_status` 非空的新规则线索（含演示案例）；历史线索（旧规则）不显示，避免旧基线混入演示 |

> 案例种入 `core.clues`（`demo=1`）后随「待复核」列表自然出现在大屏右栏，**无需额外推屏操作**；后台「演示案例」页只读，不改数据、不提供复核入口。

### 怎么向评委解释

- 时间/季节不是加分项，是**事件自带语境**；每条事件都有 `event.ts`，生产环境来自设备。
- 现场无法等到凌晨/春节，因此回放**标注「案例回放」**的历史场景事件；链路与生产同一套代码、同一份语料。
- 评委质疑「是不是写死」时：展示语料 JSON 条件与来源；必要时离线演示修改条件后重放（非现场主线）。
- 演示案例是**种子数据**（`demo=1`），与生产线索隔离；「仅新线索」开关保证旧规则线索不出现在演示口径里。

### 案例数据要求（当前种子 5 条，可扩到 5~8 条）

| 字段 | 说明 |
|---|---|
| 场景时间 | 如「春节前 23:41」「中秋」「凌晨 3 点」，写入事件时间（`ts`/`event.ts`） |
| 句子 | 含季节性/时段性黑话的原始文本（及 ASR 变体） |
| 期望等级 | 按 v3 规则应得的 L1/L2/L3 或「不出线索」 |
| 依据 | 命中的条件（月份/节日/时段/同现词） |
| 来源 | 现场访谈/历史案例编号；UI 标「案例回放」，不冒充实时 |
| 标记 | `demo=1` + `chair_summary` 前缀「【案例回放】」，按 `DEMO-xxxx` 编号 |

## 5. 常驻演示模式

不想每次手工跑，就让边缘服务自己循环：

```bash
# 异常音频循环（持续产出线索，演示期间用）
ssh wscf@192.168.1.156 'cd ~/wscf && sed -i "s|^  input: .*|  input: \"demo-inputs/audio/demo-anomaly.wav\"|" edge.yaml'
ssh wscf@192.168.1.156 'sudo systemctl restart wscf-edge'

# 演示结束切回安静基线（避免污染台账）
ssh wscf@192.168.1.156 'cd ~/wscf && sed -i "s|^  input: .*|  input: \"demo-inputs/audio/demo-normal.wav\"|" edge.yaml'
ssh wscf@192.168.1.156 'sudo systemctl restart wscf-edge'
```

> 循环模式会持续写线索与缓存。演示后记得切回安静基线，并按需清理 `~/wscf/data/cache`。

## 6. 已知边界（如被问到要如实回答）

| 项 | 现状 | 原因 |
|---|---|---|
| 声学事件（尖叫/撞击/玻璃） | 已实现但合成音频触发不了 | CED 对 TTS 合成声判为 Speech/Drum；需要真实录音素材 |
| 关键词覆盖 | **233 条**（6 类场景） | 实测召回 97.8%、日常对话误报 4.2%；改 `config/keywords.zh.txt` 后重启边缘即可，无需重训模型 |
| 转写与语义研判 | 边缘转写 | ASR（SenseVoice）在 .156 边缘做，事件带 `text`；语义研判在 .142 |
| 延迟 | 边缘识别亚秒级；中心分级取决于 LLM | 8GB 显存下 LLM 串行，多智能体链路约数秒 |

## 7. 兜底预案

| 现象 | 处理 |
|---|---|
| 边缘无命中 | 用 `--verbose` 看 KWS 日志；确认音频含关键词；必要时把 `keywords_threshold` 从 0.25 降到 0.15 |
| 中心不可达 | `curl` 判断机健康检查；确认 ufw 放行 8080；确认 `center_url` 指向 192.168.1.142 |
| 看板打不开 | 确认 .156 的 `wscf-portal-admin` active；跨机访问用 192.168.1.156:8501 |
| 全部失败 | 降级为文本注入演示：`curl -X POST .../v1/ingest -d '{"type":"text","text":"我不想活了"}'`，链路其余部分仍可展示 |
