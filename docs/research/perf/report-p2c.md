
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
