# 黑话词库维护页（8501 黑话注入）

状态：已上线（2026-12-08 按当前代码核对）｜版本：2.0｜责任人：研发组

黑话在当前系统里**只做证据链注释、0 分、不参与判级**。维护入口是 8501 后台的「黑话注入」页，语料文件是 `config/slang_terms.json`。

相关：[grading-model.md](grading-model.md) · [portal-api.md](portal-api.md) · [keywords.md](keywords.md)

## 1. 位置与入口

- 8501 管理后台 → 左侧「黑话注入」（路由 `/slang`），需登录；写操作仅 `root` 角色。
- 语料文件：`config/slang_terms.json`（当前 4 条样例：回家、月饼、查房、老地方）。
- 流水线按文件 **mtime 热加载**，保存后无需重启 `wscf-api`。

## 2. 可录入字段

| 字段 | 必填 | 说明 |
|---|---|---|
| 黑话词 / 暗语 | ✓ | 例如「开饭」，最长 64 字 |
| 含义 | ✓ | 这个词在监区里实际指什么 |
| 分类 / 风险方向 | | `escape` / `contraband` / `lookout` / `meeting` / `violence` / `suicide` / `other` |
| 别名 / ASR 变体 | | 字符串数组，匹配时与 term 同口径归一 |
| 匹配方式 | | `substring`（默认）/ `exact`，大小写是否敏感 |
| 条件（conditions） | | `months` / `festivals` / `time_windows` / `rooms` / `required_context` / `exclude_context` |
| 说明 / 来源 | | 自由文本，仅展示 |

## 3. 条件语义（只决定是否显示注释）

- `months` / `festivals` / `time_windows` / `rooms`：任一显式条件不满足 → 不命中；
- `festivals` 支持节日当天 + `offset_days` 窗口（如 `[-10, 20]`）；
- `time_windows` 支持跨午夜（`21:00-06:00`），按 Asia/Shanghai 与**事件自带时间**判断；
- `required_context`：近文或当前句至少出现 1 个；`exclude_context`：出现任一即不命中；
- 条件只影响该条黑话**是否命中并显示注释**，**不影响分数与等级**（`WEIGHTS["slang"]=0`）。

> 时间/季节不参与判级：即使黑话条件按节日/时段命中，也只生成注释，不改变线索等级。

## 4. 接口与写保护

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/api/rules/slang` | 需登录 | 读语料；文件异常时降级返回 `warnings` |
| POST | `/api/rules/slang` | 仅 root | 新增条目，原子写 + 写前备份 `config/slang_terms.json.bak` + `audit_log` |
| PUT | `/api/rules/slang/{term_id}` | 仅 root | 修改条目 |
| DELETE | `/api/rules/slang/{term_id}` | 仅 root | 删除条目 |

- 写操作单进程串行（写锁），避免并发互相覆盖；
- 语料不可解析时拒绝写入（`E_CORPUS_INVALID`），避免把坏文件覆盖成空语料；
- 条目按 `term`（去空白 + casefold）去重。

## 5. 黑话在链路里的作用

| 位置 | 用途 |
|---|---|
| 中心慢路径 | 命中后写入证据链「疑似黑话」注释；不作为慢路径候选触发条件 |
| 评分 | 0 分，不改变等级 |
| 边缘 KWS | `config/keywords.zh.txt` 里有 15 条黑话探针（开饭/老地方/上山…），只负责让边缘放行到中心，不计分 |

## 6. 已知限制

| 项 | 说明 |
|---|---|
| 语料规模 | 当前 `config/slang_terms.json` 仅 4 条样例，覆盖有限；新暗语需人工回流 |
| 只注释不定级 | 黑话不能单独抬升等级；须有语义/声学等其它证据产生线索时才展示 |
| 条件误配 | 条件过宽会导致正常语境也显示注释；条件只是注释开关，不会造成误报升级 |
| 写权限 | 仅 root 可写；局域网其它 IP 不直接写中心 API，改走 portal 登录 |

## 7. 相关代码

| 文件 | 作用 |
|---|---|
| `app/slang_matcher.py` | 语料加载、ASR 归一、条件匹配（只回答是否命中，不定级） |
| `app/pipeline.py` | 慢路径 `_ctx_match_slang` 调用与证据链注释 |
| `app/portal/api/rules.py` | `/api/rules/slang` 读写、原子写、备份、审计 |
| `web/apps/admin/src/pages/SlangInjectPage.tsx` | 8501 黑话注入页 |
