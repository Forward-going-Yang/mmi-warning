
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
