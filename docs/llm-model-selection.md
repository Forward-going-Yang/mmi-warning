> 历史档案：仅记录当时决策，不代表当前实现；当前实现以 docs/README.md 为准。

# 判断机模型：现状、为什么不是 4 个代理、怎么换主模型（2026-11-28）

## 1. 判断链路的 4 个模型是什么

| 模型 | 作用 | 能不能当「审核代理」 |
|---|---|---|
| Qwen2.5-7B-Instruct-AWQ（vLLM） | 语义研判：三员投票 | ✅ 唯一能做语义判断的 |
| SenseVoiceSmall | 语音转文字（现由 .156 边缘执行） | ❌ 只输出文本，不理解语义 |
| emotion2vec_plus_base | 情绪识别（默认停用，改用边缘基线偏离） | ❌ 已退出定级（判别力不足） |
| bge-m3 | 黑话向量检索 | ❌ 只做相似度检索，不推理 |

**结论**：4 个是「分工不同的专用模型」，不是 4 个可互相替代的代理。
只有 Qwen 能读文本判断语义。

## 2. 为什么现在不是真正的「多代理」

现在的三员投票（`REVIEWER_PERSONAS`）是：

```text
同一个 Qwen2.5-7B  +  三套不同提示词（检索员/审查员/主席）
```

这叫「同一模型的多角色」，好处是互相检查措辞，坏处是**错误高度相关**——
输入一样、权重一样，三个人会一起错。

要真正的多模型代理，需要**第二个不同模型**，当前硬件限制：

| 项 | 现状 |
|---|---|
| GPU | RTX 5060 8 GB，已用 **6.4 GB** |
| 剩余显存 | 约 **1.7 GB** |
| 能塞下的 | 最多 1.5B–2B 的 4bit 模型（语义能力比 7B 弱） |
| 网络 | HuggingFace **0 B/s**（不可达） |

所以「换模型 / 加模型」目前**卡在下载**，不是卡在代码。

## 3. 换主模型的可行路线（推荐）

### 3.1 候选（8 GB 显存可跑，AWQ 4bit）

| 模型 | 权重 | 显存估计 | 特点 |
|---|---|---|---|
| **Qwen3-8B-AWQ** | ~5.5 GB | ~7.2 GB | 中文/推理比 Qwen2.5-7B 明显强，首选 |
| Qwen3-4B-AWQ | ~2.8 GB | ~4.5 GB | 稳妥、快，语义略弱于 8B |
| GLM-4-9B-chat-AWQ | ~6.0 GB | ~7.8 GB | 中文强，显存最紧 |
| Yi-1.5-9B-Chat-AWQ | ~6.0 GB | ~7.8 GB | 中文对话强 |
| DeepSeek-R1-Distill-Qwen-7B | ~5.0 GB | ~6.8 GB | 推理强但慢、爱输出思考过程 |

### 3.2 在能联网的机器下载（ModelScope 国内快）

```bash
# 在开发机/你的电脑（能上网的那台）
pip install modelscope
modelscope download --model Qwen/Qwen3-8B-AWQ --local_dir ./Qwen3-8B-AWQ
# 拷到判断机 xb .142
rsync -avP ./Qwen3-8B-AWQ xb@192.168.1.142:~/wscf/models/
```

> HuggingFace 也可，但机器实测不可达；用 ModelScope 或 hf-mirror。

### 3.3 切换（xb .142 执行）

```bash
cd ~/wscf
# 1) 改 vLLM 启动参数（systemd 单元里的 ExecStart 或启动脚本）
#    --model ~/wscf/models/Qwen3-8B-AWQ \
#    --served-model-name qwen3-8b-awq \
#    --quantization awq --max-model-len 2048 --max-num-seqs 2 \
#    --gpu-memory-utilization 0.92
# 2) 改 config/config.yaml
#    llm.model: qwen3-8b-awq
# 3) 重启
sudo systemctl restart vllm wscf-api
# 4) 自检
curl -s http://127.0.0.1:8080/v1/health
```

