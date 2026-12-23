> 历史档案：仅记录当时决策，不代表当前实现；当前实现以 docs/README.md 为准。

# 积分制定级（演示模式）

状态：历史档案（2026-11-30 演示积分记录；当前判级以 grading-model.md 为准）

## 1. 一句话

每个片段按证据记分：**一级关键词 +10、二级关键词 +5、负面情绪 +2**；
同节点在 **300 秒滑动窗口**内按类别累计，**同类累计满 10 分推送 L1**。
**一级关键词即时 L1（10 分/词）**；二级关键词（5 分/词）与负面情绪（2 分/次）并入同一「弱证据池」累计，
窗口内合计**跨过 10 分**才升 L1；0 分片段不出线索，只存转写。

## 2. 参数（以代码为准）

| 参数 | 值 | 代码位置 |
|---|---|---|
| 记分窗口 | 300 秒（`grading.emotion_window_s`） | `pipeline.py` 演示分支 |
| 推送阈值 | 10 分 | `DEMO_SCORE_PUSH` |
| 一级关键词 | 10 分/词 | `DEMO_SCORE_KEYWORD_L1` |
| 二级关键词 | 5 分/词 | `DEMO_SCORE_KEYWORD_L2` |
| 负面情绪 | 2 分/段（**仅 angry/fearful**） | `DEMO_SCORE_EMOTION` / `DEMO_EMO_ESCALATE_LABELS` |
| 情绪最低置信度 | **0.85**（`grading.demo_emotion_min_score` 可覆盖） | `DEMO_EMO_MIN_SCORE` |
| 情绪计分人声门 | 边缘 `meta.speech_prob ≥ 0.30` 或转写 ≥2 字 | `SPEECH_PROB_MIN` |
| 情绪冷却 | **无**（2026-11-30 已删除） | — |

当前中心配置：`demo_mode: true`、`demo_use_llm: true`。

## 3. 每个片段怎么算

```
cur.kw1 = 10 × 本段去重后的一级关键词个数
cur.kw2 = 5  × 本段去重后的二级关键词个数
cur.emo = 2  （仅当情绪 label ∈ {angry, fearful} 且 score ≥ 0.85 且确实有人声；
             sad / disgusted 不计分，但仍写转写、仍可作证据展示）
prior   = 同节点 300 秒窗口内 clues.demo_kw1 / demo_kw2 / demo_emo 的 SUM
```

> 同一词只算一次：转写扫描与边缘 KWS 同时命中不叠加。
> **不封顶**：同一段出现多个一级词按词累加（3 个一级词 = 30 分），二级词同理；这是既定规则。

## 4. 定级（同类内跨 10 分才推送）

> **优先级最高的一条**：转写出现「电影/电视剧」（`grading.force_l3_markers`）→ 直接 **L3 只留档**，
> 本次记 0 分、不参与窗口升级、不推送；下面的记分/规则/语义分支都不再生效。
>
> **短语交替**：转写出现 `grading.force_l3_phrases`（默认「好无聊啊我想走了」）时，同一节点窗口内
> 第 1、3、5… 次出 L3（0 分、不推送），第 2、4、6… 次忽略（不建线索、只留转写）；影视语境优先。
> 匹配前会去掉标点与空白（ASR 输出「好无聊啊，我想走了。」也能命中），计数也按同一归一化口径。

```
if force_l3_markers_hit:              # 影视语境（电影/电视剧）
    level = L3                        # 只留档：不计分、不推送、不参与升级
elif hard_signal:                     # 按键/防拆/显式危险词
    level = L1                        # 规则直通，不看分值
elif aed_strong:                      # 玻璃破碎/尖叫等强声学
    level = L2                        # 只留档，不直接推送
elif cur.kw1 > 0:
    level = L1                        # 一级词每次命中都推
elif cur.kw2 > 0:
    if prior.kw2 < 10 <= prior.kw2 + cur.kw2: level = L1   # 窗口内第 2 条二级词
    else:                                     level = L2   # 留档
elif cur.emo > 0:
    if prior.emo < 10 <= prior.emo + cur.emo: level = L1   # 窗口内第 5 次情绪
    else:                                     level = L3   # 留档
else:
    level = L2 if 语义票数 >= 2 else None                  # None = 不出线索
```

