#!/usr/bin/env python3
"""情绪链路的集成自测（不依赖中心 PG / 不依赖 langgraph）。

覆盖：
1. emotion_profile.build_detail：五分类 JSON 结构（主分类/置信度/排名/依据/四维）
2. app.db：transcripts.emotion_detail 列 + v10 迁移 + add_transcript 落库
3. portal ingest：TRANSCRIPT_SQL 能在新 schema 上执行
4. emotion_store：默认目录 sy_data/emotion_baselines + 旧 data/ 自动迁移 + 增删查
5. devices API 辅助函数：baseline key / dims / 档案目录安全
6. 端到端：合成 WAV -> 基线 -> 存 -> 读 -> 打分

运行：
    .venv-portal/bin/python scripts/test_emotion_integration.py
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from app import db as app_db  # noqa: E402
from app import emotion_baseline as eb  # noqa: E402
from app import emotion_profile as ep  # noqa: E402
from app import emotion_store  # noqa: E402
from emotion_demo import synth_voice, write_wav  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s%s" % (name, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        print("FAIL  %s%s" % (name, ("  ← " + detail) if detail else ""))


def build_baseline_in(temp: str, prefix: str = "b", count: int = 6) -> dict:
    features = []
    for index in range(count):
        path = os.path.join(temp, "%s%d.wav" % (prefix, index))
        write_wav(path, synth_voice(f0_hz=150 + index, level_db=-24.0, seed=index + 1))
        features.append(eb.extract_features(wav_path=path))
    return eb.build_baseline(features)


def main() -> int:
    temp = tempfile.mkdtemp(prefix="emo_integration_")
    cwd_before = os.getcwd()
    old_env = os.environ.get(emotion_store.ENV_DIR)
    try:
        baseline = build_baseline_in(temp)
        check("基线可用", baseline.get("quality") == "ok", "samples=%s" % baseline.get("sample_count"))

        # ---- 1. build_detail ----
        calm_path = os.path.join(temp, "calm.wav")
        write_wav(calm_path, synth_voice(f0_hz=151, level_db=-24.0, seed=20))
        calm_features = eb.extract_features(wav_path=calm_path)
        detail = ep.build_detail(calm_features, baseline, calm_path)
        check("build_detail：返回结构", isinstance(detail, dict), str(detail)[:120])
        if isinstance(detail, dict):
            check("build_detail：主分类为平静", detail.get("primary") == "平静", str(detail.get("primary")))
            check("build_detail：含置信度/排名/依据/四维",
                  isinstance(detail.get("confidence"), (int, float))
                  and len(detail.get("ranking") or []) >= 1
                  and isinstance(detail.get("evidence"), list)
                  and set((detail.get("dims") or {}).keys()) >= {"pitch", "rate", "loudness", "intonation"},
                  json.dumps(detail, ensure_ascii=False)[:160])
            check("build_detail：dims 带 level/change",
                  all("level" in v and "change" in v for v in (detail.get("dims") or {}).values()),
                  json.dumps(detail.get("dims"), ensure_ascii=False)[:160])

        low_path = os.path.join(temp, "low.wav")
        write_wav(low_path, synth_voice(f0_hz=110, syllables_per_s=2.8, level_db=-31.0, f0_variation_hz=4, seed=21))
        low_detail = ep.build_detail(eb.extract_features(wav_path=low_path), baseline, low_path)
        check("build_detail：低沉段判悲伤", (low_detail or {}).get("primary") == "悲伤", str((low_detail or {}).get("primary")))

        # 质量门控不过 -> None
        short_path = os.path.join(temp, "short.wav")
        write_wav(short_path, synth_voice(duration_s=0.4, seed=22))
        check("build_detail：不可用片段返回 None",
              ep.build_detail(eb.extract_features(wav_path=short_path), baseline, short_path) is None)

        # ---- 2. SQLite schema / transcripts ----
        db_path = os.path.join(temp, "wscf.db")
        database = app_db.Database(db_path)
        database.init()
        database.init()  # 幂等
        cols = {row[1] for row in database._conn().execute("PRAGMA table_info(transcripts)")}
        check("SQLite：transcripts 有 emotion_detail 列", "emotion_detail" in cols, str(sorted(cols)))
        check("SQLite：schema 版本 >= 10", database.schema_version() >= 10, str(database.schema_version()))
        database.add_transcript(
            node_id="cell-07-bed-01", ts=1796000000000, text="测试",
            emotion_label="低落", emotion_score=9.5,
            emotion_detail=json.dumps(low_detail or {}, ensure_ascii=False),
        )
        rows = database.list_recent_transcripts(limit=5)
        stored = json.loads(rows[0].get("emotion_detail") or "{}")
        check("SQLite：emotion_detail 落库", stored.get("primary") == (low_detail or {}).get("primary"), str(stored.get("primary")))
        database._conn().close()

        # ---- 3. ingest TRANSCRIPT_SQL 能跑 ----
        from app.portal.ingest import IngestWorker

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(IngestWorker.TRANSCRIPT_SQL + " LIMIT 1").fetchone()
            check("ingest：TRANSCRIPT_SQL 可取到 emotion_detail",
                  row is not None and "emotion_detail" in row.keys(),
                  str(row.keys())[:120])
        finally:
            conn.close()

        # ---- 4. emotion_store 默认目录 + 迁移 ----
        os.chdir(temp)
        if old_env:
            os.environ.pop(emotion_store.ENV_DIR, None)
        legacy = os.path.join(temp, "data", "emotion_baselines")
        os.makedirs(legacy, exist_ok=True)
        with open(os.path.join(legacy, "legacy.json"), "w", encoding="utf-8") as handle:
            json.dump({"key": "legacy-key", "node_id": "legacy-key", "sample_count": 1,
                       "quality": "ok", "baseline": baseline}, handle)
        store_dir = emotion_store.baseline_dir()
        check("emotion_store：默认目录是 sy_data/emotion_baselines",
              store_dir.endswith(os.path.join("sy_data", "emotion_baselines")), store_dir)
        check("emotion_store：旧 data/ 自动迁移",
              os.path.exists(os.path.join(store_dir, "legacy.json")), store_dir)

        record = emotion_store.save_baseline("cell-07-bed-01", baseline, node_id="cell-07-bed-01", source="test")
        check("emotion_store：保存后样本数正确", record.get("sample_count") == 6, str(record.get("sample_count")))
        check("emotion_store：列表含两条", len(emotion_store.list_records()) >= 2)
        check("emotion_store：读取基线可用", emotion_store.load_baseline("cell-07-bed-01") is not None)
        check("emotion_store：删除成功", emotion_store.delete_baseline("cell-07-bed-01") is True)
        check("emotion_store：删除后读不到", emotion_store.load_baseline("cell-07-bed-01") is None)

        # ---- 5. devices 辅助函数 ----
        from app.portal.api import devices as dev_api

        check("devices：key 优先 node_id",
              dev_api._baseline_key({"node_id": "n1", "ip_address": "1.1.1.1"}) == "n1")
        check("devices：key 回退 IP",
              dev_api._baseline_key({"node_id": "", "ip_address": "1.1.1.1"}) == "1.1.1.1")
        dims = dev_api._baseline_dims(baseline)
        check("devices：dims 有中文标签", bool(dims) and dims[0].get("label") not in (None, ""),
              json.dumps(dims[:2], ensure_ascii=False))
        profile_root = os.path.join(os.getcwd(), "sy_data", "emotion_demo", "profiles")
        escaped = os.path.abspath(dev_api._demo_profile_dir("../../etc/passwd"))
        check("devices：档案名被清洗，不越出 profiles 目录",
              escaped == os.path.abspath(profile_root) or escaped.startswith(os.path.abspath(profile_root) + os.sep),
              escaped)

        # ---- 6. portal API 映射 ----
        from app.portal.api import common as portal_common

        check("portal：MESSAGE_SELECT 选了 emotion_detail",
              "emotion_detail" in portal_common.MESSAGE_SELECT)
        mapped = portal_common.message_item({
            "message_id": 1, "ts": 1796000000000, "text": "t", "level": 3,
            "emotion": "低落", "emotion_score": 9.5,
            "emotion_detail": {"primary": "悲伤", "confidence": 99.0},
        })
        check("portal：message_item 透出 emotion_detail",
              isinstance(mapped.get("emotion_detail"), dict)
              and mapped["emotion_detail"].get("primary") == "悲伤",
              str(mapped.get("emotion_detail")))

        # ---- 7. 设备基线接口（假 DB，不依赖 PG） ----
        import base64 as _b64
        from types import SimpleNamespace

        class FakeDB:
            def __init__(self, row):
                self.row = row

            def fetch_all(self, sql, params=()):
                return [self.row] if self.row else []

            def execute(self, sql, params=()):
                return 1

        fake_row = {
            "device_id": "DV-1", "device_sn": "SN-1", "name": "床旁终端",
            "type": "microphone", "model": "XIAO ESP32S3 Sense",
            "node_id": "node-1", "ip_address": "1.2.3.4", "location": "07监室",
            "status": "online", "last_seen_at": 0, "area_id": None,
            "inmate_id": "P-001", "inmate_no": "P-001", "inmate_name": "张某", "area_name": "A-01",
        }
        fake_req = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(portal=SimpleNamespace(db=FakeDB(fake_row))))
        )
        profile_dir = os.path.join(os.getcwd(), "sy_data", "emotion_demo", "profiles", "fake")
        os.makedirs(profile_dir, exist_ok=True)
        with open(os.path.join(profile_dir, "baseline.json"), "w", encoding="utf-8") as handle:
            json.dump({"baseline": baseline, "updated_at": 1796000000}, handle)

        saved = dev_api.save_device_baseline(
            "DV-1",
            dev_api.BaselinePayload(source="profile", profile="fake"),
            fake_req,
            user={"sub": "tester"},
        )
        check("设备接口：从档案导入基线", saved.get("ok") and (saved.get("record") or {}).get("sample_count") == 6,
              json.dumps(saved.get("record"), ensure_ascii=False)[:140])
        got = dev_api.get_device_baseline("DV-1", fake_req, {})
        check("设备接口：查看基线 exists+dims", got.get("exists") and bool(got.get("dims")),
              "key=%s dims=%d" % (got.get("key"), len(got.get("dims") or [])))
        profiles = dev_api.list_baseline_profiles(fake_req, {})
        check("设备接口：档案列表包含 fake", "fake" in [row.get("name") for row in profiles.get("items") or []],
              str([row.get("name") for row in profiles.get("items") or []]))

        with open(low_path, "rb") as handle:
            wav_b64 = _b64.b64encode(handle.read()).decode("ascii")
        uploaded = dev_api.save_device_baseline(
            "DV-1",
            dev_api.BaselinePayload(source="wav", files=[dev_api.BaselineWavItem(name="low.wav", b64=wav_b64)]),
            fake_req,
            user={"sub": "tester"},
        )
        check("设备接口：上传 WAV 校准（1 段 -> 样本不足提示）",
              uploaded.get("ok") and (uploaded.get("record") or {}).get("sample_count") == 1
              and bool(uploaded.get("warning")),
              str(uploaded.get("warning"))[:80])
        removed = dev_api.delete_device_baseline("DV-1", fake_req, user={"sub": "tester"})
        check("设备接口：删除基线", removed.get("ok") is True)
        check("设备接口：删除后查不到", dev_api.get_device_baseline("DV-1", fake_req, {}).get("exists") is False)

        # ---- 8. 端到端：基线 -> 存 -> 读 -> 打分 ----
        saved = emotion_store.save_baseline("node-e2e", baseline, node_id="node-e2e", source="test")
        loaded = emotion_store.load_baseline("node-e2e")
        scored = eb.score_features(eb.extract_features(wav_path=low_path), loaded)
        check("端到端：读回的基线能打分", bool(scored.get("usable")) and scored.get("deviation") is not None,
              "deviation=%s" % scored.get("deviation"))
        check("端到端：保存记录质量 ok", saved.get("quality") == "ok", str(saved.get("quality")))
        return 0 if FAIL == 0 else 1
    finally:
        os.chdir(cwd_before)
        if old_env is not None:
            os.environ[emotion_store.ENV_DIR] = old_env
        shutil.rmtree(temp, ignore_errors=True)
        print("\n结果：%d 通过 / %d 失败" % (PASS, FAIL))


if __name__ == "__main__":
    raise SystemExit(main())
