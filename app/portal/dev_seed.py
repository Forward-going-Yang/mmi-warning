"""本地开发演示数据：向 PostgreSQL 灌入约 30 条消息 + 5 条三级判断（幂等）。

仅用于本地前后端联调，生产环境不要执行：
    WSCF_PORTAL_DSN=... python -m app.portal.dev_seed

重复执行不会增加消息数量：同样 30 条消息会刷新时间戳与已读状态，方便前端反复联调。
"""

from __future__ import annotations

import argparse
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from psycopg.types.json import Jsonb

from .config import get_config
from .db import PortalDB, mask_dsn

logger = logging.getLogger("app.portal.dev_seed")

RISK_CATEGORY: Dict[str, Tuple[str, str]] = {
    "suicide": ("suicide", "自杀风险"),
    "assault": ("assault", "暴力冲突"),
    "self_harm": ("self_harm", "自伤风险"),
    "context": ("context", "语境留档"),
    "keyword": ("keyword", "关注词命中"),
}

# (seq, inmate_id, device_id, node_id, minutes_ago, level, category, text, emotion, clue_id, unread)
MESSAGES: List[Tuple[Any, ...]] = [
    (1, "P-001", "DV-001", "cell-07-bed-01", 29, 1, "suicide",
     "我不想活了，明天就上路。", "sad", "DEV-C-001", True),
    (2, "P-001", "DV-001", "cell-07-bed-01", 27, 3, "context",
     "今天电视里演的那个节目挺没意思的。", "neutral", None, True),
    (3, "P-001", "DV-001", "cell-07-bed-01", 25, 3, "context",
     "号子里的热水又停了，真烦。", "angry", None, True),
    (4, "P-001", "DV-001", "cell-07-bed-01", 23, 2, "keyword",
     "今晚老地方见，别让人看见。", "neutral", None, True),
    (5, "P-001", "DV-001", "cell-07-bed-01", 21, 3, "context",
     "下午放风的时候把东西给他。", "neutral", None, True),
    (6, "P-001", "DV-001", "cell-07-bed-01", 19, 2, "self_harm",
     "我有时候真想割自己一下。", "sad", "DEV-C-002", True),
    (7, "P-001", "DV-001", "cell-07-bed-01", 17, 3, "context",
     "昨天家里来信了，说孩子考上高中。", "happy", None, True),
    (8, "P-001", "DV-001", "cell-07-bed-01", 15, 2, "assault",
     "别推我，再推我就跟你没完。", "angry", None, True),
    (9, "P-001", "DV-001", "cell-07-bed-01", 13, 3, "context",
     "开饭了，都到齐点。", "neutral", None, False),
    (10, "P-001", "DV-001", "cell-07-bed-01", 11, 1, "suicide",
     "死了就解脱了，活着没意思。", "sad", None, True),
    (11, "P-001", "DV-001", "cell-07-bed-01", 9, 3, "context",
     "明天借本书看看。", "neutral", None, False),
    (12, "P-001", "DV-001", "cell-07-bed-01", 7, 3, "context",
     "我先睡了，明天再说。", "neutral", None, True),
    (13, "P-002", "DV-002", "cell-07-bed-02", 28, 1, "suicide",
     "我想上路了，你们谁都别拦我。", "sad", "DEV-C-003", True),
    (14, "P-002", "DV-002", "cell-07-bed-02", 26, 3, "context",
     "07 监室今天查房两回。", "neutral", None, True),
    (15, "P-002", "DV-002", "cell-07-bed-02", 24, 2, "assault",
     "找机会把他做掉。", "angry", None, True),
    (16, "P-002", "DV-002", "cell-07-bed-02", 22, 2, "keyword",
     "今晚加餐，老规矩别出声。", "neutral", None, True),
    (17, "P-002", "DV-002", "cell-07-bed-02", 20, 2, "assault",
     "今晚要见红。", "angry", "DEV-C-004", True),
    (18, "P-002", "DV-002", "cell-07-bed-02", 18, 3, "context",
     "家里寄的鞋还没到。", "neutral", None, False),
    (19, "P-002", "DV-002", "cell-07-bed-02", 16, 3, "context",
     "熄灯了，别说话。", "neutral", None, True),
    (20, "P-002", "DV-002", "cell-07-bed-02", 14, 3, "context",
     "下午提审，回来再说。", "neutral", None, True),
    (21, "P-002", "DV-002", "cell-07-bed-02", 12, 2, "assault",
     "我让你见阎王。", "angry", None, True),
    (22, "P-002", "DV-002", "cell-07-bed-02", 8, 3, "context",
     "明天放风的时候去死角说。", "neutral", None, True),
    (23, "P-003", "DV-003", "cell-99-bed-01", 27, 3, "context",
     "03 监室今天来了个新人。", "neutral", None, True),
    (24, "P-003", "DV-003", "cell-99-bed-01", 25, 2, "keyword",
     "换防之后再动，别急。", "neutral", None, True),
    (25, "P-003", "DV-003", "cell-99-bed-01", 23, 3, "context",
     "按三级线索留档。", "neutral", "DEV-C-005", True),
    (26, "P-003", "DV-003", "cell-99-bed-01", 21, 3, "context",
     "今天活干完了，挺累。", "tired", None, True),
    (27, "P-003", "DV-003", "cell-99-bed-01", 19, 3, "context",
     "走货的事先别说了。", "neutral", None, True),
    (28, "P-003", "DV-003", "cell-99-bed-01", 17, 2, "assault",
     "传纸条过去，别让人看见。", "neutral", None, False),
    (29, "P-003", "DV-003", "cell-99-bed-01", 15, 3, "context",
     "开饭的时候人多，注意点。", "neutral", None, True),
    (30, "P-003", "DV-003", "cell-99-bed-01", 13, 3, "context",
     "明天家里来人，早点睡。", "neutral", None, True),
]

