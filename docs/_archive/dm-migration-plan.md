> 历史档案：仅记录当时决策，不代表当前实现；当前实现以 docs/README.md 为准。

# 达梦（DM8）迁移实测与计划

状态：**可行性已验证（本地 DM8 实例），未上生产** | 日期：2026-12-04 | 责任人：研发组
前置结论：**能做，难度"高但可控"**；代码改造 4~6 周（1 人），含数据迁移与回归 6~8 周。
相关：[data-model.md](../data-model.md) · [portal-api.md](../portal-api.md) · [portal.md](../portal.md)

## 1. 实测环境

| 项 | 值 |
|---|---|
| DM 版本 | DM8 **8.1.2.128**（Docker 镜像 xuxuclassmate/dameng，压缩后 155MB） |
| 驱动 | **dmPython 2.5.22**（PyPI 清华源，cp310/cp311/cp312 都有 manylinux wheel） |
| 参数风格 | **qmark（问号）** —— 与现有 SQLite 层一致，与 portal 的 psycopg %s 不一致 |
| 部署形态 | Docker 容器 + 数据卷（/opt/dmdbms/data），端口 5236 |
| 初始化参数 | UNICODE_FLAG=1（必须，否则中文乱码）、CASE_SENSITIVE=1、PAGE_SIZE=8 |
| 建库验证 | scripts/dm/schema_dm.sql **21/21 条 DDL 全部成功**，11 张表建成 |

## 2. 兼容性实测矩阵（DM8 + dmPython）

| 用法 | 现在（PG / SQLite） | 达梦 | 结论 |
|---|---|---|---|
| 参数占位符 | %s（psycopg） | 问号 qmark | **必须改**：portal 341 处 |
| 自增主键 | BIGSERIAL / AUTOINCREMENT | BIGINT IDENTITY(1,1) | 改 DDL 即可 |
| 取刚插入 ID | PG RETURNING（未用）/ SQLite lastrowid | SELECT @@IDENTITY | 已实测可用 |
| UPSERT 去重 | ON CONFLICT DO NOTHING | 捕获 -6602 唯一冲突，或 MERGE | 已实测两种都行 |
| UPSERT 更新 | ON CONFLICT DO UPDATE | MERGE INTO ... WHEN MATCHED | 已实测可用 |
| JSON 列 | JSONB（PG 解析成 dict） | CLOB 存 JSON 文本 + JSON_VALUE() | 改列类型 + 应用层 json.loads（11 处） |
| 布尔 | BOOLEAN | **无 BOOLEAN 类型** → BIT，驱动返回 0/1 | 改 DDL + 少量取值判断 |
| 部分唯一索引 | WHERE deleted_at IS NULL | **不支持** | 用 CASE WHEN deleted_at IS NULL THEN col ELSE NULL END 表达式唯一索引（**已实测等价**：活跃重复被拒、软删后可重登） |
| 函数索引 | lower(col) | 支持 | 可直接用 |
| DESC 索引 | 支持 | 支持 | 直接迁移 |
| 分页 | LIMIT/OFFSET | 支持，也支持 OFFSET..FETCH | 不改 |
| CTE | WITH | 支持普通 CTE；**WITH RECURSIVE 不支持** | 当前代码未用递归 CTE |
| 窗口函数 | 支持 | 支持 | 不改 |
| 时间 | now() / EXTRACT(EPOCH...) | SYSDATE / CURRENT_TIMESTAMP 支持；毫秒时间戳仍由应用生成 | 默认值需改 |
| ALTER TABLE ADD COLUMN IF NOT EXISTS | PG 支持 | **不支持 IF NOT EXISTS** | 迁移脚本改成"查系统表再 ALTER" |
| CREATE TABLE / INDEX IF NOT EXISTS | 支持 | 都支持 | 不改 |
| CLOB 查询 | — | LIKE / LENGTH / JSON_VALUE 均可用 | 可用 |
| 事务/回滚 | 支持 | 支持（已实测） | 不改 |
| executemany | 支持 | 支持 | 不改 |
| 连接池 | psycopg_pool | **无官方池** | 需自建轻量池或换 SQLAlchemy（1 天） |

## 3. 迁移面统计（决定工时的硬数字）

