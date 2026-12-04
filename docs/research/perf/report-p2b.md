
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