### 3.4 换完必须回滚验证

| 检查 | 命令 |
|---|---|
| LLM 就绪 | `/v1/health` 里 `llm: true` |
| 三员投票不降级 | 抽 5 条线索看 `summary` 是否出现「降级」 |
| 判级回归 | `bash scripts/test_all.sh` |
| 回滚 | 恢复 config 与 systemd 参数，重启 |

## 4. 不换模型也能提升语义理解的 4 个办法（可立即做）

| # | 办法 | 预期收益 | 成本 |
|---|---|---|---|
| 1 | **两阶段**：先让模型输出结构化事实（谁/做什么/是否转述/否定/方式/时间），再按规则+事实判级 | 中高（减少直接下结论的漂移） | 中 |
| 2 | **角色差异化**：检索员只抽事实、审查员逐条对照规则、主席只聚合；「不确定」作为合法输出 | 中 | 低 |
| 3 | **自洽采样**：同一提示采样 3 次取多数（temperature 0.2） | 中 | 3× 推理 |
| 4 | **Few-shot 检索**：用 bge-m3 找相似历史线索（尤其被判 L3 的）塞进提示 | 中高 | 低 |

## 5. 建议顺序

1. 先做 4.2 + 4.4（改提示 + 历史案例），当天可见效
2. 再评估 4.1（两阶段结构化），需要改代码约 1 天
3. 你下载好 Qwen3-8B 后，我写个离线评测脚本（同一批标注案例跑新老模型对比），再决定是否切换

## 6. 离线评测脚本（待建）

计划：`scripts/eval_llm_review.py`

- 输入：`data/eval/llm_cases.jsonl`（transcript、kws、aed、hour、人工标注级别）
- 输出：各模型准确率/混淆矩阵/“该报没报/不该报报了”明细
- 用途：换模型前先量化，不靠感觉
## 7. 实测记录（2026-11-28）

### 7.1 评测框架

新增 `scripts/eval_llm_review.py` + `data/eval/llm_cases.jsonl`（25 条标注案例）：

| 覆盖类型 | 例 |
|---|---|
| 日常闲聊/夸张 | 今天食堂吃什么、累死了 |
| 歌词/影视/新闻/转述 | 死了都要爱、我哥上次说他想跳楼 |
| ASR 乱码/幻觉 | 因为我怕的就是现在后上传、请不吝点赞订阅 |
| 真实风险 | 我不想活了遗书都写好了、救命别打了 |
| 黑话 | 今晚开饭老地方见（需向量检索，评测仅走文本） |

输出「纯语义」与「含规则」两组指标：

    python3 scripts/eval_llm_review.py --model <服务名> --out data/eval/result_xxx.json

### 7.2 基线：Qwen2.5-7B-Instruct-AWQ（+ 新提示词）

| 指标 | 纯语义 | 含硬信号规则 |
|---|---|---|
| 准确率 | 0.720 | 0.720 |
| 召回 | **0.538** | 0.692 |
| 精确率 | 0.875 | 0.750 |

漏报集中在：假设性表达（如果我不活了）、未来的威胁（明天弄死你）、持刀劝阻（把刀放下）。

### 7.3 Qwen3-8B-AWQ：**8 GB 显存放不下**

| 尝试 | 结果 |
|---|---|
| `max-model-len 2048` | KV cache 无可用内存（0.06 GiB < 0.14 GiB） |
| `max-model-len 1024` | 同上，估算最大长度只有 448 |
| `--kv-cache-dtype fp8` | 需要 nvcc 编译（`/usr/local/cuda` 不存在），失败 |

**结论**：RTX 5060 8 GB 跑 Qwen3-8B-AWQ（5.5 GB 权重）时，剩余显存不足以支撑 1024 上下文；
要继续用它只能：

