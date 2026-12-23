"""离线单测：监室/层级树/犯人 cell/狱警脱敏/声线基准接口（2026-12-07 契约 §A/§B）。

不依赖真实 PostgreSQL / 边缘盒：用 FakeDB 记录 SQL/参数并按预置结果返回；
边缘 /record 与基线文件用 mock 桩。覆盖：
- schema.sql 与 app/portal/db.py 的 cell 迁移 DDL、确定性 cell_id、幂等回填；
- /api/cells CRUD（软删 / 有犯人 409 E_CELL_NOT_EMPTY / 重名 409 / 监区校验）；
- /api/tree 三级树组装；
- /api/inmates area_id/cell_id 过滤与 cell_id 写入（area_id 由 cell 推导）；
- /api/staff 脱敏（root 全量 masked=false，其他角色 张*/900***/138****1234 + masked=true）；
- /api/devices/{id}/baseline-info 与 /record-baseline（WAV 封装、错误码、建基线落盘参数）；
- /api/models/status 语义保持（路由仍在）。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_portal_cells.py

退出码：0 全部通过；1 有断言失败。
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免鉴权依赖在 ~/.config 下生成密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-portal-cells-test-secret")

from app.portal import db as portal_db  # noqa: E402
from app.portal.api import common, devices, inmates, screen, tree  # noqa: E402
from app.portal.api import staff as staff_api  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


# ---------- 测试桩 ----------


class FakeDB:
    """最小 db 桩：按调用顺序弹出预置结果，并记录 SQL/参数。"""

    def __init__(self, rows=None, ones=None, exec_results=None):
        self._rows = list(rows or [])
        self._ones = list(ones or [])
        self._exec = list(exec_results or [])
        self.calls = []  # [(kind, sql, params)]

    def fetch_all(self, sql, params=None):
        self.calls.append(("fetch_all", sql, params))
        return self._rows.pop(0) if self._rows else []

    def fetch_one(self, sql, params=None):
        self.calls.append(("fetch_one", sql, params))
        return self._ones.pop(0) if self._ones else None

    def execute(self, sql, params=None):
        self.calls.append(("execute", sql, params))
        return self._exec.pop(0) if self._exec else 1

    def calls_of(self, kind):
        return [call for call in self.calls if call[0] == kind]

    def sqls_of(self, kind=None):
        return [call[1] for call in self.calls if kind is None or call[0] == kind]


def check(label, ok, detail=""):
    """打印一条断言结果并返回是否通过。"""
    if ok:
        print("[PASS] %s" % label)
        return 0
    print("[FAIL] %s%s" % (label, ("：" + str(detail)) if detail else ""))
    return 1


def expect_portal_error(fn):
    """执行 fn，返回捕获到的 PortalError；未抛异常返回 None。"""
    try:
        fn()
    except PortalError as exc:
        return exc
    return None


def portal_request(db, config=None):
    """最小 Request 桩：common.get_db/get_config 只依赖 app.state.portal。"""
    portal = SimpleNamespace(
        db=db,
        config=config or SimpleNamespace(edge_api="http://127.0.0.1:8765"),
        auth=None,
    )
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(portal=portal)))


def cell_row(**overrides):
    row = {
        "cell_id": "C-001",
        "area_id": "A-01",
        "area_code": "JQ-01",
        "area_name": "一监区",
        "name": "07监室",
        "capacity": 12,
        "status": "normal",
        "inmate_count": 2,
        "created_at": 1796000000000,
    }
    row.update(overrides)
    return row


def staff_row(**overrides):
    row = {
        "staff_id": "S-001",
        "police_no": "900101",
        "name": "王五",
        "gender": "男",
        "rank": "一级警司",
        "role": "教导员",
        "phone": "13800000101",
        "status": "on_duty",
        "joined_at": 1700000000000,
    }
    row.update(overrides)
    return row


def inmate_row(**overrides):
    row = {
        "inmate_id": "P-001",
        "inmate_no": "2024001",
        "name": "张某某",
        "gender": "男",
        "birth_date": None,
        "area_id": "A-01",
        "area_name": "一监区",
        "area_code": "JQ-01",
        "room": "07监室",
        "cell_id": "C-001",
        "cell_name": "07监室",
        "bed": "01床",
        "crime": "盗窃罪",
        "sentence_start": None,
        "sentence_end": None,
        "risk_level": "medium",
        "status": "in_custody",
    }
    row.update(overrides)
    return row


def device_row(**overrides):
    row = {
        "device_id": "DV-001",
        "device_sn": "XIAO-S3-001",
        "name": "07监室-01床 拾音终端",
        "type": "microphone",
        "model": "XIAO ESP32S3 Sense",
        "node_id": "cell-07-bed-01",
        "ip_address": "192.168.1.101",
        "location": "07监室-01床",
        "status": "online",
        "last_seen_at": 1796000000000,
        "area_id": "A-01",
        "inmate_id": "P-001",
        "inmate_no": "2024001",
        "inmate_name": "张某某",
        "area_name": "一监区",
    }
    row.update(overrides)
    return row


# ---------- 1. schema / 迁移 DDL ----------


def test_schema_and_migration_ddl():
    failures = 0
    schema = (ROOT / "app" / "portal" / "sql" / "schema.sql").read_text(encoding="utf-8")
    failures += check(
        "schema.sql 含 cell 建表 / inmate.cell_id 补列 / 唯一索引",
        "CREATE TABLE IF NOT EXISTS cell" in schema
        and "ALTER TABLE inmate ADD COLUMN IF NOT EXISTS cell_id" in schema
        and "uq_cell_area_name_active" in schema
        and "CREATE INDEX IF NOT EXISTS idx_inmate_cell" in schema,
    )
    ddl_text = "\n".join(portal_db.CELL_SCHEMA_DDL)
    failures += check(
        "db.py 启动迁移 DDL 与 schema.sql 一致（建表/补列/索引）",
        "CREATE TABLE IF NOT EXISTS cell" in ddl_text
        and "ADD COLUMN IF NOT EXISTS cell_id" in ddl_text
        and "uq_cell_area_name_active" in ddl_text
        and len(portal_db.CELL_SCHEMA_DDL) == 5,
        portal_db.CELL_SCHEMA_DDL,
    )
    device_ddl = "\n".join(portal_db.DEVICE_BINDING_SCHEMA_DDL)
    device_schema = (ROOT / "app" / "portal" / "sql" / "schema.sql").read_text(encoding="utf-8")
    failures += check(
        "v6 设备绑定迁移：device.cell_id + node_id 未删除内唯一索引",
        "device.cell_id" in device_schema
        and "ALTER TABLE device ADD COLUMN IF NOT EXISTS cell_id" in device_schema
        and "uq_device_node_active" in device_schema
        and "ADD COLUMN IF NOT EXISTS cell_id" in device_ddl
        and "uq_device_node_active" in device_ddl
        and len(portal_db.DEVICE_BINDING_SCHEMA_DDL) == 3,
        portal_db.DEVICE_BINDING_SCHEMA_DDL,
    )
    first = portal_db.migration_cell_id("A-01", "07监室")
    failures += check(
        "迁移 cell_id 确定性且不与 C-001 序号冲突",
        first == portal_db.migration_cell_id("A-01", "07监室")
        and first != portal_db.migration_cell_id("A-01", "03监室")
        and first.startswith(portal_db.CELL_MIGRATION_ID_PREFIX)
        and not __import__("re").match(r"^C-\d+$", first),
        first,
    )
    return failures


# ---------- 2. 迁移回填 ----------


def test_backfill_cells_links_existing():
    failures = 0
    # (area_id, room) 两间；03监室已有 cell；07监室已有同名但被软删的 cell
    db = FakeDB(
        rows=[
            [
                {"area_id": "A-01", "room": "07监室"},
                {"area_id": "A-01", "room": "03监室"},
            ],
            [
                {"cell_id": "C-Maaaaaaaa", "name": "03监室", "deleted_at": None},
                {"cell_id": "C-Mbbbbbbbb", "name": "07监室", "deleted_at": 123},
            ],
        ],
        # 8 条 DDL（5 cell + 3 device 绑定）+ 恢复(1) + 回填 07监室(2) + 回填 03监室(1)
        exec_results=[1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 1],
    )
    stats = portal_db.ensure_cell_schema(db)
    inserts = [call for call in db.calls_of("execute") if "INSERT INTO cell" in call[1]]
    restores = [call for call in db.calls_of("execute") if "UPDATE cell SET deleted_at = NULL" in call[1]]
    links = [call for call in db.calls_of("execute") if "UPDATE inmate SET cell_id" in call[1]]
    failures += check(
        "迁移：已存在同名监室不重复建，软删的同名监室被恢复",
        len(inserts) == 0
        and len(restores) == 1
        and restores[0][2] == ("C-Mbbbbbbbb",)
        and stats["cells_created"] == 0
        and stats["cells_restored"] == 1,
        (stats, restores),
    )
    failures += check(
        "迁移：按 (area_id, room) 回填 cell_id 且保留 area/room 条件",
        len(links) == 2
        and links[0][2] == ("C-Mbbbbbbbb", "A-01", "07监室")
        and links[1][2] == ("C-Maaaaaaaa", "A-01", "03监室")
        and "cell_id IS NULL" in links[0][1]
        and stats["inmates_linked"] == 3,
        (links, stats),
    )
    return failures


def test_backfill_cells_creates_missing():
    failures = 0
    db = FakeDB(
        rows=[
            [{"area_id": "A-02", "room": "03监室"}],
            [],  # 该监区暂无 cell
        ],
        # 8 条 DDL + 新建监室(1) + 回填犯人(1)
        exec_results=[1, 1, 1, 1, 1, 1, 1, 1, 1, 1],
    )
    stats = portal_db.ensure_cell_schema(db, backfill=True)
    inserts = [call for call in db.calls_of("execute") if "INSERT INTO cell" in call[1]]
    expected_id = portal_db.migration_cell_id("A-02", "03监室")
    failures += check(
        "迁移：缺失监室按确定 ID 新建 + ON CONFLICT 幂等",
        len(inserts) == 1
        and inserts[0][2] == (expected_id, "A-02", "03监室")
        and "ON CONFLICT (cell_id) DO NOTHING" in inserts[0][1]
        and stats["cells_created"] == 1
        and stats["inmates_linked"] == 1,
        (inserts, stats),
    )
    # 再跑一次（模拟重复启动）：无待回填犯人了 -> 只执行 DDL，不写 cell
    db2 = FakeDB(rows=[[]])
    stats2 = portal_db.ensure_cell_schema(db2)
    failures += check(
        "迁移幂等：无待回填数据时不建监室",
        stats2["cells_created"] == 0
        and not [call for call in db2.calls_of("execute") if "INSERT INTO cell" in call[1]],
        (stats2, db2.calls),
    )
    return failures


# ---------- 3. /api/cells 查询与 CRUD ----------


def test_cells_query_helpers():
    failures = 0
    db = FakeDB(rows=[[cell_row()]])
    items = common.list_cells(db, area_id="A-01")
    sql, params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += check(
        "list_cells：软删过滤 + area_id 参数 + 在押人数",
        len(items) == 1
        and items[0]["cell_id"] == "C-001"
        and items[0]["inmate_count"] == 2
        and items[0]["area_name"] == "一监区"
        and "c.deleted_at IS NULL" in sql
        and "c.area_id = %s" in sql
        and list(params) == ["A-01"]
        and "COUNT(*) FROM inmate" in common.CELL_SELECT,
        (items, sql, params),
    )
    db = FakeDB(rows=[[cell_row(cell_id="C-009", name="09监室")]])
    one = common.get_cell(db, "C-009")
    failures += check(
        "get_cell：按 cell_id 且过滤软删",
        one is not None
        and one["cell_id"] == "C-009"
        and "c.cell_id = %s" in db.calls_of("fetch_all")[0][1]
        and db.calls_of("fetch_all")[0][2] == ("C-009",),
        one,
    )
    return failures


def test_cells_crud_routes():
    failures = 0

    # 列表
    db = FakeDB(rows=[[cell_row()]])
    out = tree.list_cells(portal_request(db), area_id=None)
    failures += check(
        "GET /api/cells 返回 items/total",
        out["total"] == 1 and out["items"][0]["cell_id"] == "C-001",
        out,
    )

    # 新增：监区校验 -> 重名校验 -> 生成 C-003 -> 插入 -> 读回
    db = FakeDB(
        ones=[{"area_id": "A-01"}, None, {"max_seq": 2}],
        rows=[[cell_row(cell_id="C-003", name="新监室")]],
    )
    body = tree.CellCreatePayload(area_id="A-01", name="新监室", capacity=10)
    created = tree.create_cell(portal_request(db), body, user={"sub": "900001"})
    insert_calls = [call for call in db.calls_of("execute") if "INSERT INTO cell" in call[1]]
    audit_calls = [call for call in db.calls_of("execute") if "audit_log" in call[1]]
    failures += check(
        "POST /api/cells：生成 C-003、写 cell、写审计",
        created["cell_id"] == "C-003"
        and len(insert_calls) == 1
        and insert_calls[0][2] == ("C-003", "A-01", "新监室", 10, "normal")
        and len(audit_calls) == 1
        and audit_calls[0][2][2] == "cell.create",
        (created, insert_calls, audit_calls),
    )

    # 重名 409
    db = FakeDB(ones=[{"area_id": "A-01"}, {"cell_id": "C-001"}])
    err = expect_portal_error(
        lambda: tree.create_cell(
            portal_request(db),
            tree.CellCreatePayload(area_id="A-01", name="07监室"),
            user={"sub": "900001"},
        )
    )
    failures += check(
        "POST /api/cells 重名 -> 409 E_DUPLICATE",
        err is not None and err.code == "E_DUPLICATE" and err.status == 409,
        err,
    )

    # 监区不存在 400
    db = FakeDB(ones=[None])
    err = expect_portal_error(
        lambda: tree.create_cell(
            portal_request(db),
            tree.CellCreatePayload(area_id="A-404", name="09监室"),
            user={"sub": "900001"},
        )
    )
    failures += check(
        "POST /api/cells 监区不存在 -> 400 E_INVALID_PAYLOAD",
        err is not None and err.code == "E_INVALID_PAYLOAD" and err.status == 400,
        err,
    )

    # 编辑：改名 + 改容量
    db = FakeDB(
        rows=[[cell_row()], [cell_row(name="08监室", capacity=16)]],
        ones=[None],
    )
    updated = tree.update_cell(
        "C-001",
        portal_request(db),
        tree.CellUpdatePayload(name="08监室", capacity=16),
        user={"sub": "900001"},
    )
    update_calls = [call for call in db.calls_of("execute") if "UPDATE cell SET name" in call[1]]
    failures += check(
        "PUT /api/cells/{id}：改名/容量并读回",
        updated["name"] == "08监室"
        and updated["capacity"] == 16
        and len(update_calls) == 1
        and update_calls[0][2] == ("08监室", 16, "normal", "C-001"),
        (updated, update_calls),
    )

    # 有犯人不能删 -> 409
    db = FakeDB(rows=[[cell_row()]], ones=[{"inmates": 2}])
    err = expect_portal_error(
        lambda: tree.delete_cell("C-001", portal_request(db), user={"sub": "900001"})
    )
    failures += check(
        "DELETE /api/cells/{id} 有犯人 -> 409 E_CELL_NOT_EMPTY 且不软删",
        err is not None
        and err.code == "E_CELL_NOT_EMPTY"
        and err.status == 409
        and not [call for call in db.calls_of("execute") if "UPDATE cell SET deleted_at" in call[1]],
        (err, db.calls),
    )

    # 空监室软删
    db = FakeDB(rows=[[cell_row()]], ones=[{"inmates": 0}])
    out = tree.delete_cell("C-001", portal_request(db), user={"sub": "900001"})
    soft = [call for call in db.calls_of("execute") if "UPDATE cell SET deleted_at" in call[1]]
    failures += check(
        "DELETE /api/cells/{id} 空监室 -> 软删 + 审计",
        out.get("ok") is True
        and len(soft) == 1
        and isinstance(soft[0][2][0], int)
        and soft[0][2][1] == "C-001"
        and [call for call in db.calls_of("execute") if "cell.delete" in str(call[2])],
        (out, soft),
    )
    return failures


# ---------- 4. /api/tree ----------


def test_tree_build():
    failures = 0
    db = FakeDB(
        rows=[
            [{"area_id": "A-01", "code": "JQ-01", "name": "一监区"}],
            [
                {"cell_id": "C-001", "area_id": "A-01", "name": "07监室", "status": "normal"},
                {"cell_id": "C-002", "area_id": "A-01", "name": "09监室", "status": "maintenance"},
            ],
            [
                {
                    "inmate_id": "P-001",
                    "inmate_no": "2024001",
                    "name": "张某某",
                    "status": "in_custody",
                    "risk_level": "medium",
                    "cell_id": "C-001",
                },
                {
                    "inmate_id": "P-002",
                    "inmate_no": "2024002",
                    "name": "李某某",
                    "status": "in_custody",
                    "risk_level": "high",
                    "cell_id": None,
                },
            ],
        ]
    )
    result = tree.get_tree(portal_request(db))
    failures += check(
        "GET /api/tree：监区->监室->犯人 三级结构，空监室保留、未分配犯人不进树",
        len(result) == 1
        and result[0]["area_id"] == "A-01"
        and len(result[0]["cells"]) == 2
        and result[0]["cells"][0]["cell_id"] == "C-001"
        and result[0]["cells"][0]["inmates"][0]["inmate_id"] == "P-001"
        and result[0]["cells"][1]["inmates"] == []
        and result[0]["cells"][1]["status"] == "maintenance",
        result,
    )
    return failures


# ---------- 5. /api/inmates cell ----------


def test_inmate_cell_binding():
    failures = 0
    db = FakeDB(rows=[[inmate_row()], [], [], []])
    items = common.list_inmates(db, area_id="A-01", cell_id="C-001")
    sql, params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += check(
        "list_inmates：cell_id/area_id 过滤与 cell 字段返回",
        len(items) == 1
        and items[0]["cell_id"] == "C-001"
        and items[0]["cell_name"] == "07监室"
        and "i.cell_id = %s" in sql
        and "i.area_id = %s" in sql
        and "c.name AS cell_name" in common.INMATE_COLUMNS
        and ("A-01", "C-001") == tuple(params),
        (items, sql, params),
    )

    # POST/PUT：cell_id 存在时 area_id 由 cell 推导（忽略入参 area_id）
    db = FakeDB(ones=[{"cell_id": "C-001", "area_id": "A-01", "name": "07监室"}])
    fields = inmates._fields(
        db,
        inmates.InmatePayload(
            inmate_no="2024099", name="测试", cell_id="C-001", area_id="A-99"
        ),
    )
    failures += check(
        "inmate POST/PUT：cell_id 推导 area_id（覆盖入参 area_id）",
        fields["cell_id"] == "C-001"
        and fields["area_id"] == "A-01"
        and "deleted_at IS NULL" in db.calls_of("fetch_one")[0][1],
        fields,
    )

    db = FakeDB(ones=[None])
    err = expect_portal_error(
        lambda: inmates._fields(
            db, inmates.InmatePayload(inmate_no="2024098", name="测试", cell_id="C-404")
        )
    )
    failures += check(
        "inmate 写入：cell_id 不存在 -> 400 E_INVALID_PAYLOAD",
        err is not None and err.code == "E_INVALID_PAYLOAD",
        err,
    )
    return failures


# ---------- 6. staff 脱敏 ----------


def test_staff_masking():
    failures = 0
    items = [
        {
            "staff_id": "S-001",
            "police_no": "900101",
            "name": "王五",
            "phone": "13800000101",
        }
    ]
    masked = common.mask_staff_items(items, {"role": "leader"})
    failures += check(
        "脱敏规则：张*/900***/138****1234 + masked=true + police_id 兼容",
        masked[0]["name"] == "王*"
        and masked[0]["police_no"] == "900***"
        and masked[0]["police_id"] == "900***"
        and masked[0]["phone"] == "138****0101"
        and masked[0]["masked"] is True,
        masked,
    )
    full = common.mask_staff_items(items, {"role": "root"})
    failures += check(
        "root 全量返回 + masked=false",
        full[0]["name"] == "王五"
        and full[0]["police_no"] == "900101"
        and full[0]["phone"] == "13800000101"
        and full[0]["masked"] is False
        and full[0]["police_id"] == "900101",
        full,
    )

    # 列表：base 行 -> areas 行 -> counts 行
    def staff_db():
        return FakeDB(
            rows=[
                [staff_row()],
                [{"staff_id": "S-001", "area_id": "A-01", "code": "JQ-01", "name": "一监区"}],
                [{"staff_id": "S-001", "inmate_count": 2, "device_count": 2, "online_device_count": 1}],
            ]
        )

    masked_list = common.list_staff(staff_db(), user={"role": "officer"})
    root_list = common.list_staff(staff_db(), user={"role": "root"})
    failures += check(
        "list_staff：非 root 脱敏、root 全量（含监区/计数）",
        masked_list[0]["masked"] is True
        and masked_list[0]["name"] == "王*"
        and root_list[0]["masked"] is False
        and root_list[0]["name"] == "王五"
        and root_list[0]["areas"][0]["area_id"] == "A-01"
        and root_list[0]["inmate_count"] == 2,
        (masked_list, root_list),
    )

    db = staff_db()
    detail = common.get_staff(db, "S-001", user={"role": "leader"})
    failures += check(
        "get_staff：详情同样脱敏且带 masked",
        detail is not None
        and detail["masked"] is True
        and detail["phone"] == "138****0101"
        and "s.staff_id = ANY(%s)" in db.calls_of("fetch_all")[0][1],
        detail,
    )
    # staff.py 路由已把 user 传入（防止遗漏导致 root 被脱敏）
    source = (ROOT / "app" / "portal" / "api" / "staff.py").read_text(encoding="utf-8")
    failures += check(
        "staff.py：list_staff/get_staff 传入 user（root 全量生效）",
        "area_id=area_id, user=user" in source
        and "common.get_staff(db, staff_id, user=user)" in source,
    )
    return failures


# ---------- 6.1 大屏 area/cell 过滤（§F） ----------


def test_screen_area_cell_filter():
    failures = 0
    inmates = [
        {"inmate_id": "P-001", "area_id": "A-01", "cell_id": "C-001"},
        {"inmate_id": "P-002", "area_id": "A-01", "cell_id": "C-002"},
        {"inmate_id": "P-003", "area_id": "A-02", "cell_id": None},
    ]
    failures += check(
        "screen 过滤：area_id -> 该监区犯人集合",
        screen._screen_scope_ids(inmates, "A-01", None) == ["P-001", "P-002"],
        screen._screen_scope_ids(inmates, "A-01", None),
    )
    failures += check(
        "screen 过滤：cell_id -> 该监室犯人集合",
        screen._screen_scope_ids(inmates, None, "C-002") == ["P-002"],
        screen._screen_scope_ids(inmates, None, "C-002"),
    )
    failures += check(
        "screen 过滤：不传 area/cell -> None（保持原行为）",
        screen._screen_scope_ids(inmates, None, None) is None,
    )

    db = FakeDB(rows=[[]])
    screen._screen_messages(db, None, 60, ["P-001", "P-002"])
    sql, params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += check(
        "screen messages：area/cell 犯人集合 -> m.inmate_id = ANY(%s)",
        "m.inmate_id = ANY(%s)" in sql
        and params[0] == ["P-001", "P-002"]
        and params[-1] == 60,
        (sql, params),
    )

    db = FakeDB(rows=[[]])
    empty_messages = screen._screen_messages(db, None, 30, [])
    failures += check(
        "screen messages：空犯人集合 -> 直接返回空且不查库",
        empty_messages == [] and not db.calls_of("fetch_all"),
        (empty_messages, db.calls),
    )
    db = FakeDB(rows=[[]])
    screen._screen_messages(db, "P-001", 30, ["P-001", "P-002"])
    sql, params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += check(
        "screen messages：inmate_id + area/cell 同时给 -> 两个条件 AND",
        "m.inmate_id = %s" in sql
        and "m.inmate_id = ANY(%s)" in sql
        and params[0] == "P-001"
        and params[1] == ["P-001", "P-002"],
        (sql, params),
    )

    db = FakeDB(rows=[[]])
    stats = screen._screen_stats(db, [])
    failures += check(
        "screen stats：空犯人集合 -> 全 0 且不查库（避免 ANY(空数组)）",
        not db.calls_of("fetch_all")
        and stats == {"l1": 0, "l2": 0, "l3": 0, "total": 0},
        (db.calls, stats),
    )

    db = FakeDB(rows=[[]])
    stats = screen._screen_stats(db)
    failures += check(
        "screen stats：不带过滤 -> 原 SQL 不变（无 ANY）",
        "ANY" not in db.calls_of("fetch_all")[0][1] and stats["total"] == 0,
    )

    filtered = screen._filter_clues_payload(
        {
            "items": [
                {"clue_id": "C-1", "inmate_id": "P-001"},
                {"clue_id": "C-2", "inmate_id": "P-003"},
            ],
            "total": 2,
        },
        ["P-001"],
    )
    failures += check(
        "screen clues：按 area/cell 犯人集合过滤，保持 {items,total}",
        filtered["total"] == 1 and filtered["items"][0]["clue_id"] == "C-1",
        filtered,
    )
    return failures


# ---------- 7. 声线基准（§B） ----------


def _wav_bytes_from_pcm(pcm: bytes, rate: int = 16000) -> bytes:
    return devices._pcm_to_wav(pcm, sample_rate=rate, channels=1)


def test_record_payload_decoding():
    failures = 0
    pcm = b"\x00\x01" * 16000
    payload = {
        "audio_b64": base64.b64encode(pcm).decode("ascii"),
        "format": "pcm_s16le",
        "sample_rate": 16000,
        "channels": 1,
    }
    wav = devices._decode_record_payload(payload)
    import wave as wave_module

    with wave_module.open(__import__("io").BytesIO(wav), "rb") as handle:
        ok = (
            wav[:4] == b"RIFF"
            and handle.getframerate() == 16000
            and handle.getnchannels() == 1
            and handle.getsampwidth() == 2
        )
    failures += check("边缘 PCM -> 16k/mono/16bit WAV 封装", ok, wav[:16])

    passthrough = _wav_bytes_from_pcm(pcm)
    failures += check(
        "边缘 audio_b64 已是 WAV 时原样透传",
        devices._decode_record_payload({"audio_b64": base64.b64encode(passthrough).decode()}) == passthrough,
    )

    err = expect_portal_error(lambda: devices._decode_record_payload({}))
    failures += check(
        "缺 audio_b64 -> 502 E_EDGE_BAD_RESPONSE",
        err is not None and err.code == "E_EDGE_BAD_RESPONSE" and err.status == 502,
        err,
    )
    err = expect_portal_error(
        lambda: devices._decode_record_payload(
            {"audio_b64": base64.b64encode(pcm).decode(), "format": "mp3"}
        )
    )
    failures += check(
        "非 pcm_s16le 格式 -> 502 E_EDGE_BAD_RESPONSE",
        err is not None and err.code == "E_EDGE_BAD_RESPONSE",
        err,
    )
    return failures


def test_edge_record_error_codes():
    failures = 0
    from unittest import mock

    class FakeResponse:
        def __init__(self, status_code=200, payload=None, bad_json=False):
            self.status_code = status_code
            self._payload = payload
            self._bad_json = bad_json

        def json(self):
            if self._bad_json:
                raise ValueError("not json")
            return self._payload

    def call(fake_get):
        with mock.patch.object(devices.httpx, "get", fake_get):
            return devices._call_edge_record("http://127.0.0.1:8765", 6)

    err = expect_portal_error(
        lambda: call(mock.Mock(side_effect=devices.httpx.TimeoutException("timeout")))
    )
    failures += check(
        "边缘录制超时 -> 504 E_EDGE_TIMEOUT",
        err is not None and err.code == "E_EDGE_TIMEOUT" and err.status == 504,
        err,
    )
    err = expect_portal_error(
        lambda: call(mock.Mock(side_effect=devices.httpx.ConnectError("conn")))
    )
    failures += check(
        "边缘不可达 -> 502 E_EDGE_UNAVAILABLE",
        err is not None and err.code == "E_EDGE_UNAVAILABLE" and err.status == 502,
        err,
    )
    err = expect_portal_error(
        lambda: call(mock.Mock(return_value=FakeResponse(status_code=500)))
    )
    failures += check(
        "边缘 HTTP 500 -> 502 E_EDGE_ERROR",
        err is not None and err.code == "E_EDGE_ERROR" and err.status == 502,
        err,
    )
    err = expect_portal_error(
        lambda: call(mock.Mock(return_value=FakeResponse(bad_json=True)))
    )
    failures += check(
        "边缘返回非 JSON -> 502 E_EDGE_BAD_RESPONSE",
        err is not None and err.code == "E_EDGE_BAD_RESPONSE",
        err,
    )
    payload = call(
        mock.Mock(return_value=FakeResponse(payload={"audio_b64": "AAAA"}))
    )
    failures += check(
        "边缘录制成功 -> 返回 JSON 且带 seconds 参数",
        payload == {"audio_b64": "AAAA"},
        payload,
    )
    return failures


def test_baseline_info_route():
    failures = 0
    from unittest import mock

    record = {
        "key": "cell-07-bed-01",
        "node_id": "cell-07-bed-01",
        "inmate_id": "P-001",
        "source": "device-page:record",
        "sample_count": 6,
        "quality": "ok",
        "created_at": 1796000000000,
        "updated_at": 1796001000000,
        "baseline": {
            "feature_stats": {
                "f0_median": {"median": 120.5, "mad": 8.0},
                "rms_db_mean": {"median": -20.1, "mad": 1.5},
            }
        },
    }
    db = FakeDB(rows=[[device_row()]])
    with mock.patch.object(devices.emotion_store, "load_record", lambda key: record):
        out = devices.device_baseline_info("DV-001", portal_request(db), user={})
    failures += check(
        "GET baseline-info：device/inmate/baseline 四维结构",
        out["device"]["device_id"] == "DV-001"
        and out["device"]["node_id"] == "cell-07-bed-01"
        and out["device"]["inmate_name"] == "张某某"
        and out["inmate"]["inmate_id"] == "P-001"
        and out["baseline"]["quality"] == "ok"
        and out["baseline"]["sample_count"] == 6
        and out["baseline"]["dimensions"][0]["key"] == "f0_median"
        and out["baseline"]["dimensions"][0]["label"] == "音高"
        and out["baseline"]["dimensions"][0]["unit"] == "Hz"
        and out["baseline"]["dimensions"][0]["median"] == 120.5,
        out,
    )

    db = FakeDB(rows=[[device_row()]])
    with mock.patch.object(devices.emotion_store, "load_record", lambda key: None):
        out = devices.device_baseline_info("DV-001", portal_request(db), user={})
    failures += check(
        "GET baseline-info：无基线也 200（baseline=null）",
        out["baseline"] is None and out["inmate"]["inmate_id"] == "P-001",
        out,
    )

    db = FakeDB(rows=[[]])
    err = expect_portal_error(
        lambda: devices.device_baseline_info("DV-404", portal_request(db), user={})
    )
    failures += check(
        "GET baseline-info：设备不存在 -> 404",
        err is not None and err.code == "E_NOT_FOUND" and err.status == 404,
        err,
    )
    return failures


def test_record_baseline_route():
    failures = 0
    from unittest import mock

    features = {
        "usable": True,
        "duration_s": 6.0,
        "voiced_ratio": 0.6,
        "f0_median": 118.0,
        "rms_db_mean": -21.0,
        "syllable_rate": 3.4,
        "spectral_centroid_mean": 1200.0,
        "pause_ratio": 0.1,
        "rms_db_std": 2.0,
        "peak_db": -3.0,
        "clipping_ratio": 0.0,
        "f0_iqr": 20.0,
        "f0_std": 15.0,
    }
    saved = {
        "key": "cell-07-bed-01",
        "node_id": "cell-07-bed-01",
        "inmate_id": "P-001",
        "source": "device-page:record",
        "sample_count": 1,
        "quality": "insufficient",
        "created_at": 1796000000000,
        "updated_at": 1796001000000,
        "baseline": {"feature_stats": {"f0_median": {"median": 118.0, "mad": 1.0}}},
    }
    db = FakeDB(rows=[[device_row()]])
    captured = {}

    def fake_record(edge_api, seconds):
        captured["edge_api"] = edge_api
        captured["seconds"] = seconds
        return {"audio_b64": base64.b64encode(b"\x00\x01" * 100).decode()}

    def fake_save(key, baseline, **kwargs):
        captured["save"] = (key, baseline, kwargs)
        return saved

    with mock.patch.object(devices, "_call_edge_record", fake_record), mock.patch.object(
        devices.emotion_baseline, "extract_features", lambda **kwargs: dict(features)
    ), mock.patch.object(devices.emotion_store, "save_baseline", fake_save):
        out = devices.record_device_baseline(
            "DV-001",
            portal_request(db),
            devices.RecordBaselinePayload(seconds=6),
            user={"sub": "900001"},
        )
    failures += check(
        "POST record-baseline：调用边缘 6s -> 建基线落盘 -> 契约字段",
        captured.get("seconds") == 6
        and captured.get("edge_api") == "http://127.0.0.1:8765"
        and captured["save"][0] == "cell-07-bed-01"
        and captured["save"][2]["node_id"] == "cell-07-bed-01"
        and captured["save"][2]["inmate_id"] == "P-001"
        and captured["save"][2]["source"] == "device-page:record"
        and out["quality"] == "insufficient"
        and out["sample_count"] == 1
        and out["device"]["device_id"] == "DV-001"
        and out["dimensions"][0]["key"] == "f0_median"
        and out["baseline"]["quality"] == "insufficient"
        and out["warning"],
        (captured, out),
    )

    # 抖动/静音等质量不过 -> 400 E_RECORD_LOW_QUALITY，不落盘
    db = FakeDB(rows=[[device_row()]])
    saved_calls = []
    with mock.patch.object(devices, "_call_edge_record", lambda api, sec: {"audio_b64": "AAAA"}), mock.patch.object(
        devices.emotion_baseline,
        "extract_features",
        lambda **kwargs: {"usable": False, "reason": "voiced_ratio=0.00<0.25"},
    ), mock.patch.object(
        devices.emotion_store, "save_baseline", lambda *a, **k: saved_calls.append(a)
    ):
        err = expect_portal_error(
            lambda: devices.record_device_baseline(
                "DV-001", portal_request(db), devices.RecordBaselinePayload(), user={}
            )
        )
    failures += check(
        "POST record-baseline：质量门控不过 -> 400 E_RECORD_LOW_QUALITY 且不写基线",
        err is not None
        and err.code == "E_RECORD_LOW_QUALITY"
        and err.status == 400
        and not saved_calls,
        (err, saved_calls),
    )

    # seconds 超范围 -> 400，不调边缘
    db = FakeDB(rows=[[device_row()]])
    err = expect_portal_error(
        lambda: devices.record_device_baseline(
            "DV-001",
            portal_request(db),
            devices.RecordBaselinePayload(seconds=99),
            user={},
        )
    )
    failures += check(
        "POST record-baseline：seconds 超范围 -> 400 E_INVALID_PAYLOAD",
        err is not None and err.code == "E_INVALID_PAYLOAD" and err.status == 400,
        err,
    )
    return failures


def test_device_list_baseline_and_inmate():
    failures = 0
    from unittest import mock

    db = FakeDB(rows=[[device_row()]])
    with mock.patch.object(devices.emotion_store, "list_records", lambda: []):
        out = devices.list_devices(portal_request(db), user={}, q=None, inmate_id=None, area_id=None)
    item = out["items"][0]
    failures += check(
        "GET /api/devices：baseline 摘要（无基线 null）+ 绑定犯人对象",
        item["inmate"]["inmate_id"] == "P-001"
        and item["inmate"]["name"] == "张某某"
        and item["baseline"] is None
        and "baseline" in item
        and "inmate" in item,
        item,
    )
    return failures


# ---------- 8. 既有接口保持 ----------


def test_models_status_unchanged():
    failures = 0
    from app.portal.api import models

    paths = [getattr(route, "path", "") for route in models.router.routes]
    failures += check(
        "GET /api/models/status 路由保持不变",
        "/models/status" in paths,
        paths,
    )
    return failures


# ---------- 入口 ----------


def main():
    print("== 监室/树/脱敏/声线基准离线单测（契约 §A/§B） ==")
    failures = 0
    for test in (
        test_schema_and_migration_ddl,
        test_backfill_cells_links_existing,
        test_backfill_cells_creates_missing,
        test_cells_query_helpers,
        test_cells_crud_routes,
        test_tree_build,
        test_inmate_cell_binding,
        test_staff_masking,
        test_screen_area_cell_filter,
        test_record_payload_decoding,
        test_edge_record_error_codes,
        test_baseline_info_route,
        test_record_baseline_route,
        test_device_list_baseline_and_inmate,
        test_models_status_unchanged,
    ):
        print("-- %s --" % test.__name__)
        failures += test()
    if failures:
        print("\n结果：%d 项断言失败" % failures)
        return 1
    print("\n结果：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
