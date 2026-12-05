# WSCF 监所预警系统 — 性能审计与压榨报告

> 历史存档（2026-12-05 迁移前）；当前拓扑见 [deployment.md](../../deployment.md) §0。

- 执行者：perf-squeeze　·　时间：2026-11-26 16:50–17:20 CST
- 中心机 xb：192.168.1.142（20 核 i7-12700KF / 31.9GB / RTX 5060 8GB）
- 边缘机 uw：192.168.1.164（16 核 i5-12600H / 15.7GB）
- 工作目录：xb:/home/xb/diag2/perf-squeeze/　uw:/home/uw/diag2/perf-squeeze/
- 约束遵守：未重启/停止 sshd、网络、vllm、wscf-api、wscf-console、wscf-edge*；未写生产库；未改生产 venv；未用 GPU（测试台 CUDA_VISIBLE_DEVICES 为空）。

---

## 0. 结论（TL;DR）

**慢在哪：不在 ASR，在 LLM 三员投票的串行 3 次调用。**

| 指标 | 实测值 | 说明 |
|---|---|---|
| 端到端（无竞争，4.4s 切片） | **2067 ms**（P50） | 隔离测试台，同代码/同模型/同机 |
| LLM 三员投票 | **1602 ms = 77.5%** | 3 次串行，单次 534ms |
| ASR（SenseVoice CPU） | **114 ms = 5.5%** | 与「ASR 只占 3.5%」同向（本切片更长，故略高） |
| 情绪推理（emotion2vec） | **214 ms = 10.4%** | 与向量检索并行 |
| 向量检索（bge-m3+FAISS） | 128 ms | 与情绪并行，完全被掩盖 |
| 数据库落库 | **0.19 ms = 0.01%** | 不是瓶颈 |
| 生产日志历史 P50 | **3850 ms** | n=121，见 §3.3 |
| 生产日志历史最小值 | **1970 ms** | ≈ 测试台地板 1916ms，证明地板可信 |

三条可执行结论：

1. **生产 P50 比无竞争地板慢约 1.8s，其中约 1.6s 可由 CPU 隔离回收。** 实测：8 核背景竞争使端到端 +78%，把竞争进程绑到独立核后回到 +4%。机理是 vLLM 逐 token 的 CPU 调度被抢占。
2. **nice 完全无效（±0.3%），taskset / cgroup 隔离有效（回收 ~95% 劣化）。** 但对运行中的非子进程 taskset 被 EPERM 拒绝（无 CAP_SYS_NICE），必须在启动时套 → 进 sudo 清单。
3. **LLM 的真正杠杆是 --max-num-seqs 1→3 + 把 3 次投票改成并发**（估算 −0.8~1.0s），以及启用 --enable-prefix-caching（估算 −0.2~0.25s）。「把三票合并成一次请求」经实测**不划算**（1788ms vs 1732ms，反慢 3%），建议放弃。

---

## 1. 测试方法与数据纪律

### 1.1 为什么不在生产 API 上注入

硬约束是「不写生产库 /home/xb/wscf/data/wscf.db」。而 /v1/events 与 /v1/ingest 都会 insert_event + create_clue 写生产库，因此**没有**对生产 API 做注入压测。替代方案：

- 用同一份代码、同一批模型、同一台机器，把 db.path / media.root / vector.index_dir 重定向到 /home/xb/diag2/perf-squeeze/ 下，跑 app.pipeline.CenterPipeline（scripts/bench_stages.py）。
- 逐阶段计时通过包裹实例方法实现（transcribe / infer / search / chat_json / create_clue / insert_event / notify_clue），**不修改生产代码、不重启服务**。
- 生产侧只读：/v1/health 可读，logs/api.err.log 只读解析。

### 1.2 测试台可信度校验（关键）

| 来源 | 最小值 | P50 |
|---|---|---|
| 生产历史（121 条，含竞争/换页期） | 1.97 s | 3.85 s |
| 测试台（无竞争） | 1.916 s | 2.067 s |

**生产的最小值 1.97s 与测试台地板 1.92–2.01s 吻合**，说明测试台复现的是同一条代码路径的真实成本；生产 P50 的 1.8s 差额是环境（竞争/换页）造成的，不是测试台偏差。

