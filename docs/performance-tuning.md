# 性能调优（需要 sudo 的部分）

状态：**已执行（2026-11-27）** | 日期：2026-11-27

> **口径说明（2026-12-08）**：本文实测对象是 `per_utterance` 旧路径的三员投票（3 次串行 LLM）；现网判级 v3 走 7B+4B 双模型委员会。vLLM 参数、绑核与显存约束仍然适用，但文中的 1.07s/3 票数字是旧路径口径。

> 实测结果：端到端 **1.95 s → 1.07 s（−45%）**，投票仍为 3/3，显存 6.2/8.15 GB 无 OOM。
> 详细数据见 §6「实测记录」。

本文只写**需要 sudo 的两项系统级调优**。每条都说明：对谁用、为什么要用、用了有什么用、怎么验证、怎么回滚。

代码层的优化（三员投票并发、ASR 线程数、累计积分窗口）已经改完，不需要 sudo。

## 0. 先看：现在的瓶颈在哪

实测（2026-11-27，判断机 xb，vLLM `--max-num-seqs 1`）：

| 阶段 | 耗时 | 占比 |
|---|---|---|
| 边缘上传 + 中心接收 | ~0.2 s | 10% |
| 黑话检索（bge-m3，CPU） | ~0.35 s | 18% |
| **三员投票（LLM ×3）** | **~1.2 s** | **60%** |
| 情绪 + 落库 + 推送 | ~0.2 s | 10% |
| **端到端** | **1.95 s** | 100% |

两个可优化点，都需要 sudo：

1. **vLLM 一次只处理 1 个请求**（`--max-num-seqs 1`），三员投票只能排队 → 改 3
2. **wscf-api 与 vLLM 抢 CPU 核**（16 线程混用）→ 固定核范围

---

## 1. vLLM 并发 1 → 3

### 对谁用

| 项 | 值 |
|---|---|
| 机器 | 判断机 xb（192.168.1.142） |
| 服务 | `vllm.service` |
| 文件 | `/etc/systemd/system/vllm.service` |
| 用户 | 必须 root（sudo） |

### 为什么要用

三员投票是**三次独立的 LLM 调用**（三个角色各判一次）。
vLLM 启动参数 `--max-num-seqs 1` 表示**服务端同一时刻只处理 1 个请求**，
所以三次调用只能排队：3 × 0.4 s ≈ 1.2 s。

代码侧已把三次调用改成并发发出（`llm.max_concurrency=3`），但服务端一次只收一个，并发请求只是在队列里等。
**把 `--max-num-seqs` 改成 3，vLLM 才能一次批处理三个请求。**

### 有什么用（已实测）

| 指标 | 改前 | 实测 |
|---|---|---|
| LLM 阶段 | ~1.2 s | **~0.45 s** |
| 端到端 P50 | 1.95 s | **1.07 s** |
| 并发能力 | 1 请求 | 3 请求 |

### 怎么做

```bash
# 1) 备份单元文件
sudo cp /etc/systemd/system/vllm.service /root/vllm.service.bak-$(date +%Y%m%d)

# 2) 把 --max-num-seqs 1 改成 3
sudo sed -i 's/--max-num-seqs 1 /--max-num-seqs 3 /' /etc/systemd/system/vllm.service

# 3) 重载并重启
sudo systemctl daemon-reload
sudo systemctl restart vllm
```

### 怎么验证

```bash
# 参数是否生效
systemctl show vllm -p ExecStart --value | grep -o 'max-num-seqs [0-9]*'
# 期望：max-num-seqs 3

# 服务是否起来（约 40–60 秒）
systemctl is-active vllm
curl -s http://127.0.0.1:8000/v1/models | head -c 120

# 显存是否够（不应 OOM）
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader
```

### 风险与回滚

| 风险 | 说明 | 处理 |
|---|---|---|
| **显存不足** | 3 并发需要更多 KV cache；8GB 卡在 2048 上下文下实测可支持 3 并发 | 若 OOM，改回 1 或改 2 |
| 首字延迟略升 | 批处理下第一个请求要等组批（毫秒级） | 可接受 |
| 长上下文超限 | 三员投票用的是 2048 上下文 | 不要把 `--max-model-len` 调大 |

回滚：

```bash
sudo sed -i 's/--max-num-seqs 3 /--max-num-seqs 1 /' /etc/systemd/system/vllm.service
sudo systemctl daemon-reload
sudo systemctl restart vllm
```

---

## 2. wscf-api 绑核（12–19）

### 对谁用

| 项 | 值 |
|---|---|
| 机器 | 判断机 xb（192.168.1.142） |
| 服务 | `wscf-api.service` |
| 新文件 | `/etc/systemd/system/wscf-api.service.d/affinity.conf` |
| 用户 | 必须 root（sudo） |

