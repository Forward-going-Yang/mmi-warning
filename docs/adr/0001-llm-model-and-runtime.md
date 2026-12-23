> 历史档案：仅记录当时决策，不代表当前实现；当前实现以 docs/README.md 为准。

# ADR-0001 LLM 采用 Qwen2.5-7B-Instruct AWQ INT4 + vLLM

状态：已接受 | 日期：2026-11-25 | 决策人：架构组

## 背景

中心服务器显卡为 RTX 5060，显存 8GB（GDDR7，128-bit，448 GB/s）。中心需运行多智能体语义研判：黑话消歧、语境一致性判断、自杀/自伤/伤人倾向评估、线索分级。研判链路需要多路并发调用与结构化输出。

约束：

1. 全链路本地离线，不得调用外部 API。
2. 显存上限 8GB，需为 KV cache 留出余量。
3. 需要原生函数调用与 JSON 结构化输出，供 LangGraph 节点消费。
4. 授权许可须允许政务/司法场景商用。

## 决策

主模型采用 Qwen2.5-7B-Instruct 的 AWQ INT4 量化权重，推理框架采用 vLLM。

| 项 | 取值 |
|---|---|
| 权重 | Qwen2.5-7B-Instruct-AWQ |
| 量化 | AWQ INT4 |
| 框架 | vLLM，OpenAI 兼容 /v1 |
| 上下文 | 4096 - 8192 |
| 显存占用 | 5.5 - 6.5 GB |

## 理由

1. 显存匹配。7B 在 INT4 下权重约 4.5GB，加运行时与 KV 后仍余 1.5 - 2.5GB，可稳定运行多轮审核。
2. 中文能力满足。中文黑话与语境理解在同量级开源模型中处于前列。
3. 许可清晰。Apache-2.0，无用途限制。
4. 接口标准。vLLM 提供 OpenAI 兼容接口，LangGraph 通过 `base_url` 直连，后续换权重不改代码。
5. 结构化输出。支持 JSON Schema 约束解码，满足三员投票的结构化返回要求。

## 后果

正面：

- 换模型只需替换权重与 `model` 名称，业务代码零改动。
- 前缀缓存可显著降低多智能体连续调用的首字延迟。

负面：

- 8GB 下无法并行加载第二模型，ASR / 情绪 / 检索必须外置到 CPU（见 ADR-0002）。
- 7B 在复杂长链推理上弱于 14B 及以上模型，需通过提示词约束与规则兜底弥补。

## 备选方案

| 方案 | 结论 | 原因 |
|---|---|---|
| Qwen3-8B-Instruct-AWQ | 备选，需实测 | 权重约 6.1GB，剩余 KV 空间不足 1.5GB，长上下文易 OOM；能力更强，可在压测通过后启用 |
| DeepSeek-R1-Distill-Qwen-7B | 不选 | 纯推理模型，无原生函数调用，不适合 LangGraph 工具链 |
| GLM-4-9B-Chat | 不选 | 许可要求商业登记且禁止军事/非法用途，政务场景存在合规风险 |
| 7B FP16 | 不选 | 显存需求约 14GB，超出硬件能力 |
| 外部 API | 不选 | 违反本地离线约束 |

## 实测结论（2026-11-25，RTX 5060 8GB）

| 项 | 结果 |
|---|---|
| 环境 | Arch Linux 7.3.6 / 驱动 620.73.04 / compute_cap 12.0（sm_120） |
| vLLM / torch | 0.34.0 / 2.14.0+cu130 |
| 加载成功 | 是，冷启动约 30 秒 |
| 显存占用 | 6.13 - 6.15 GiB（权重 + 非 torch 开销 5.47 GiB，KV cache 1.49 GiB） |
| 推理速度 | 21 tokens / 0.31 秒（约 68 tok/s） |
| 中文输出 | 正常，可稳定输出 JSON |

### 启动参数是被显存逼出来的，不是随便选的

| 参数组合 | 结果 |
|---|---|
| `--max-model-len 4096 --gpu-memory-utilization 0.90` | 失败：4096 上下文需 0.22 GiB KV，实际仅剩 0.11 GiB |
| 加 `--kv-cache-dtype fp8` | 失败：触发 FlashInfer JIT，需要 nvcc，本机无 CUDA toolkit |
| `--max-model-len 2048 --gpu-memory-utilization 0.95 --attention-backend TRITON_ATTN --max-num-seqs 1 --no-enable-prefix-caching` | **成功**，KV cache 1.49 GiB |

关键点是 `--attention-backend TRITON_ATTN`：默认注意力后端会预留工作区，导致仅剩 0.11 GiB 给 KV cache；切到 Triton 后可用 KV 提升到 1.49 GiB。

### 对架构的影响

1. 上下文上限为 **2048**，不是原设想的 8192。三员审核的提示词必须控制在 2k 以内，证据以结构化字段传递而非全文拼接。
2. 并发为 1（`--max-num-seqs 1`）。多智能体的多次调用必须串行，链路耗时需按串行估算。
3. 若后续需要更长上下文或更高并发，只能降模型规模（Qwen2.5-3B-AWQ）或换用 llama.cpp + GGUF（开销更低），不能靠调参解决。

## 验证

由 [verification.md](../verification.md) 中 V0-02、V0-03、V1-03 覆盖。