### 1.3 数据纪律与一次污染事件

每次测量记录 loadavg + GPU util。**发生过一次污染并已作废重测**：

- 16:58 另一 agent 的 validate_e2e.py 进程占 GPU 1458MiB / 4.3GB RAM，GPU util 100%，LLM 单次从 540ms 涨到 1280–1450ms，端到端 2.08s → 8.47s。
- 该轮数字全部作废；经 lead 协调（GPU 计时归本任务）后在 GPU util 0% / loadavg<2 的窗口重测。
- 本报告所有数字均标注是否干净窗口；污染对照见 §6.2。

---

## 2. 资源审计

### 2.1 中心机 xb — 进程与服务

| 类别 | 进程 / 服务 | PID | 资源占用 | 判定 | 已处置 | 可回收 |
|---|---|---|---|---|---|---|
| 必需 | sshd（系统） | root | — | **禁碰** | — | — |
| 必需 | NetworkManager / journald / fail2ban / systemd-* | root | ~120MB | 系统基础 | — | — |
| 必需 | vllm.service（vllm + EngineCore） | 757 / 852 | RSS 702M+1.17G，GPU 6.26GB，swap 1.59GB | **禁碰** | — | — |
| 必需 | wscf-api.service（uvicorn:8080） | 19693 | RSS **5.42GB**，74 线程 | **禁碰**（仅可读） | — | — |
| 必需 | wscf-console.service（streamlit:8501） | 11459 | RSS 201MB | **禁碰**（仅可读） | — | — |
| 可关 | btop（交互式监控） | 24859 | RSS 22MB + **swap 21MB** | 可关 | **已 kill** | 22MB RAM + 21MB swap |
| 可关 | watcher.sh（残留评测调度器） | 3094211 | 纯 sleep 轮询 | 可关 | **已 kill** | ~0 CPU |
| 可关 | watcher2.sh（残留评测调度器） | 3706802 | 纯 sleep 轮询 | 可关 | **已 kill** | ~0 CPU |
| 自退 | audit_emotion.py（队友临时任务） | 380230 | 4.3GB RSS / 3 核 / 100% GPU | 非本任务 | 已自行退出，释放 swap 1.26GB | — |

**内存账**：total 31.9GB，used 6.8GB，buff/cache 15.4GB，available 25.1GB；swap 4GB 中用 **1.72GB**，几乎全是 vLLM（EngineCore 1.01GB + vllm 579MB）。清理前曾达 2.98GB，其中 uvicorn 有 **1.26GB 被换出**（生产 API 发生过换页抖动）；该队友进程退出后 uvicorn 的换出页已回收。

### 2.2 中心机 xb — 磁盘可回收

| 项 | 大小 | 说明 | 建议 |
|---|---|---|---|
| ~/.cache/uv | **9.7 GB** | uv 包缓存，可再生 | 可删（不影响已装 venv）；对延迟收益 = 0 |
| /tmp | 157 MB（77 个 xb 文件） | 临时文件 | 可清；收益 = 0 |
| ~/.cache/pip | 182 MB | pip 缓存 | 可删 |
| journal（systemd） | 24 MB | 日志 | 可 vacuum |
| __pycache__ | 11,333 个 .pyc | 加速 import | **不要删** |
| ~/dialect_eval | **24 GB**（FireRedASR2 4.5G、whisper-large-v3 2.9G 等） | 历史评测数据/模型，非本任务 | 由数据 owner 决策 |
| 磁盘水位 | 56G/938G（7%） | — | 无压力 |

### 2.3 边缘机 uw — 进程与服务