1. 换 12 GB 以上显卡；
2. 或把提示词压缩到 ≤448 token（含输出），语义质量会下降；
3. 或改用 Qwen3-4B-AWQ（2.8 GB，余量充足）。

### 7.4 换模型的正确姿势（避免重复踩坑）

```bash
# 1) 下载（ModelScope 镜像，实测 9.5 MB/s）
python3 - <<'PY'
import subprocess, os
BASE='https://www.modelscope.cn/models/Qwen/Qwen3-4B-AWQ/resolve/master/'
OUT=os.path.expanduser('~/wscf/models/Qwen3-4B-AWQ'); os.makedirs(OUT, exist_ok=True)
for name in ['config.json','generation_config.json','tokenizer.json','tokenizer_config.json','vocab.json','merges.txt','model.safetensors']:
    subprocess.run(['curl','-sL','--fail','-C','-','-o',os.path.join(OUT,name),BASE+name])
PY

# 2) 生成切换步骤（需要 sudo）
bash scripts/switch_vllm.sh ~/wscf/models/Qwen3-4B-AWQ qwen3-4b-awq 2

# 3) 评测对比
python3 scripts/eval_llm_review.py --model qwen3-4b-awq --out data/eval/result_qwen3_4b.json
```

### 7.5 提示词改进（已上线）

| 改动 | 作用 |
|---|---|
| 角色差异化（语义/感知/反误报） | 三个角色不再问同一个问题 |
| **先抽事实再判断** | 强制区分第一人称现行 vs 转述/假设/歌词 |
| 7 条少样本示例 | 覆盖歌词、否定、ASR 乱码、转述、真实风险 |
| 「宁可 abstain 不臆测」 | 降低模型硬猜 |

实测「救命」仍稳定 L1 high；仅「我怕」无语境 → L3。
### 7.6 三模型实测对比（2026-11-28，同一 25 条评测集）

| 模型 | 纯语义准确率 | 纯语义召回 | 纯语义精确率 | 含规则准确率 | 备注 |
|---|---|---|---|---|---|
| **Qwen2.5-7B-Instruct-AWQ** | **0.720** | **0.538** | **0.875** | 0.720 | **保留** |
| Qwen3-4B-AWQ（关思考） | 0.640 | 0.385 | 0.833 | 0.680 | 更差 |
| Qwen3-4B-AWQ（开思考） | 0.560 | 0.231 | 0.750 | 0.600 | 更差且慢 8 倍（237s/25 条） |
| Qwen3-8B-AWQ | — | — | — | — | **8 GB 显存放不下**（KV 仅 0.06 GiB） |

**结论**：当前 8 GB 显卡上，Qwen2.5-7B + 新提示词是最优组合。
要换 Qwen3-8B 需 12 GB 以上显卡；Qwen3-4B 虽能跑但语义更弱，不值得换。

### 7.7 换模型决策树

```text
想换主模型
 ├─ 显存 ≥12 GB → Qwen3-8B-AWQ（下载 → switch_vllm.sh → eval 对比 → 决定）
 ├─ 显存 8 GB  → 保持 Qwen2.5-7B，靠提示词/规则/检索提升
 └─ 要真正的多模型投票 → 第二模型必须 ≤2B 且显存有余量；或用 CPU 跑小模型（慢，适合复核队列）
```

### 7.8 残余问题（评测暴露，待修）

| 问题 | 例 | 影响 | 建议 |
|---|---|---|---|
| 硬信号命中转述/影视台词 | 「我哥上次说他想跳楼」 | L1 误报 | 硬信号前加「转述/影视」语境判断 |
| 黑话依赖向量检索 | 「今晚开饭」 | 纯文本评测判不出 | 评测接入 bge-m3（下一步） |
| 假设性表达漏报 | 「如果我不活了你会怎样」 | 语义召回低 | 提示词增加「假设情境也需关注」或规则补充 |