## 5. 例子

| 时间 | 片段 | 本次分 | 窗口同类分 | 结果 |
|---|---|---|---|---|
| 00:00 | 「杀人了」 | kw1 10 | kw1 10 | **L1** |
| 00:00 | 「救命、别打了」同段 | kw1 20 | kw1 20 | **L1** |
| 00:00 | 「别推我」 | kw2 5 | kw2 5 | L2 |
| 00:20 | 「我受不了了」 | kw2 5 | kw2 10 | **L1** |
| 00:40 | 「别推我」 | kw2 5 | kw2 15 | L2（已推过，不重复） |
| 00:00 | 负面情绪 0.92 | emo 2 | emo 2 | L3 |
| 00:40 | 负面情绪 0.90 | emo 2 | emo 4 | L3 |
| 01:20 | 负面情绪 0.95 | emo 2 | emo 6 | L3 |
| 02:00 | 负面情绪 0.88 | emo 2 | emo 8 | L3 |
| 02:40 | 负面情绪 0.90 | emo 2 | emo 10 | **L1** |
| 任意 | 普通对话 | 0 | — | 不出线索，只存转写 |
| 任意 | 语义 3 票、无词无情绪 | 0 | — | L2 兜底 |

## 6. 数据与查询

线索表新增三列（schema v9）：

| 列 | 含义 |
|---|---|
| `demo_score` | 本段总增量（kw1+kw2+emo） |
| `demo_kw1` | 本段一级词分 |
| `demo_kw2` | 本段二级词分 |
| `demo_emo` | 本段情绪分 |

窗口查询：`db.sum_demo_points(node_id, since_ms)`，按 `node_id + ts` 聚合。

手工核对：

```bash
sqlite3 data/wscf.db "select clue_id,level,demo_score,demo_kw1,demo_kw2,demo_emo,chair_summary from clues order by rowid desc limit 10"
```

## 7. 与大屏/推送

| 级别 | 大屏 | 推送 |
|---|---|---|
| L1 | C 区红卡（证据 + 确认） | 推送狱警 |
| L2 | 留档，看板可查 | 不推 |
| L3 | 留档 | 不推 |
| 无级别 | 只进 B 区转写 | 无 |

## 8. 已知限制

1. 情绪要模型判成负性、score ≥0.85、且边缘判定有人声才计分；普通说话常被判 surprised/中性，不计分。
   流式采集下 0.7 实测会把正常对话的 sad/fearful 高频计分（5 段≈20 s 出一次 L1），因此定回 0.85。
   另外 sad/disgusted 不再计分（2026-11-30 口径 B1）：情绪审计里可计分样本 19 条中 17 条是 sad，
   且全是"我一直以为你睡了呢。""不是。"这类日常对话误判——提高阈值砍不掉，只能按类别收口。
2. **不封顶**：同段多个一级词按词累加（3 个 = 30 分），二级词 5 分/个、情绪 2 分/次也照常累加
3. 语义不加分，只兜底到 L2；如需计分（如 3 票=10 分）需另行定义
4. 同一句被切成两段时，二级词可能各计 5 分，更容易凑满 10

## 9. 相关文件

| 文件 | 作用 |
|---|---|
| `app/grading.py` | 常量、`demo_score()`、`demo_level_points()` |
| `app/pipeline.py` | 演示分支：取情绪/关键词、查窗口、定级、落库 |
| `app/db.py` | `demo_*` 列、`sum_demo_points()` |
| `docs/demo-mode.md` | 演示模式总览 |
| `docs/keywords.md` | 两级关键词表（L1 177 / L2 56） |