# (clue_id, 关联消息 seq, level, category, summary, status, acked)
VERDICTS: List[Tuple[Any, ...]] = [
    ("DEV-C-001", 1, 1, "suicide",
     "转写中出现轻生表达，建议立即核查。", "new", False),
    ("DEV-C-002", 6, 2, "self_harm",
     "出现自伤相关表述，建议加强关注并安排谈话。", "reviewing", False),
    ("DEV-C-003", 13, 1, "suicide",
     "再次出现轻生表达，建议立即介入。", "new", False),
    ("DEV-C-004", 17, 2, "assault",
     "言语威胁升级，存在暴力冲突风险。", "new", False),
    ("DEV-C-005", 25, 3, "context",
     "语境留档：未发现明确风险方向。", "closed", True),
]

FALLBACK_LEXICON: List[Dict[str, Any]] = [
    {"term": "上路", "meaning": "指自杀或寻短见", "aliases": ["上路了"]},
    {"term": "见红", "meaning": "疑似暴力冲突暗语", "aliases": []},
    {"term": "号子", "meaning": "指监室/牢房", "aliases": []},
    {"term": "老地方", "meaning": "常用接头位置或监控死角", "aliases": ["老位子"]},
    {"term": "见阎王", "meaning": "疑似致命威胁", "aliases": []},
]

MESSAGE_UPSERT = (
    "INSERT INTO message (source, source_id, node_id, device_id, inmate_id, ts, "
    "text, level, category, category_zh, emotion, emotion_score, slang, clue_id, "
    "is_read, created_at) "
    "VALUES ('dev_seed', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s) "
    "ON CONFLICT (source, source_id) DO UPDATE SET "
    "node_id = EXCLUDED.node_id, device_id = EXCLUDED.device_id, "
    "inmate_id = EXCLUDED.inmate_id, ts = EXCLUDED.ts, text = EXCLUDED.text, "
    "level = EXCLUDED.level, category = EXCLUDED.category, "
    "category_zh = EXCLUDED.category_zh, emotion = EXCLUDED.emotion, "
    "slang = EXCLUDED.slang, clue_id = EXCLUDED.clue_id, "
    "is_read = EXCLUDED.is_read, created_at = EXCLUDED.created_at"
)

VERDICT_UPSERT = (
    "INSERT INTO verdict (clue_id, ts, node_id, inmate_id, device_id, level, "
    "category, category_zh, summary, status, acked, created_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (clue_id) DO UPDATE SET "
    "ts = EXCLUDED.ts, node_id = EXCLUDED.node_id, "
    "inmate_id = EXCLUDED.inmate_id, device_id = EXCLUDED.device_id, "
    "level = EXCLUDED.level, category = EXCLUDED.category, "
    "category_zh = EXCLUDED.category_zh, summary = EXCLUDED.summary, "
    "status = EXCLUDED.status, acked = EXCLUDED.acked, "
    "created_at = EXCLUDED.created_at"
)


def now_ms() -> int:
    import time

    return int(time.time() * 1000)


def load_lexicon(db: PortalDB) -> List[Dict[str, Any]]:
    """读取 PG 黑话词库；词库为空时用内置少量词条兜底。"""
    rows: List[Dict[str, Any]] = []
    try:
        rows = db.fetch_all(
            "SELECT term, meaning, aliases FROM slang WHERE enabled = TRUE "
            "ORDER BY term"
        )
    except Exception as exc:
        logger.warning("读取 slang 词库失败（使用内置兜底词条）: %s", exc)
    lexicon: List[Dict[str, Any]] = []
    for row in rows:
        aliases = row.get("aliases")
        if isinstance(aliases, str):
            try:
                aliases = json.loads(aliases)
            except (TypeError, ValueError):
                aliases = []
        term = str(row.get("term") or "").strip()
        if not term:
            continue
        lexicon.append(
            {
                "term": term,
                "meaning": str(row.get("meaning") or ""),
                "aliases": [str(item) for item in (aliases or []) if item],
            }
        )
    if not lexicon:
        lexicon = [dict(item) for item in FALLBACK_LEXICON]
    return lexicon