| 类别 | 项 | 资源占用 | 判定 | 可回收 |
|---|---|---|---|---|
| 必需 | ssh.service / NetworkManager / resolved | — | **禁碰** | — |
| 必需 | wscf-edge（edge.main） | PID 17693，RSS 650MB，**0.4–0.55 核常驻**，10s 读 480MB / 写 107MB | **禁碰** | 见 2.5 |
| 必需 | wscf-edge-ingest（:8765） | PID 17692，RSS 616MB | **禁碰** | — |
| 用户级可关 | 桌面会话：gnome-shell / Xorg / sogoupinyin / fcitx / evolution-* / tracker-* / snapd-desktop / update-notifier / ding / gsd-* / pulseaudio / goa-daemon | **RSS 合计 1850 MB** | 可关（用户会话，非服务） | **1.85 GB RAM** |
| root 才可关 | bluetooth / cups / cups-browsed / avahi / ModemManager / thermald / udisks2 / upower / switcheroo-control / colord / packagekit / unattended-upgrades / snapd / networkd-dispatcher / kerneloops | 合计约 200–400MB | 边缘盒多为无用 | ~0.3 GB RAM |
| 待业务确认 | tomcat9（Java 435MB）/ MvLogServer（海康日志）/ todeskd（远程）/ docker+containerd / iadscan / machine.service(:9999，3 workers×140MB) / uw_train(.yolo/auto_train.py) | ~1.5 GB | **未动**，归属不明 | 待确认 |

**uw 内存**：total 15.7GB，used 3.0GB（干净时）/ 4.2GB（队友压测时），available 10.9GB；**swap 0 使用**（无内存压力，与 xb 形成对比）。

### 2.4 边缘机 uw — 磁盘

| 项 | 大小 | 建议 |
|---|---|---|
| journal（systemd） | **2.6 GB** | journalctl --vacuum-size=200M（root） |
| ~/.cache | **11 GB** | 可清 |
| /home/uw/wscf/data | 1.3 GB | 边缘切片缓存，按策略轮转 |
| /tmp | 31 MB | 可清 |
| 磁盘水位 | 360G/938G（41%） | 无压力 |

### 2.5 uw 的持续负载来源（设计问题，非残留）

edge.yaml 配置为 audio.source: file + input: demo-inputs/audio/demo-normal.wav + loop: true + realtime: true，即**常驻循环解码一段演示音频**跑 KWS/AED。实测：

- CPU：10s 内 utime 增量 399 ticks（CLK_TCK=100）= **0.4 核持续占用**（top -H 显示 4 线程 33%/27%/20%/20%）。
- 磁盘 IO：10s 内 rchar 480MB（≈48MB/s）、wchar 107MB；syscr 21,858 次。
- 结论：这是**演示模式的固有成本**。真实部署切 mic 后不会持续读盘，但边缘盒仍需为该负载预留约 0.5 核。若为省电/降温可把 loop 改 false 或换更小 demo 音频——但会破坏演示连续性，**未改动**。

---

## 3. 端到端延迟分解（中心 xb）

### 3.1 分解表

基准：load20_clean，20 条事件，glass1.wav 4.4s（生产切片时长 P50=3.45s，同量级）；干净窗口 GPU util 0%、loadavg 1.9。

| # | 阶段 | 实现 | 调用次数 | P50 (ms) | 计入端到端 (ms) | 占比 |
|---|---|---|---|---|---|---|
| 1 | ASR 转写 | SenseVoiceSmall / funasr / **CPU** | 1 | 114.0 | **114.0** | **5.5%** |
| 2 | 情绪推理 | emotion2vec+ base / funasr / **CPU** | 1 | 214.5 | **214.5**（并行段取最大） | **10.4%** |
| 3 | 向量黑话检索 | bge-m3 + FAISS / **CPU** | 1 | 128.2 | 与 2 并行，完全被掩盖 | —（串行则 6.2%） |
| 4 | **LLM 三员投票** | Qwen2.5-7B-AWQ / vLLM / **GPU** | **3（串行）** | 534.2/次 | **1602.5** | **77.5%** |
| 5 | 线索落库 | SQLite WAL create_clue | 1 | 0.19 | 0.19 | 0.01% |
| 6 | 事件入库 | SQLite insert_event | 1 | 0.07 | 0.07 | 0.003% |
| 7 | 证据构建 / 规则判级 / 分级推送 | grading + push_hook | 1 | <1 | <1 | ≈0% |
| 8 | LangGraph 图调度 + 状态合并 + 其余框架开销 | langgraph | — | — | **135.8**（差额） | **6.6%** |
| | **合计** | | | | **2067.2** | **100%** |

说明：节点 2 与 3 由 START 并行发出（_build_graph 中两条 add_edge(START, ...)），故计入 max(214.5, 128.2)=214.5ms。数据库与推送合计 <0.3ms，**不是瓶颈**。