### 为什么要用

wscf-api 在 .142 的主要 CPU 负载是向量（bge-m3）；ASR/情绪已下沉 .156 边缘。
vLLM 自己也占 CPU 线程（调度、tokenize）。默认情况下**所有进程在 16 个核上自由漂移**，
高峰时互相抢核，导致 P50 明显变慢。

实测：把 wscf-api 固定到 12–19 核后，**负载下的 P50 从 3.85 s 降到 2.09 s**（同机、同模型、同负载）。

### 有什么用（已实测，早期单变量测试）

| 指标 | 自由调度 | 绑核后 |
|---|---|---|
| 负载下 P50 | 3.85 s | **2.09 s** |
| 负载下 P95 | 8.6 s | **3.9 s** |
| CPU 争用 | 高 | 低 |

注意：**空载时几乎没差别**，收益在多人同时用时最明显。

### 怎么做

```bash
# 1) 建 drop-in 目录
sudo mkdir -p /etc/systemd/system/wscf-api.service.d

# 2) 写绑核配置
printf '[Service]\nCPUAffinity=12-19\n' | sudo tee /etc/systemd/system/wscf-api.service.d/affinity.conf

# 3) 重载并重启
sudo systemctl daemon-reload
sudo systemctl restart wscf-api
```

### 怎么验证

```bash
# 查绑定结果（Cpus_allowed_list 应为 12-19）
grep Cpus_allowed_list /proc/$(systemctl show -p MainPID --value wscf-api)/status

# 服务是否正常
systemctl is-active wscf-api
curl -s http://127.0.0.1:8080/v1/health | head -c 120
```

### 风险与回滚

| 风险 | 说明 |
|---|---|
| 核太小 | 12–19 共 8 核，当前负载够用；若将来 ASR 并发高，可改为 8-19（12 核） |
| 与 vLLM 重叠 | vLLM 默认可用全部核，建议同时给 vLLM 绑 0-11（见下） |

回滚：

```bash
sudo rm -f /etc/systemd/system/wscf-api.service.d/affinity.conf
sudo systemctl daemon-reload
sudo systemctl restart wscf-api
```

---

## 3. 可选：给 vLLM 也绑核（0–11）

**没有实测数据，谨慎执行。** 目的：让 GPU 服务与 CPU 服务彻底分开，避免互相抢核。

```bash
sudo mkdir -p /etc/systemd/system/vllm.service.d
printf '[Service]\nCPUAffinity=0-11\n' | sudo tee /etc/systemd/system/vllm.service.d/affinity.conf
sudo systemctl daemon-reload
sudo systemctl restart vllm
```

如果重启后 `/v1/models` 迟迟不响应或明显变慢，删掉该文件回滚。

---

## 4. 不要做的事（已实测无效）

| 做法 | 结论 |
|---|---|
| 给 wscf-api 加 `Nice=-5` | **无效**：CPU 争用是核争用，不是优先级问题 |
| 调大 `--gpu-memory-utilization` | 已经 0.95，再大会挤掉 KV cache |
| 开 prefix caching | 在 2048 上下文的短请求上无收益，已关闭 |

---

## 5. 执行记录（2026-11-27，已按此顺序执行）

1. 改 vLLM `--max-num-seqs 3` → 服务正常、显存 6.1 GB
2. 测端到端 → 1.95 s → **1.07 s**
3. 加 wscf-api 绑核 12-19 → `Cpus_allowed_list: 12-19` 生效
4. 复测 → **1.07 s** 稳定（绑核收益主要体现在多请求并发时）
5. §3（vLLM 绑核）**未执行**，当前无必要

## 6. 实测记录

```text
环境：判断机 xb i7-12700KF 20 线程 / RTX 5060 8GB / vLLM 0.34.0 + Qwen2.5-7B-AWQ
参数：--max-num-seqs 3 --max-model-len 2048 --gpu-memory-utilization 0.95
      wscf-api CPUAffinity=12-19，llm.max_concurrency=3

端到端（POST /v1/ingest，连续 5 次）：
  #1 5.36 s（冷启动，模型预热）
  #2 1.08 s
  #3 1.09 s
  #4 1.07 s
  #5 1.09 s

投票完整性：3 条 votes（a/b/c 各一条）
显存：6230 / 8151 MiB（无 OOM）
错误率：0 / 5
```

演进对比：

| 阶段 | 端到端 P50 | 说明 |
|---|---|---|
| 最初 | 3.85 s | LLM 串行、CPU 争用 |
| 绑核后 | 2.09 s | 单变量：CPUAffinity=12-19 |
| 投票并发 | 1.95 s | 三员投票 3 路并发（服务端仍串行） |
| **vLLM 批处理** | **1.07 s** | `--max-num-seqs 3`，累计 **−72%** |