def match_slang(text: str, lexicon: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """term + aliases 子串匹配，最多 3 条 {term, meaning}。"""
    source = str(text or "")
    if not source:
        return []
    hits: List[Dict[str, str]] = []
    seen = set()
    for item in lexicon:
        term = str(item.get("term") or "").strip()
        if not term or term in seen:
            continue
        needles = [term] + [str(alias) for alias in item.get("aliases") or [] if alias]
        if any(needle and needle in source for needle in needles):
            hits.append({"term": term, "meaning": str(item.get("meaning") or "")})
            seen.add(term)
            if len(hits) >= 3:
                break
    return hits


def seed(db: PortalDB) -> Dict[str, Any]:
    """写入演示数据（单事务、幂等）。"""
    count = db.fetch_val("SELECT COUNT(*) FROM inmate", default=0) or 0
    if int(count) <= 0:
        raise RuntimeError(
            "inmate 表为空：请先执行 app/portal/sql/schema.sql 与 seed.sql"
        )
    lexicon = load_lexicon(db)
    base = now_ms()
    ts_by_seq = {
        int(item[0]): base - (int(item[4]) * 60 + int(item[0]) * 3) * 1000
        for item in MESSAGES
    }
    message_by_seq = {int(item[0]): item for item in MESSAGES}
    created_at = now_ms()
    with db.connection() as conn:
        with conn.cursor() as cur:
            # 先写三级判断，再写消息（消息 clue_id 引用 dev verdict）
            for clue_id, seq, level, category, summary, status, acked in VERDICTS:
                message = message_by_seq.get(int(seq))
                if message is None:
                    continue
                _, inmate_id, device_id, node_id, _, _, _, _, _, _, _ = message
                _, category_zh = RISK_CATEGORY.get(category, (category, category))
                cur.execute(
                    VERDICT_UPSERT,
                    (
                        clue_id,
                        ts_by_seq[int(seq)],
                        node_id,
                        inmate_id,
                        device_id,
                        int(level),
                        category,
                        category_zh,
                        summary,
                        status,
                        bool(acked),
                        created_at,
                    ),
                )
            for row in MESSAGES:
                (
                    seq,
                    inmate_id,
                    device_id,
                    node_id,
                    _minutes_ago,
                    level,
                    category,
                    text,
                    emotion,
                    clue_id,
                    unread,
                ) = row
                _, category_zh = RISK_CATEGORY.get(
                    category, (category, "语境留档")
                )
                slang = match_slang(str(text), lexicon)
                cur.execute(
                    MESSAGE_UPSERT,
                    (
                        "dev-%02d" % int(seq),
                        node_id,
                        device_id,
                        inmate_id,
                        ts_by_seq[int(seq)],
                        text,
                        int(level),
                        category,
                        category_zh,
                        emotion,
                        Jsonb(slang),
                        clue_id,
                        not bool(unread),
                        created_at,
                    ),
                )
            # 让 3 台拾音终端显示在线（大屏设备状态演示）
            for device_id in ("DV-001", "DV-002", "DV-003"):
                latest = max(
                    (
                        ts_by_seq[int(item[0])]
                        for item in MESSAGES
                        if item[2] == device_id
                    ),
                    default=created_at,
                )
                cur.execute(
                    "UPDATE device SET status = 'online', last_seen_at = %s "
                    "WHERE device_id = %s",
                    (latest, device_id),
                )
    return {
        "messages": len(MESSAGES),
        "verdicts": len(VERDICTS),
        "slang_terms": len(lexicon),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="向 PostgreSQL 写入本地前端联调用演示消息（幂等）"
    )
    parser.add_argument("--dsn", default=None, help="覆盖 WSCF_PORTAL_DSN")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = get_config()
    if args.dsn:
        config.dsn = args.dsn
    db = PortalDB(config.dsn, timeout_s=config.db_timeout_s)
    try:
        if not db.open(wait_s=5.0):
            logger.error(
                "PostgreSQL 不可用：请检查 WSCF_PORTAL_DSN（当前 %s）与数据库进程",
                mask_dsn(config.dsn),
            )
            return 1
        result = seed(db)
        print(
            "dev_seed 完成：messages=%(messages)d verdicts=%(verdicts)d "
            "slang_terms=%(slang_terms)d" % result
        )
        return 0
    except Exception as exc:
        logger.error("dev_seed 失败：%s", exc)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