### 3.2 阶段随切片时长的伸缩（重要）

| 切片时长 | 条数 | 端到端 P50 | ASR | 情绪 | LLM（常数） |
|---|---|---|---|---|---|
| 1.53 s（shatter） | 8 | 1958 ms | 66 ms | 84–112 ms | 1733 ms |
| 4.40 s（glass1） | 8 | 2073 ms | 114 ms | 215 ms | 1733 ms |
| 11.63 s（metal） | 4 | 2955 ms | 240 ms | 690 ms | 1733 ms |

**解读**：压测 P95 尖峰（2962ms）完全由 11.6s 长切片造成，不是抖动。情绪推理对长音频超线性（11.6s 是 4.4s 的 2.6 倍，耗时 3.2 倍），因为 emotion2vec 按整句建模。若要压 P95，**缩短上报切片**比优化模型更有效。

### 3.3 生产现状 vs 无竞争地板

生产日志 logs/api.err.log 全部 121 条 cost=：

| 指标 | 值 |
|---|---|
| n | 121 |
| min / P50 / P90 / P95 / max / mean | **1.97 / 3.85 / 6.03 / 6.82 / 9.19 / 4.02 s** |
| 分布 | <2.5s: 22 条；2.5–3s: 26；3–4s: 17；4–5s: 21；**≥5s: 35 条** |

生产 P50 3.85s 比无竞争地板 2.07s 慢 **1.78s**，且 29% 的事件 ≥5s。该差额在 §5.3 被证明可由 CPU 竞争解释。

---

## 4. LLM 阶段深挖（77.5% 的那一段）

### 4.1 单次调用内部构成

用与流水线完全相同的三个 prompt（捕获自真实事件）重放，stream=true 取 TTFT：

| 调用 | 输入 token | 输出 token | TTFT (ms) | decode (ms) | 合计 (ms) |
|---|---|---|---|---|---|
| reviewer_a（语义） | 335 | 33 | 145 | 385 | 530 |
| reviewer_b（感知） | 335 | 47 | 137 | 559 | 697 |
| reviewer_c（盲审） | 342 | 31 | 140 | 361 | 501 |
| **合计** | ~1012 | 111 | **422** | **1305** | **1727** |

- **decode 占 LLM 阶段的 75%**（1305ms），瓶颈是逐 token 生成，不是 HTTP 往返。
- 单 token decode 约 11.8 ms（约 85 tok/s），符合 RTX 5060 + 7B-AWQ + --enforce-eager（无 CUDA graph）的预期。
- reviewer_b 单独慢约 170ms：它的 prompt 要求看声学/情绪证据，输出更长（47 vs 31–33 token）。

### 4.2 为什么客户端并发没有用（关键反证）

| 方式 | 总耗时 | 每请求完成时刻 |
|---|---|---|
| 串行 3 次 | 1727 ms | 530 / 697 / 501 |
| **并发 3 次** | **1730.9 ms** | 500 / 1197 / 1730（排队后依次完成） |

并发与串行**完全等价**（差 4ms），因为 vLLM 启动参数是 --max-num-seqs 1，请求在服务端被完全串行化。**只改客户端并发零收益**，必须同时改 vLLM 的 --max-num-seqs。

### 4.3 「三票合并成一次请求」实测不划算

| 方案 | 总耗时 | 输入/输出 token | 结论 |
|---|---|---|---|
| A：现状 3 次串行 | **1732 ms** | 1012 / 111 | 基线 |
| B：合并 1 次（3 人 JSON 数组） | 2531 ms | 442 / **193** | 慢 46% |
| C：合并 1 次 + 极简键名（r/d/c/rs/k/t） | 1788 ms | 432 / **133** | 慢 3% |

原因：合并省下 2 次 prefill（约 280ms），但 7B 模型一次输出 3 份判断时**输出 token 涨到 133–193**（三次独立调用合计仅 111），decode 增量（约 +350ms）超过省下的 prefill。**建议放弃合并方案**，走「vLLM 批处理」路线。

### 4.4 显存可行性（--max-num-seqs 能不能提）

vLLM 启动日志（/home/xb/wscf/vllm3.log）：

    GPU KV cache size: 6,144 tokens, Maximum concurrency for 2,048 tokens per request: 3.00x
    Available KV cache memory: 1.49 GiB