| 层 | 现状 | 要改的东西 | 量 |
|---|---|---|---|
| portal（PostgreSQL） | app/portal/* 约 7300 行 | 占位符 %s | **341 处** |
| | | ON CONFLICT | 7 处 |
| | | JSONB / Jsonb() | 11 处 |
| | | BIGSERIAL | 2 处 |
| | | now() / 双冒号转换 | 23 处 |
| | | psycopg 引用文件 | 10 个 |
| | | 表 | 11 张 |
| 流水线（SQLite） | app/db.py 约 1500 行 | PRAGMA（user_version/table_info 等） | 7 类 |
| | | AUTOINCREMENT | 5 处 |
| | | INSERT OR IGNORE/REPLACE | 7 处 |
| | | rowid（ingest） | 11 处 |
| | | 表 | 15 张 |

## 4. 推荐架构（先定这个，能省约 1/3 工作量）

现在：流水线 SQLite --(portal-ingest 832 行增量同步)--> PostgreSQL

换达梦后有两条路：

| 方案 | 做法 | 工时 | 评价 |
|---|---|---|---|
| **A. 合并成单库（推荐）** | 流水线与 portal 共用一个达梦库，删掉 portal-ingest | **省约 1 周**，少一套一致性风险 | 需确认"达梦能扛两边写入"（SQLite 单写 → 达梦并发写，反而是升级） |
| B. 保留两库 | SQLite 继续做流水线，只换 portal 库 | 不改 ingest | 国产化只完成一半，且 ingest 仍要连 SQLite |

> 若达梦作为验收硬指标，走 A；若只是"管理库国产化"，走 B（2~3 周即可）。

## 5. 分阶段任务与工时

| 阶段 | 内容 | 工时 |
|---|---|---|
| P1 环境 | 达梦实例（Docker/数据卷）+ dmPython + 备份策略 + 授权文件 | 0.5~1 天 |
| P2 DDL | schema_dm.sql（已完成）→ 加表达式唯一索引、去掉 IF NOT EXISTS | 0.5 天（基础已完成） |
| P3 连接层 | db 抽象：占位符转换、字典行、JSON 解析、布尔归一、连接池 | 2~3 天 |
| P4 portal SQL | 341 处占位符（脚本批量 + 人工复核）、7 处 upsert、11 处 JSON | 5~8 天 |
| P5 流水线 SQL | PRAGMA→系统表、AUTOINCREMENT、INSERT OR REPLACE、rowid | 5~8 天 |
| P6 数据迁移 | SQLite 678MB → 达梦；PG 11 表 → 达梦；校验行数/抽样比对 | 3~5 天 |
| P7 回归 | portal API + 大屏 + 流水线判级 + 推送 全链路 | 5~8 天 |
| P8 压测/上线 | 并发、慢查询、备份恢复、切换演练 | 3~5 天 |
| **合计（方案 A）** | | **4~6 周** |
| **合计（方案 B：只换 portal）** | | **2~3 周** |

## 6. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 341 处占位符/upsert 改错 | 运行期报错 | 批量脚本 + 单测覆盖 + 全链路回归 |
| JSONB 改 CLOB 后应用层解析遗漏 | 大屏/证据字段为空 | 在 common.message_item 等入口统一 json.loads，加断言 |
| dmPython 无连接池 / 线程安全未知 | portal 并发下连接耗尽或串行 | 自建池（queue + 健康检查），或引入 SQLAlchemy + dm 方言 |
| 部分唯一索引改表达式索引 | 软删重登语义变 | 已实测等价；补一条"软删后重登"回归用例 |
| 达梦授权 | 试用期/连接数限制 | 提前确认授权文件与版本 |
| 达梦在 Ubuntu 22.04 原生支持 | 装不上 | **用 Docker 部署**（已验证，绕开 OS 兼容） |
| 数据迁移丢行 | 台账不一致 | 迁移脚本带行数校验 + 抽样比对 |

## 7. 部署状态（2026-12-04 20:13 已完成）

达梦实例已部署在边缘盒 **uw（192.168.1.164:5236）**：

| 项 | 值 |
|---|---|
| 形态 | Docker 容器 dm8（--restart unless-stopped）+ 数据卷 /home/uw/dmdata |
| 版本 | DM8 8.1.2.128（镜像 155MB，已从本机经 scp/docker load 落地） |
| 初始化 | UNICODE_FLAG=1、CASE_SENSITIVE=1、PAGE_SIZE=8 |
| 账号 | SYSDBA（密码见运维记录，不在文档落库） |
| schema | **11 张表 + 10 个索引全部建成**（21/21 DDL 成功） |
| 实测 | 从开发机远程执行端到端脚本：建监区/犯人/设备、写含 JSON 情绪详情的消息、大屏口径联查、分页、软删后重登 —— **12 项通过**；唯一冲突按预期报 -6602（代码侧捕获即等效 ON CONFLICT DO NOTHING） |

> 安全提醒：uw 的 Docker daemon 监听 0.0.0.0:2375（无 TLS），达梦 5236 也对 LAN 开放；上线前应改成 unix socket / 防火墙只放行中心机。

**下一步**：P3 连接层 → P4 portal SQL 改造（2~3 周）；或先定方案 A（合并单库）再动手。

## 8. 验收标准

1. portal 全部接口在达梦上跑通（含设备基准线、大屏、消息分页）；
2. 流水线判级结果与现网一致（同批音频 A/B 对比）；
3. 软删后重登、重复唯一键、JSON 字段回读 3 类用例通过；
4. 数据迁移行数与抽样一致；
5. 中心机重启后 portal/ingest 自动恢复。
