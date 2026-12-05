# scripts/dm —— 达梦迁移工具

| 文件 | 用途 |
|---|---|
| schema_dm.sql | portal 11 张表的达梦版 DDL（TEXT→VARCHAR/CLOB、BIGSERIAL→IDENTITY、JSONB→CLOB、BOOLEAN→BIT） |
| apply_schema.py | 应用 schema_dm.sql 并打印建成表清单（开发/验证用，会先 DROP 同名表） |
| dm_probe2.py | 方言兼容矩阵探针（占位符/upsert/JSON/布尔/分页/事务…） |
| risk_probe.py | 风险点专项：部分索引、函数索引、DESC、CLOB 查询、唯一冲突码 |
| partial_index_probe.py | 验证「部分唯一索引」用表达式索引模拟的等价性 |

环境变量：DM_HOST / DM_PORT / DM_USER / DM_PWD（默认 127.0.0.1:5236 SYSDBA/SYSDBA001）。

安装驱动：

    python3 -m pip install dmPython -i https://pypi.tuna.tsinghua.edu.cn/simple

应用 schema：

    DM_HOST=192.168.1.164 python3 scripts/dm/apply_schema.py