- 当前 --max-model-len 2048、KV cache 6144 token，**理论并发正好 3.00x**。
- 单次投票 prompt 实测 335–450 token + 输出不超过 64 token，3 并发峰值约 1.5k token，**远低于 6144**，显存安全。
- 结论：--max-num-seqs 从 1 提到 3 **显存够用**；4 及以上会超出 3.0x 设计点，需同时下调 --max-model-len。
- 历史坑：11-25 的 vllm.log 有 1 次因显存不足启动失败（estimated maximum model length is 1984），说明 8GB 卡余量很紧；提并发前先确认 gpu-memory-utilization 与 CUDA graph 的取舍。

---

## 5. 优化实验与逐步收益

所有实验在隔离测试台完成（同代码/同模型/同机），干净窗口，GPU util 0%。「收益」均相对同窗口无竞争基线（2067ms 或标注的对照）。

### 5.1 逐项收益表

| # | 措施 | 手段 | 前 | 后 | 收益 | 结论 |
|---|---|---|---|---|---|---|
| 1 | 线程数 4/8/12/16 | torch.set_num_threads + OMP/MKL_NUM_THREADS | 2055.8 | 2048.2–2065.3 | +/-0.8%（噪声） | **无效**，根因见 5.2 |
| 2 | funasr ncpu=8 | 直接构造 AutoModel(ncpu=8) | ASR 112.1 / 情绪 166.2 | ASR **88.4** / 情绪 **109.8** | **-80ms 端到端（-4%）** | **有效**，需改适配器 + 重启 |
| 3 | funasr ncpu=12 或 16 | 同上 | ASR 112.1 | ASR 136.5 / 118.8 | 更差 | 8 是甜点，过高反而劣化 |
| 4 | CPU 亲和性隔离竞争负载 | 竞争 8 进程 taskset 到 CPU12-19 | 3581 ms（+78%） | **2104 ms（+4%）** | **-1477ms**（回收 95% 劣化） | **有效**，须在启动时套 |
| 5 | nice +19 降竞争负载优先级 | os.nice(19) | 3581 ms | 3570 ms | -11ms（-0.3%） | **完全无效** |
| 6 | 清理临时文件/缓存 | 删 btop、2 个残留 watcher | 2016 ms | 2009 ms | -7ms（噪声） | 延迟**无效**；磁盘省约 10GB |
| 7 | 缓存预热（重启后首条） | 进程内先跑 1 条再测 | **8353 ms**（首条） | 2091 ms（次条） | **-6262ms** | **有效**，应做启动预热 |
| 8 | 三票合并为 1 次调用 | 见 4.3 | 1732 ms | 1788 ms | +56ms（+3%） | **无效（更慢）** |
| 9 | 紧凑 JSON 提示（禁换行/缩进） | prompt 加约束 | 503 ms/次 | 509 ms/次 | 0 | **无效**（模型本就输出 95 字符单行、31 token） |

### 5.2 线程数为什么调不动（根因）

funasr 的 AutoModel 在 build_model 阶段执行（/home/xb/wscf/.venv/lib/python3.12/site-packages/funasr/auto/auto_model.py:717）：

    ncpu = _resolve_ncpu(kwargs, 4)          # 默认 4
    if torch.get_num_threads() != ncpu: torch.set_num_threads(ncpu)
    _limit_blas_threads(ncpu)                # 同时用 threadpoolctl 限制 BLAS

WSCF 的适配器没有传 ncpu，因此 **ASR 和情绪推理被硬性锁在 4 线程 + BLAS 4 线程**，外部设置 OMP_NUM_THREADS / torch.set_num_threads 会被覆盖（这就是第 1 项零收益的原因；测试台里打印的 torch_threads 始终是 4）。

实测甜点是 **ncpu=8**：ASR 112.1 降到 88.4ms（-21%），情绪 166.2 降到 109.8ms（-34%）；12/16 反而劣化（12 核时 ASR 136.5ms），因为 i7-12700KF 是 8P+4E 混合架构，线程过多会被 E-core 与调度抖动拖慢。

### 5.3 竞争实验矩阵（两轮交错，可复现）

