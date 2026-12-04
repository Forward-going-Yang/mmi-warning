"""中心 SQLite -> PostgreSQL 同步 worker。

用法：
    python -m app.portal.ingest [--once] [--interval 0.5] [--slang-interval 60.0]

行为：
- SQLite 以只读 URI（file:...?mode=ro&uri=true）打开；文件不存在/读取失败时每 10 秒重试，
  不影响 Portal API 服务。
- 首次运行回填最近 200 条 transcripts 与最近 100 条 clues（按 id/rowid 倒序取再正序处理），
  之后按 SQLite rowid 增量同步；游标保存在 PG ingest_state。
- transcripts -> message(source='transcript')：只有「声学偏离」转写（emotion_label 为
  亢奋/低落且 emotion_score>0）才挂 level=3（category=emotion/声学偏离）；正常转写
  level=NULL（前端白色正文、无级别徽标）。旧英文情绪标签按无偏离处理。
- clues -> verdict upsert，并给同 node、时间差不超过 120s 且尚未挂线索的最近一条
  transcript message 补 level/category/clue_id；L1/L2 以线索为准。匹配不到时插入
  合成消息(source='clue')。
- 首次循环会把旧版「转写一律 L3」的历史消息一次性归一为 level=NULL（偏离转写除外）。
- 每 60 秒把 SQLite rules(kind='slang', active=1) 的 content.entries 同步到 PG slang 表。
- 每次循环按 node 最近活动更新 device.status / last_seen_at（>10 分钟无活动置 offline）。
- 所有 SQL 参数化；异常只记日志，不中断循环。
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from psycopg.types.json import Jsonb

from .config import PortalConfig, get_config
from .db import PortalDB, mask_dsn
from .errors import PortalError

logger = logging.getLogger("app.portal.ingest")

SLANG_MAX = 3
ACTIVITY_WINDOW_MS = 10 * 60 * 1000
MATCH_WINDOW_MS = 120 * 1000
TRANSCRIPT_BACKFILL = 200
CLUE_BACKFILL = 100
BATCH_SIZE = 500
DEFAULT_LEVEL = 3
DEFAULT_CATEGORY = "context"
DEFAULT_CATEGORY_ZH = "语境留档"
# 个人基线偏离：只有「亢奋/低落」且偏离分 > 0 的转写才算声学偏离 → L3。
# 正常转写不挂级别（level=NULL），旧 emotion2vec 英文标签同样按无偏离处理。
DEVIATION_LABELS: Tuple[str, ...] = ("亢奋", "低落")
DEVIATION_LEVEL = 3
DEVIATION_CATEGORY = "emotion"
DEVIATION_CATEGORY_ZH = "声学偏离"
# 一次性历史数据归一的 ingest_state 游标键（旧版把每条转写都写成 L3）。
MESSAGE_LEVEL_MIGRATION_KEY = "message_level_null_v1"

RISK_CATEGORY: Dict[str, Tuple[str, str]] = {
    "suicide": ("suicide", "自杀风险"),
    "assault": ("assault", "暴力冲突"),
    "self_harm": ("self_harm", "自伤风险"),
    "none": ("context", "语境留档"),
}


class SqliteUnavailable(RuntimeError):
    """SQLite 不存在或暂时无法读取（按 10 秒节奏重试）。"""


def now_ms() -> int:
    return int(time.time() * 1000)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp_level(value: Any) -> int:
    level = _to_int(value, DEFAULT_LEVEL)
    return level if level in (1, 2, 3) else DEFAULT_LEVEL


def _parse_emotion(label: Any, score: Any) -> Tuple[Optional[str], Optional[float]]:
    """transcripts.emotion_label/emotion_score -> (标签, 偏离分)。

    标签可能是新口径的中文三态（亢奋/低落/正常），也可能是旧 emotion2vec 的
    英文标签（angry/fearful/...）；旧标签原样返回，由 _deviation_level 判为无偏离。
    """
    emotion = str(label or "").strip() or None
    value: Optional[float] = None
    if score is not None and score != "":
        try:
            value = float(score)
        except (TypeError, ValueError):
            value = None
    return emotion, value


def _deviation_level(emotion: Optional[str], score: Optional[float]) -> Optional[int]:
    """有声学偏离返回 L3，否则 None。

    口径（2026-12-03 情绪基线替换）：emotion_label ∈ {亢奋, 低落} 且
    emotion_score > 0 才算偏离；「正常」、空标签、旧英文标签、分数缺失/为 0
    都是正常转写，不挂级别。
    """
    if emotion in DEVIATION_LABELS and score is not None and score > 0:
        return DEVIATION_LEVEL
    return None


def _json_load(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return None


def category_for(risk_dir: Any, level: Any = None) -> Tuple[str, str]:
    """clue.risk_dir -> (message/verdict.category, category_zh)。

    risk_dir 为 none 时流水线通常按关键词硬信号命中（显式危险词），此时 L1/L2 归为
    「言语关键词」而不是「语境留档」，避免大屏出现「L1 + 语境留档」的割裂展示。
    """
    key = str(risk_dir or "none").strip().lower()
    try:
        level_num = int(level)
    except (TypeError, ValueError):
        level_num = 3
    if key == "none":
        # 流水线的硬信号（显式危险词）risk_dir 也是 none，L1/L2 归为言语关键词
        return ("keyword", "言语关键词") if level_num in (1, 2) else ("context", "语境留档")
    return RISK_CATEGORY.get(key, (key or DEFAULT_CATEGORY, "语境留档"))


def match_slang(text: Any, lexicon: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    """term + aliases 子串匹配，最多 3 条 {term, meaning}。"""
    source = str(text or "")
    if not source or not lexicon:
        return []
    hits: List[Dict[str, str]] = []
    seen = set()
    for item in lexicon:
        term = str(item.get("term") or "").strip()
        if not term or term in seen:
            continue
        needles = [term] + [
            str(alias) for alias in item.get("aliases") or [] if alias
        ]
        if any(needle and needle in source for needle in needles):
            hits.append({"term": term, "meaning": str(item.get("meaning") or "")})
            seen.add(term)
            if len(hits) >= SLANG_MAX:
                break
    return hits


def _sqlite_uri(path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        raise SqliteUnavailable("WSCF_SQLITE_PATH 未配置")
    resolved = Path(raw).expanduser()
    if not resolved.is_absolute():
        resolved = Path.cwd() / resolved
    if not resolved.is_file():
        raise SqliteUnavailable("SQLite 文件不存在: %s" % resolved)
    return "file:%s?mode=ro" % urllib.parse.quote(str(resolved), safe="/:")


def open_sqlite(path: str) -> sqlite3.Connection:
    """只读打开中心 SQLite（不写中心库）。"""
    try:
        conn = sqlite3.connect(_sqlite_uri(path), uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        raise SqliteUnavailable("SQLite 打开失败: %s" % exc) from exc


class IngestWorker:
    """SQLite -> PostgreSQL 增量同步。"""

    def __init__(
        self,
        config: PortalConfig,
        *,
        interval: float = 0.5,
        slang_interval: float = 60.0,
    ) -> None:
        self.config = config
        self.interval = max(0.5, float(interval))
        self.slang_interval = max(5.0, float(slang_interval))
        self.pg = PortalDB(config.dsn, timeout_s=config.db_timeout_s)
        self._lexicon: List[Dict[str, Any]] = []
        self._lexicon_loaded = False
        self._last_slang_sync = 0.0
        self._cycles = 0
        self._levels_migrated = False

    # ---------- 主循环 ----------

    def _ensure_schema_extensions(self) -> None:
        """确保 message.emotion_detail 存在（v3 迁移）；失败只告警，等重试。"""
        try:
            self.pg.execute(
                "ALTER TABLE message ADD COLUMN IF NOT EXISTS emotion_detail JSONB"
            )
        except Exception as exc:
            logger.warning("message.emotion_detail 补列失败（可手工执行 migrate_v3.sql）: %s", exc)

    def run(self, once: bool = False) -> None:
        ready = self.pg.open(wait_s=5.0)
        if not ready:
            logger.warning("PostgreSQL 暂不可用，同步将每 10 秒重试")
        else:
            self._ensure_schema_extensions()
        while True:
            try:
                self.cycle()
                self._cycles += 1
            except (SqliteUnavailable, sqlite3.Error) as exc:
                logger.warning("读取中心 SQLite 失败（%s），10 秒后重试", exc)
                if once:
                    return
                time.sleep(10.0)
                continue
            except PortalError as exc:
                logger.warning(
                    "写入 PostgreSQL 失败（%s），10 秒后重试", exc.message
                )
                if once:
                    return
                time.sleep(10.0)
                continue
            except Exception:
                logger.exception("同步循环异常，%s 秒后重试", self.interval)
                if once:
                    return
                time.sleep(max(1.0, self.interval))
                continue
            if once:
                return
            time.sleep(self.interval)

    def cycle(self) -> None:
        """执行一轮同步：设备映射 + 黑话词库 + 转写 + 线索 + 设备状态。"""
        conn = open_sqlite(self.config.sqlite_path)
        try:
            devices = self._load_devices()
            self._migrate_message_levels_once()
            self._maybe_sync_slang(conn, force=not self._lexicon_loaded)
            transcripts = self._sync_transcripts(conn, devices)
            clues = self._sync_clues(conn, devices)
            self._update_device_status()
            if transcripts or clues or self._cycles == 0:
                logger.info(
                    "同步轮次完成：transcripts=+%d clues=+%d slang_terms=%d devices=%d",
                    transcripts,
                    clues,
                    len(self._lexicon),
                    len(devices),
                )
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    # ---------- 设备映射 ----------

    def _load_devices(self) -> Dict[str, Dict[str, Any]]:
        """未删除设备按 node_id 与 ip_address 双键索引。

        现场节点可能仍用旧 node_id（如 cell-07-bed-01），也可能直接以 IP 作为
        音频包标识，两种键都映射到同一台设备/犯人。
        """
        rows = self.pg.fetch_all(
            "SELECT device_id, node_id, ip_address, inmate_id, area_id FROM device "
            "WHERE deleted_at IS NULL "
            "AND (node_id IS NOT NULL OR ip_address IS NOT NULL)"
        )
        devices: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            node_id = str(row.get("node_id") or "").strip()
            if node_id:
                devices[node_id] = row
        for row in rows:
            ip_address = str(row.get("ip_address") or "").strip()
            if ip_address and ip_address not in devices:
                devices[ip_address] = row
        return devices

    # ---------- 黑话词库 ----------

    def _read_sqlite_slang(self, conn: sqlite3.Connection) -> List[Dict[str, Any]]:
        """取最新一条生效 slang 规则的 entries（格式 {"entries":[...]} 或 [...]）。"""
        try:
            rows = conn.execute(
                "SELECT content FROM rules WHERE kind = 'slang' AND active = 1 "
                "ORDER BY published_at DESC"
            ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("读取 SQLite rules 失败（保留现有词库）: %s", exc)
            return []
        entries: List[Dict[str, Any]] = []
        for row in rows:
            content = _json_load(row["content"])
            raw = content.get("entries") if isinstance(content, dict) else content
            if not isinstance(raw, list):
                continue
            for item in raw:
                if not isinstance(item, dict):
                    continue
                term = str(item.get("term") or "").strip()
                if not term:
                    continue
                aliases = [
                    str(alias).strip()
                    for alias in (item.get("aliases") or [])
                    if str(alias).strip()
                ]
                entries.append(
                    {
                        "term": term,
                        "meaning": str(item.get("meaning") or ""),
                        "aliases": aliases,
                        "level": item.get("level"),
                        "category": item.get("category") or item.get("risk_dir"),
                    }
                )
            break  # 只取最新一条生效的 slang 规则
        return entries

    def _load_pg_lexicon(self) -> List[Dict[str, Any]]:
        rows = self.pg.fetch_all(
            "SELECT term, meaning, aliases FROM slang WHERE enabled = TRUE "
            "ORDER BY term"
        )
        lexicon: List[Dict[str, Any]] = []
        for row in rows:
            aliases = _json_load(row.get("aliases"))
            if not isinstance(aliases, list):
                aliases = []
            term = str(row.get("term") or "").strip()
            if not term:
                continue
            lexicon.append(
                {
                    "term": term,
                    "meaning": str(row.get("meaning") or ""),
                    "aliases": [str(alias) for alias in aliases if alias],
                }
            )
        return lexicon

    def _maybe_sync_slang(self, conn: sqlite3.Connection, force: bool = False) -> None:
        """每 slang_interval 秒同步一次；SQLite 无规则时回退 PG 词库。"""
        moment = time.monotonic()
        if not force and moment - self._last_slang_sync < self.slang_interval:
            return
        self._last_slang_sync = moment
        entries = self._read_sqlite_slang(conn)
        if entries:
            self._upsert_slang(entries)
            self._lexicon = [
                {
                    "term": item["term"],
                    "meaning": item["meaning"],
                    "aliases": list(item["aliases"]),
                }
                for item in entries
            ]
            self._lexicon_loaded = True
            logger.info("黑话词库已同步：%d 条", len(entries))
            return
        if not self._lexicon_loaded:
            self._lexicon = self._load_pg_lexicon()
            self._lexicon_loaded = True
            logger.info("SQLite 无 slang 规则，沿用 PG 词库：%d 条", len(self._lexicon))

    def _upsert_slang(self, entries: List[Dict[str, Any]]) -> None:
        updated_at = now_ms()
        sql = (
            "INSERT INTO slang (term, meaning, aliases, level, category, enabled, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, TRUE, %s) "
            "ON CONFLICT (term) DO UPDATE SET "
            "meaning = EXCLUDED.meaning, aliases = EXCLUDED.aliases, "
            "level = EXCLUDED.level, category = EXCLUDED.category, "
            "enabled = TRUE, updated_at = EXCLUDED.updated_at"
        )
        rows = [
            (
                item["term"],
                item["meaning"],
                Jsonb(item["aliases"]),
                item.get("level"),
                item.get("category"),
                updated_at,
            )
            for item in entries
        ]
        self.pg.execute_many(sql, rows)
        # 与中心词库保持一致：中心已删除的词条在 portal 侧停用
        self.pg.execute(
            "UPDATE slang SET enabled = FALSE WHERE NOT (term = ANY(%s))",
            ([item["term"] for item in entries],),
        )

    # ---------- 游标 ----------

    def _get_cursor(self, key: str) -> Optional[int]:
        row = self.pg.fetch_one(
            "SELECT value FROM ingest_state WHERE key = %s", (key,)
        )
        if row is None:
            return None
        return _to_int(row.get("value"), 0)

    def _set_cursor(self, key: str, value: int) -> None:
        self.pg.execute(
            "INSERT INTO ingest_state (key, value, updated_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET "
            "value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
            (key, int(value), now_ms()),
        )

    def _migrate_message_levels_once(self) -> None:
        """一次性归一旧版「每条转写都 L3」的历史 message。

        未挂线索的 transcript 消息：不是声学偏离的，level 改为 NULL、分类改为
        「语境留档」；偏离转写（亢奋/低落且分数>0）保留 L3，只补分类为
        「声学偏离」。source='clue'/'dev_seed' 与 L1/L2 线索消息一律不动。
        """
        if self._levels_migrated:
            return
        if self._get_cursor(MESSAGE_LEVEL_MIGRATION_KEY) is not None:
            self._levels_migrated = True
            return
        updated = self.pg.execute(
            "UPDATE message SET level = NULL, category = %s, category_zh = %s "
            "WHERE source = 'transcript' AND clue_id IS NULL AND level = 3 "
            "AND (emotion IS NULL OR emotion NOT IN ('亢奋', '低落') "
            "     OR emotion_score IS NULL OR emotion_score <= 0)",
            (DEFAULT_CATEGORY, DEFAULT_CATEGORY_ZH),
        )
        # 旧版偏离转写（L3 + 亢奋/低落）保留级别，但把分类补成「声学偏离」。
        reclassified = self.pg.execute(
            "UPDATE message SET category = %s, category_zh = %s "
            "WHERE source = 'transcript' AND level = 3 "
            "AND emotion IN ('亢奋', '低落') AND emotion_score > 0 "
            "AND (category IS DISTINCT FROM %s OR category_zh IS DISTINCT FROM %s)",
            (
                DEVIATION_CATEGORY,
                DEVIATION_CATEGORY_ZH,
                DEVIATION_CATEGORY,
                DEVIATION_CATEGORY_ZH,
            ),
        )
        self._set_cursor(MESSAGE_LEVEL_MIGRATION_KEY, now_ms())
        self._levels_migrated = True
        logger.info(
            "历史消息级别一次性归一完成：正常转写改为无级别 %d 条，偏离转写补分类 %d 条",
            updated,
            reclassified,
        )

    # ---------- transcripts -> message ----------

    TRANSCRIPT_SQL = (
        "SELECT id, node_id, ts, text, emotion_label, emotion_score, emotion_detail "
        "FROM transcripts"
    )

    def _sync_transcripts(
        self, conn: sqlite3.Connection, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        cursor = self._get_cursor("transcript_id")
        if cursor is None:
            rows = conn.execute(
                self.TRANSCRIPT_SQL + " ORDER BY id DESC LIMIT ?",
                (TRANSCRIPT_BACKFILL,),
            ).fetchall()
            ordered = list(reversed(rows))
            inserted = 0
            for row in ordered:
                inserted += self._insert_transcript(row, devices)
            max_id = max((_to_int(row["id"]) for row in ordered), default=0)
            self._set_cursor("transcript_id", max_id)
            logger.info(
                "transcripts 首次回填：读取 %d 条，新增 message %d 条，游标 %d",
                len(ordered),
                inserted,
                max_id,
            )
            return inserted
        last = _to_int(cursor)
        inserted = 0
        while True:
            rows = conn.execute(
                self.TRANSCRIPT_SQL
                + " WHERE id > ? ORDER BY id ASC LIMIT ?",
                (last, BATCH_SIZE),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                inserted += self._insert_transcript(row, devices)
            last = _to_int(rows[-1]["id"])
            self._set_cursor("transcript_id", last)
            if len(rows) < BATCH_SIZE:
                break
        return inserted

    def _insert_transcript(
        self, row: sqlite3.Row, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        source_id = str(_to_int(row["id"]))
        node_id = str(row["node_id"] or "")
        device = devices.get(node_id) or {}
        text = str(row["text"] or "")
        emotion, emotion_score = _parse_emotion(
            row["emotion_label"], row["emotion_score"]
        )
        # 只有「声学偏离」转写挂 L3；正常话 level=NULL（前端白色正文、无级别徽标）。
        level = _deviation_level(emotion, emotion_score)
        if level is None:
            category, category_zh = DEFAULT_CATEGORY, DEFAULT_CATEGORY_ZH
        else:
            category, category_zh = DEVIATION_CATEGORY, DEVIATION_CATEGORY_ZH
        slang = match_slang(text, self._lexicon)
        detail = _json_load(row["emotion_detail"]) if "emotion_detail" in row.keys() else None
        sql = (
            "INSERT INTO message (source, source_id, node_id, device_id, inmate_id, "
            "ts, text, level, category, category_zh, emotion, emotion_score, "
            "emotion_detail, slang, clue_id, is_read, created_at) "
            "VALUES ('transcript', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, NULL, FALSE, %s) "
            "ON CONFLICT (source, source_id) DO NOTHING"
        )
        return int(
            self.pg.execute(
                sql,
                (
                    source_id,
                    node_id or None,
                    device.get("device_id"),
                    device.get("inmate_id"),
                    _to_int(row["ts"]),
                    text,
                    level,
                    category,
                    category_zh,
                    emotion,
                    emotion_score,
                    Jsonb(detail) if isinstance(detail, (dict, list)) else None,
                    Jsonb(slang),
                    now_ms(),
                ),
            )
        )

    # ---------- clues -> verdict + message ----------

    CLUE_SQL = (
        "SELECT rowid AS _rowid, clue_id, ts, node_id, risk_dir, level, status, "
        "chair_summary, suggested_action FROM clues"
    )

    def _sync_clues(
        self, conn: sqlite3.Connection, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        cursor = self._get_cursor("clue_rowid")
        if cursor is None:
            rows = conn.execute(
                self.CLUE_SQL + " ORDER BY rowid DESC LIMIT ?", (CLUE_BACKFILL,)
            ).fetchall()
            ordered = list(reversed(rows))
            synced = 0
            for row in ordered:
                synced += self._sync_clue(row, devices)
            max_rowid = max((_to_int(row["_rowid"]) for row in ordered), default=0)
            self._set_cursor("clue_rowid", max_rowid)
            logger.info(
                "clues 首次回填：读取 %d 条，同步 verdict %d 条，游标 %d",
                len(ordered),
                synced,
                max_rowid,
            )
            return synced
        last = _to_int(cursor)
        synced = 0
        while True:
            rows = conn.execute(
                self.CLUE_SQL + " WHERE rowid > ? ORDER BY rowid ASC LIMIT ?",
                (last, BATCH_SIZE),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                synced += self._sync_clue(row, devices)
                # 线索逐条推进游标：避免崩溃重放时把同一线索挂到别的消息上
                self._set_cursor("clue_rowid", _to_int(row["_rowid"]))
            last = _to_int(rows[-1]["_rowid"])
            if len(rows) < BATCH_SIZE:
                break
        return synced

    def _sync_clue(
        self, row: sqlite3.Row, devices: Dict[str, Dict[str, Any]]
    ) -> int:
        clue_id = str(row["clue_id"] or "").strip()
        if not clue_id:
            return 0
        node_id = str(row["node_id"] or "")
        device = devices.get(node_id) or {}
        ts = _to_int(row["ts"])
        level = _clamp_level(row["level"])
        category, category_zh = category_for(row["risk_dir"], row["level"])
        status = str(row["status"] or "new")
        acked = status in ("closed", "dismissed")
        summary = str(row["chair_summary"] or row["suggested_action"] or "")
        created_at = now_ms()
        sql = (
            "INSERT INTO verdict (clue_id, ts, node_id, inmate_id, device_id, level, "
            "category, category_zh, summary, status, acked, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (clue_id) DO UPDATE SET "
            "ts = EXCLUDED.ts, node_id = EXCLUDED.node_id, "
            "inmate_id = COALESCE(EXCLUDED.inmate_id, verdict.inmate_id), "
            "device_id = COALESCE(EXCLUDED.device_id, verdict.device_id), "
            "level = EXCLUDED.level, category = EXCLUDED.category, "
            "category_zh = EXCLUDED.category_zh, summary = EXCLUDED.summary, "
            "status = EXCLUDED.status, acked = EXCLUDED.acked, "
            "created_at = EXCLUDED.created_at"
        )
        self.pg.execute(
            sql,
            (
                clue_id,
                ts,
                node_id or None,
                device.get("inmate_id"),
                device.get("device_id"),
                level,
                category,
                category_zh,
                summary,
                status,
                acked,
                created_at,
            ),
        )
        self._attach_clue_message(
            clue_id,
            node_id,
            device,
            ts,
            level,
            category,
            category_zh,
            summary,
        )
        return 1

    def _find_clue_message(
        self, node_id: str, ts: int
    ) -> Optional[Dict[str, Any]]:
        """找同 node、时间差 <=120s、尚未挂线索的最近一条转写消息。

        优先取 clue.ts 之前（含）最近的转写——线索由该条转写触发；
        找不到时再退化为之后 120s 内最早的一条。
        """
        if not node_id:
            return None
        before = self.pg.fetch_one(
            "SELECT message_id, emotion, emotion_score FROM message "
            "WHERE node_id = %s AND source = 'transcript' AND clue_id IS NULL "
            "AND ts <= %s AND %s - ts <= %s "
            "ORDER BY ts DESC, message_id DESC LIMIT 1",
            (node_id, ts, ts, MATCH_WINDOW_MS),
        )
        if before is not None:
            return before
        return self.pg.fetch_one(
            "SELECT message_id, emotion, emotion_score FROM message "
            "WHERE node_id = %s AND source = 'transcript' AND clue_id IS NULL "
            "AND ts > %s AND ts - %s <= %s "
            "ORDER BY ts ASC, message_id ASC LIMIT 1",
            (node_id, ts, ts, MATCH_WINDOW_MS),
        )

    def _attach_clue_message(
        self,
        clue_id: str,
        node_id: str,
        device: Dict[str, Any],
        ts: int,
        level: int,
        category: str,
        category_zh: str,
        summary: str,
    ) -> None:
        # 幂等：已挂过该线索的消息不再改挂
        existing = self.pg.fetch_one(
            "SELECT message_id FROM message WHERE clue_id = %s LIMIT 1", (clue_id,)
        )
        if existing is not None:
            return
        target = self._find_clue_message(node_id, ts)
        if target is not None:
            # 偏离转写挂 L3 线索时保留「声学偏离」分类：该消息本身带偏离徽标，
            # 分类不能被线索的通用「语境留档」覆盖（L1/L2 仍以线索为准）。
            target_category, target_category_zh = category, category_zh
            target_emotion, target_score = _parse_emotion(
                target.get("emotion"), target.get("emotion_score")
            )
            if (
                level == DEVIATION_LEVEL
                and _deviation_level(target_emotion, target_score) is not None
            ):
                target_category = DEVIATION_CATEGORY
                target_category_zh = DEVIATION_CATEGORY_ZH
            self.pg.execute(
                "UPDATE message SET level = %s, category = %s, category_zh = %s, "
                "clue_id = %s WHERE message_id = %s",
                (
                    level,
                    target_category,
                    target_category_zh,
                    clue_id,
                    _to_int(target.get("message_id")),
                ),
            )
            return
        text = summary or ("线索：%s" % category_zh)
        slang = match_slang(text, self._lexicon)
        if level == DEVIATION_LEVEL and "声学偏离" in text:
            # 没有可挂的转写时插入合成消息，同样按「声学偏离」分类展示。
            category, category_zh = DEVIATION_CATEGORY, DEVIATION_CATEGORY_ZH
        self.pg.execute(
            "INSERT INTO message (source, source_id, node_id, device_id, inmate_id, "
            "ts, text, level, category, category_zh, emotion, emotion_score, slang, "
            "clue_id, is_read, created_at) "
            "VALUES ('clue', %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s, "
            "%s, FALSE, %s) "
            "ON CONFLICT (source, source_id) DO NOTHING",
            (
                clue_id,
                node_id or None,
                device.get("device_id"),
                device.get("inmate_id"),
                ts,
                text,
                level,
                category,
                category_zh,
                Jsonb(slang),
                clue_id,
                now_ms(),
            ),
        )

    # ---------- 设备状态 ----------

    def _update_device_status(self) -> None:
        """设备最近 10 分钟有消息 -> online，否则 offline；按 message.device_id 统计。

        消息入库时已按 node_id / ip_address 双键映射到 device（见 _load_devices），
        因此这里必须用 device_id 关联，而不是 node_id —— 否则「音频包 node_id 是 IP、
        设备旧 node_id 是 cell-xx」的现场设备永远显示离线。
        """
        cutoff = now_ms() - ACTIVITY_WINDOW_MS
        self.pg.execute(
            "UPDATE device d SET status = 'online', "
            "last_seen_at = GREATEST(COALESCE(d.last_seen_at, 0), m.last_ts) "
            "FROM (SELECT device_id, MAX(ts) AS last_ts FROM message "
            "      WHERE device_id IS NOT NULL AND ts >= %s GROUP BY device_id) m "
            "WHERE d.device_id = m.device_id AND d.deleted_at IS NULL",
            (cutoff,),
        )
        self.pg.execute(
            "UPDATE device d SET status = 'offline' "
            "WHERE d.deleted_at IS NULL AND NOT EXISTS ("
            "  SELECT 1 FROM message m WHERE m.device_id = d.device_id AND m.ts >= %s"
            ")",
            (cutoff,),
        )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="中心 SQLite -> PostgreSQL 同步 worker"
    )
    parser.add_argument("--once", action="store_true", help="只跑一轮后退出（调试用）")
    parser.add_argument("--interval", type=float, default=0.5, help="轮询间隔秒数")
    parser.add_argument(
        "--slang-interval", type=float, default=60.0, help="黑话词库同步间隔秒数"
    )
    parser.add_argument("--dsn", default=None, help="覆盖 WSCF_PORTAL_DSN")
    parser.add_argument("--sqlite-path", default=None, help="覆盖 WSCF_SQLITE_PATH")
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
    if args.sqlite_path:
        config.sqlite_path = args.sqlite_path
    logger.info(
        "ingest 启动 dsn=%s sqlite=%s interval=%.1fs slang_interval=%.1fs once=%s",
        mask_dsn(config.dsn),
        config.sqlite_path,
        args.interval,
        args.slang_interval,
        args.once,
    )
    worker = IngestWorker(
        config, interval=args.interval, slang_interval=args.slang_interval
    )
    try:
        worker.run(once=args.once)
    except KeyboardInterrupt:
        logger.info("收到中断信号，退出")
    finally:
        worker.pg.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
