> 历史档案：仅记录当时决策，不代表当前实现；当前实现以 docs/README.md 为准。

# 审查报告回应（2026-11-27）

针对《trunk 更新审查报告》的逐条核对与处理。结论：**P1-1 确实存在，已修并做了故障注入验证**；
P1-2 / P2-1 / P2-2 / P3-1 已修；P2-3 属策略问题，已把现状与风险写进接口契约，等仓库主人定夺。

---

## 1. 逐条处理

| 编号 | 问题 | 判断 | 处理 |
|---|---|---|---|
| **P1-1** | `slang_entries` 取的是索引内存，不是 `rules` 表 | **成立，且比报告描述更容易触发** | 已修：改为 rules 表权威 + 启动预置 + 索引失败回传状态 |
| **P1-2** | ADR-0003 仍写 YAMNet/PANNs 不选 | 成立（报告审查的是旧快照） | 已修：ADR-0003 标「部分被取代」+ 决策表/理由内联标注；另写 ADR-0006 记录换型 |
| **P2-1** | 诊断/验收脚本仍是 CED 口径 | **成立** | 已修：`audio_diagnose.py` 改为复用生产 PANNs 引擎；`audio_detect_test.py` 已改 PANNs（新增外部权重检查、WARN）；文档同步 |
| **P2-2** | `allow_remote_rules` 是死配置 | 成立 | 已修：`ServerConfig` 增加该字段 + `WSCF_ALLOW_REMOTE_RULES` 环境变量映射 |
| **P2-3** | 鉴权只堵了 `/v1/rules` 一个口 | 成立 | **不代改**：其余写接口是设计上要对局域网开放的（边缘/手机）。已在 `api-contract.md` §A.5 写明每个接口的暴露理由与风险，并列出正式版要补的四项 |
| **P3-1** | 自检脚本 docstring 路径写错 | 成立 | 已修：`python scripts/verify_slang_patch.py` |

---

## 2. P1-1 的修复细节

### 2.1 报告指出的链条（复核后确认）

```text
① 前端读 slang_entries ← 索引内存（不是 rules 表）
② 提交时 content = {entries: current + [new]}   ← 整包覆盖语义
③ publish_rules 先写库，再 reload()；reload 失败只 warning
④ 索引丢失时 ensure_index → build() → 回退 DEFAULT_SLANG（16 条）
```

触发后民警看到的是「提交成功」但列表里没有，再录一条就把上一条覆盖掉——**全程无红色报错**。

### 2.2 修法（三处）

| 位置 | 改动 |
|---|---|
| `GET /v1/rules` | `slang_entries` **优先从 rules 表中生效的 slang 规则读取**，索引只作回退 |
| 启动（`lifespan`） | `vector.prime(rules 表词条)`：索引重建的来源是库里的话，不是只有内置 16 条 |
| `POST /v1/rules` | 返回 `index_rebuilt` / `index_error`；失败写审计 `slang.index_failed`；看板显示黄色警告「已写入数据库但索引未生效，请勿重复录入」 |

### 2.3 故障注入验证（实测）

```text
1. 备份并删除 data/faiss/{slang.index, slang_meta.json}   ← 模拟索引丢失
2. 重启 wscf-api
3. GET /v1/rules → slang_entries = 17 条，含民警录入的「今晚加餐」  ✅
4. 注入「今晚熄灯后加餐，别让管教看见」→ L2，命中黑话「今晚加餐」  ✅
5. 索引自动重建：count=17、schema_version=2                   ✅
```

修复前同一场景第 3 步只会返回 0 条（读空索引），第 4 步不会命中。

### 2.4 回归断言

`scripts/test_api_contract.py` 新增一条：`slang_entries` 的 term 集合必须与 rules 表中生效 slang 规则**逐项一致**，
否则说明又退回去读索引内存了。已纳入 `bash scripts/test_all.sh`。

---

## 3. 报告里的一条前提：CUDA 隔离

报告建议先确认 `CUDA_VISIBLE_DEVICES`，因为它决定 P1-1 是理论隐患还是随时可能触发。

实测结果：**已配置**。

```
systemctl cat wscf-api → Environment=CUDA_VISIBLE_DEVICES=
/proc/<api pid>/environ → CUDA_VISIBLE_DEVICES=
```

即 bge-m3 不会去抢 5060 的显存，报告担心的「与 vLLM 抢显存导致加载失败」这条触发路径不成立。
但**其他触发条件仍存在**（权重损坏、`.incomplete`、目录被改名、OOM 等），所以修复依然必要。

---

## 4. 关于 P2-3（鉴权口径）——需要仓库主人决定

当前事实：只有 `/v1/rules` 做了回环校验；`/v1/events`、`/v1/ingest`、`/v1/staff`、`/v1/devices/register`、
`/v1/push/{id}/ack`、`/v1/clues/{id}/review` 局域网可调。

这是**有意为之**：边缘盒与手机客户端在局域网内，必须能调这些接口；不能一刀切收紧。
风险与补救已写入 `docs/api-contract.md` §A.5，并列了正式版要补的四项（终端 token、人员口令、TLS、来源审计）。

若要现在就统一收紧，建议方案：给手机/边缘发放设备 token，写接口校验 token（WS 已经在用 token）。
这属于新增身份体系，工作量约 1–2 天，需你确认后再做。

---

## 5. 对报告本身的评价

质量很高，值得记录几点：

1. **性质标注**（已核实 / 推导）非常专业，避免了把推断当事实。
2. **民警视角**那段（他会看到什么、看不到什么）比单纯讲代码更有说服力。
3. **P1-1 的链条拆成四环**，每一环都能单独复核——这是我漏掉的核心原因：我只想到「内置词条要暴露」，
   没想到「暴露的那份数据本身不可靠」。
4. 唯一需要修正的判断：ADR-0003 已在 09:5x 的提交里标了「部分被取代」，报告审查的是之前的快照。

---

## 6. 本次改动清单

| 文件 | 改动 |
|---|---|
| `app/main.py` | `slang_entries` 改 rules 表权威；启动预置；`index_rebuilt` 回传；修装饰器错位 |
| `app/adapters/vector.py` | 新增 `prime()`：用 rules 表词条作为索引重建来源 |
| `app/config.py` | `ServerConfig.allow_remote_rules` + `WSCF_ALLOW_REMOTE_RULES` |
| `app/console.py` | 索引重建失败时黄色警告，不再假装成功 |
| `scripts/audio_diagnose.py` | **重写**：复用生产 PANNs 引擎，口径与线上一致 |
| `scripts/audio_detect_test.py` | PANNs 检查（含 `model.onnx.data`）、词表下限 200、WARN 状态 |
| `scripts/test_api_contract.py` | 新增 `slang_entries` 与 rules 表一致性回归断言 |
| `scripts/verify_slang_patch.py` | docstring 用法修正 |
| `docs/api-contract.md` | 新增 §A.5 写接口权限模型 |
| `docs/adr/0003` | 决策表与理由内联标注被取代 |
| `docs/edge-deployment.md` / `tech-stack.md` / `architecture.md` / `deployment.md` / `test-plan` | CED/YAMNet → PANNs |
| `docs/slang-library.md` | 权威来源说明（两轮修复）+ 索引失败行为 |

验证：`bash scripts/test_all.sh` → 通过 3 / 失败 0 / 跳过 1。