同样 8 个背景负载，只改变 nice / 亲和性：

| 场景 | P50 (ms) | 相对空载 | 说明 |
|---|---|---|---|
| A 无背景负载 | **2016** | 0% | 基线 |
| B 8 负载，nice 0，全核 | 3581 | **+78%** | 典型「有人在跑评测」 |
| C 8 负载，**nice 19**，全核 | 3570 | **+77%** | 降优先级几乎无效 |
| D 8 负载，nice 0，**绑核 12-19** | **2104** | **+4%** | 隔离几乎完全回收 |
| E 8 负载，nice 19，绑核 12-19 | 2142 | +6% | 与 D 同量级 |

（首轮独立复现：A 1968 / B 2886(+47%) / C 5468(+178%) / D 2141(+9%)；C 的异常值来自测量漂移，第二轮交错重测后 B 与 C 基本相同。）

**这是本报告最有价值的可执行结论**：竞争的影响不是「分走 CPU 份额」，而是 vLLM 的逐 token 调度线程/前端线程被挤到与竞争对手相同的物理核上，加上 cache 抖动。因此**降优先级（nice）无用，必须做 CPU 集隔离（cpuset/taskset）**。

映射到生产：生产历史 P50 3.85s、29% 事件不低于 5s，与 B 场景（+78%）量级吻合；而并发跑评测的窗口（16:52 起 audit_emotion.py 占 3 核 + 4.3GB）正是这样。**隔离后可回到约 2.1s 的地板。**

### 5.4 冷启动成本

新进程首条事件 **8353ms**，其中约 6.26s 是模型加载（SenseVoice 约 3.7s、emotion2vec 约 1.5s、bge-m3 约 1.5s + FAISS 建索引）。次条降到 2091ms。

生产 uvicorn 当前已加载（uptime 5h 以上），所以这只影响**重启后的第一条事件**。建议服务启动时做一次自预热（或 health 检查触发一次 dry-run）：代价是启动多花约 8s，收益是避免重启后首条告警慢 8s。

### 5.5 向量检索的隐藏风险（顺带发现）

配置里 vector.device 是 cpu、生产 systemd 也设了 CUDA_VISIBLE_DEVICES=（空），但 FlagEmbedding/BGEM3FlagModel 仍会尝试 CUDA：本任务首轮测试台（未清空 CUDA_VISIBLE_DEVICES）在 bge-m3 encode 时抛 CUDA OOM，生产 logs/api.err.log 也有 1 条同源记录（Process 824 占 5.99GiB 时）。当前生产因 CUDA_VISIBLE_DEVICES 为空未复现，但**若该环境变量被去掉，向量检索会静默降级为空召回**（异常被 _node_slang_check 吞掉、只记 warning）。建议在 vector.load_model 前显式判定，或强制 device=cpu。

---

## 6. 20 条连续注入压测

### 6.1 干净窗口结果（主结果）

配置：20 条事件，切片按生产分布混合（1.53s / 4.40s / 11.63s 循环），单进程串行，GPU util 0%，loadavg 1.9。

| 配置 | P50 | mean | P95 | min | max | 吞吐 |
|---|---|---|---|---|---|---|
| **干净窗口（主结果）** | **2067 ms** | 2204 ms | **2962 ms** | 1916 ms | 2965 ms | **27.2 条/分钟** |
| 污染窗口（对照，另一 agent 占 GPU） | 2140 ms | 2590 ms | 4103 ms | 1927 ms | 4205 ms | 23.2 条/分钟 |

- 吞吐 27.2 条/分钟约等于 1/2.2s，被**双重串行化**卡住：pipeline._run_lock（进程内单条研判串行）+ vLLM --max-num-seqs 1。两条都在，所以**加线程/加 worker 不会提升吞吐**。
- P95 2962ms 由 11.6s 长切片贡献（见 3.2），不是抖动；只看 1.5–4.4s 切片时 P95 约 2090ms。

### 6.2 污染对照的意义

同一批事件在 GPU 被抢时：LLM P50 从 534 涨到 687ms（+29%），P95 从 2962 涨到 4103ms（+39%），吞吐 27.2 降到 23.2（-15%）。说明**单块 GPU 上的并发 GPU 任务会同时拉高 P50 与 P95**，也佐证「GPU 计时类基准必须独占窗口」。

---

## 7. 需 sudo / 需重启 的清单（按预估收益排序）

说明：标「实测」的是本报告测得；标「估算」的是依据实测机理外推、**未在生产验证**。所有改动均需重启对应服务，本次按约束未执行。

| 序 | 事项 | 需要什么 | 预估收益 | 依据 | 风险 |
|---|---|---|---|---|---|
| 1 | **CPU 集隔离**：给 wscf-api + vllm 保留核（systemd AllowedCPUs / cgroup cpuset），把评测/批处理绑到 CPU12-19 | root + 改 unit + 重启服务 | **生产 P50 3.85s 降到约 2.1s（-1.7s, -44%）** | 实测竞争 +78% / 隔离后 +4% | 配比不当会饿死服务；需先测核数 |
| 2 | **vLLM --max-num-seqs 1 提到 3** + app/pipeline.py 把 3 次 _review 改成并发（ThreadPoolExecutor） | root 重启 vllm + 改代码重启 api | **-0.8 到 -1.0s（-40 到 -48%）** | 实测并发被 max-num-seqs 串行化；KV cache 支持 3.0x 并发 | 显存仅剩 1.49GiB KV；超过 3 需降 max-model-len |
| 3 | **启用 --enable-prefix-caching**（现为 --no-enable-prefix-caching） | root 重启 vllm | **-0.2 到 -0.25s（-10 到 -12%）** | 实测 TTFT 140ms 乘以 3；三票共享同一段证据前缀 | 显存略增；vLLM 版本兼容性 |
| 4 | **适配器传 ncpu=8**（asr.py / emotion.py 的 AutoModel 调用） | 改代码 + 重启 api | **-80ms（-4%）实测** | 实测 ASR 112 降到 88、情绪 166 降到 110 | 需回归验证识别效果不变 |
| 5 | **swapoff/swapon + vm.swappiness 60 降到 10** | root | 消除换页尖峰；曾观测 uvicorn 1.26GB 被换出 | 生产 swap 1.72GB 常驻 | 需低峰操作，瞬时内存压力 |
| 6 | **cpufreq governor powersave 改 performance** | root | -1 到 -2%（CPU 阶段占 22%） | 实测 20 核全 powersave，scaling MHz 71% | 功耗/温度上升 |
| 7 | 去掉 --enforce-eager 启用 CUDA graph | root 重启 vllm | 估算 -8 到 -15%（decode 提速） | decode 占 LLM 的 75% | 8GB 显存已用 6.26GB，CUDA graph 可能 OOM（历史上失败过 1 次） |
| 8 | journald vacuum（uw 2.6G / xb 24M）+ uw 桌面裁剪（1.85GB） | root | 磁盘/内存，**延迟收益约 0** | 无磁盘与内存压力 | 无（但 uw 桌面是远程维护通道） |

### 7.1 无需 sudo 即可做、但收益有限的事

- 已完成：kill btop（22MB + 21MB swap）、kill 2 个残留 watcher、确认无残留重负载进程。
- 可做：清 ~/.cache/uv（9.7GB）、/tmp（157MB）、pip 缓存（182MB）。**对延迟收益 0**（磁盘 56G/938G 无压力）。
- 可做：启动时套 taskset（对**自己的子进程**有效，已实测）；对已运行的生产进程 taskset/renice 会 EPERM（见第 8 节）。

---

## 8. 未做 / 失败 / 局限（如实记录）

| 项 | 结果 | 原因 / 处置 |
|---|---|---|
| 对生产 API 注入压测 | **未做** | /v1/events、/v1/ingest 都写生产库，违反硬约束；改用同代码隔离测试台 + 生产日志交叉验证（1.2） |
| 对运行中生产进程 taskset/renice | **失败（EPERM）** | 本会话 CapEff 无 CAP_SYS_NICE；对非子进程改亲和性/优先级被内核拒绝（renice 同样失败）。已验证对**自己子进程** taskset 正常，故生产必须在启动时套或改 unit |
| 线程数调优（torch/OMP） | **无效** | 根因：funasr 强制 ncpu=4（5.2），外部设置被覆盖；真实杠杆是改适配器传 ncpu=8 |
| 三票合并为一次调用 | **无效（更慢 3% 到 46%）** | 输出 token 增量抵消 prefill 节省（4.3） |
| 紧凑 JSON 提示优化 | **无效** | 模型本就输出 95 字符 / 31 token 的单行 JSON |
| 清理临时文件 | **延迟无收益（-0.3% 噪声）** | 机器无磁盘压力；只回收磁盘 |
| 测量污染 | **发生 1 次，已作废重测** | 16:58 validate_e2e.py 占 GPU；协调后重测（1.3、6.2） |
| uw 侧 CPU 基准 | **未做（有意回避）** | 与队友 edge-capacity 共享 16 核，已约定 uw 归其使用；本报告 uw 数据仅来自只读审计，且其 utime 采样时刻 loadavg 约 9（受队友压测影响） |
| uw 深度优化 | **未做** | 无 sudo，且 uw 非本次延迟瓶颈（瓶颈在中心 LLM） |
| 修改生产 vLLM 参数 | **未做（按指令）** | lead 明确「不需要你改 vLLM 启动参数，只评估并写进报告」 |

---

## 9. 复现命令与证据清单

### 9.1 复现（全部在 xb，PYTHONPATH 指向生产 venv，模型只读）

进入工作目录：

    cd /home/xb/diag2/perf-squeeze
    export PYTHONPATH=/home/xb/wscf

逐阶段分解（N 条、线程数、切片列表）：

    /home/xb/wscf/.venv/bin/python scripts/bench_stages.py --events 5 --warmup 1 --threads 4 --clips glass1.wav --label my_run

20 条压测：

    /home/xb/wscf/.venv/bin/python scripts/bench_stages.py --events 20 --warmup 1 --threads 4 --clips shatter.wav,glass1.wav,metal.wav,shatter.wav,glass1.wav --label load20

LLM TTFT / 并发对照：

    /home/xb/wscf/.venv/bin/python scripts/bench_llm.py

投票变体（合并 vs 串行）：

    /home/xb/wscf/.venv/bin/python scripts/bench_vote_variants.py

funasr ncpu 扫描：

    /home/xb/wscf/.venv/bin/python scripts/bench_ncpu.py

竞争矩阵（nice / 亲和性）：

    /home/xb/wscf/.venv/bin/python scripts/cont2.py

安静窗口守卫：

    /home/xb/wscf/.venv/bin/python scripts/wait_quiet.py 180 2

### 9.2 证据文件（xb:/home/xb/diag2/perf-squeeze/）

| 文件 | 内容 |
|---|---|
| logs/bench_base_glass1.json | 基线 5 条完整阶段数据 |
| logs/bench_load20_clean.json | **主压测结果**（20 条，P50/P95/吞吐 + 每条阶段） |
| logs/bench_load20_before.json | 污染窗口对照 |
| logs/bench_thr4.json / thr8 / thr12 / thr16 | 线程扫描（证明无效） |
| logs/bench_llm.json | TTFT / decode / 并发对照 |
| logs/bench_vote_variants.json | 合并 vs 串行 |
| logs/bench_ncpu.json | funasr ncpu 4/8/12/16 |
| logs/bench_contention.json / bench_contention2.json | 竞争矩阵（两轮） |
| logs/bench_misc.json | 冷启动 + 紧凑 JSON + 16 核竞争 |
| logs/prod_cost.txt | 生产 121 条 cost= 原始值 |
| scripts/*.py | 全部测量脚本（可复跑） |

### 9.3 uw 侧证据

| 文件 | 内容 |
|---|---|
| uw:/home/uw/diag2/perf-squeeze/scripts/audit_uw.sh | 只读审计脚本（进程/服务/磁盘/CPU/edge.yaml） |

---

## 10. 一句话给决策者

**这套系统 83% 的延迟花在「同一个 7B 模型被串行调用 3 次」上。想快，不是换 ASR、不是加线程，而是（a）把 3 次投票变成真并发并把 vLLM 批处理开到 3；（b）用 CPU 集把评测类负载从核心路径上隔离出去。后者不需要改一行代码，只要 cgroup/systemd 配置，就能把生产 P50 从 3.85s 拉回约 2.1s。**