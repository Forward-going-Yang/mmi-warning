#!/usr/bin/env python3
"""情绪基线 Demo：录一段 -> 建基线 -> 再说话看偏高/偏低。

用法（推荐用带 numpy 的解释器，仓库自带 .venv-portal）：
    .venv-portal/bin/python scripts/emotion_demo.py
    bash scripts/run_emotion_demo.sh          # 自动挑解释器

录制来源（三选一）：
    本机麦克风   回车录音（parecord / arecord）
    板子 WiFi    f 键：GET http://192.168.1.100/record?seconds=6（固件需带 /record）
    现成 WAV     --wav-dir 目录批量导入 / --test-wav 单文件打分

常用参数：
    --board URL        板子地址（默认 http://192.168.1.100）
    --board-seconds N  板子每次录多久（默认 6，范围 1~20）
    --device ID        指定本机录音设备
    --samples N        建基线建议段数（默认 5）
    --dir PATH         数据目录（默认 data/emotion_demo）
    --fetch N          从板子连采 N 段（无基线时建基线，有基线时打分）
    --selftest         合成音频自检（不需要麦克风/板子）
    --no-tail          关闭尾音趋势估计

交互命令：
    回车     录一段（再回车停止；录音中 p=暂停、c=继续）
    f        从板子（WiFi）录一段
    l        列出全部样本（序号/时间/时长/音高/音量/音节率/是否可用）
    d N      删除第 N 段
    r N      重录第 N 段（回车=本机麦，f=板子）
    p        暂停（数据已保存，随时回来继续）
    b        用当前样本重建基线        s  看状态
    a        追加样本并重建基线        c  清空全部数据
    q        退出
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
import wave
from typing import Any, Dict, List, Optional, Tuple

try:
    import numpy as np
except ModuleNotFoundError:  # pragma: no cover
    sys.stderr.write(
        "缺少 numpy。请用仓库自带环境运行：\n"
        "  .venv-portal/bin/python scripts/emotion_demo.py\n"
        "或：bash scripts/run_emotion_demo.sh\n"
    )
    raise SystemExit(2)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import emotion_baseline as eb  # noqa: E402
from app import emotion_profile as ep  # noqa: E402

DEFAULT_DIR = os.path.join("sy_data", "emotion_demo")
LEGACY_DIRS = (os.path.join("data", "emotion_demo"),)
DEFAULT_PROFILE = "default"
PROFILE_FORMAT = "wscf-emotion-baseline"
PROFILE_VERSION = 1
DEFAULT_BOARD = "http://192.168.1.100"
SR = 16000
SEG_HINT = "每段建议 5~10 秒（推荐 6 秒）；5 段约 30~50 秒语音；短于 0.8 秒会被门控剔除"


# ---------------------------------------------------------------------------
# 录音
# ---------------------------------------------------------------------------


def _which(cmd: str) -> Optional[str]:
    return shutil.which(cmd)


def detect_source() -> Optional[str]:
    """从 pactl 里挑一个非 monitor 的输入源序号；失败返回 None（交给命令默认值）。"""
    if not _which("pactl"):
        return None
    try:
        out = subprocess.run(
            ["pactl", "list", "short", "sources"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if ".monitor" in parts[1]:
            continue
        return parts[0]
    return None


class Recorder:
    """优先 parecord（能直接写 WAV），退回 arecord。"""

    def __init__(self, device: Optional[str] = None) -> None:
        self.device = device or detect_source()
        self.backend = "parecord" if _which("parecord") else ("arecord" if _which("arecord") else None)
        self.proc: Optional[subprocess.Popen] = None
        self.path: Optional[str] = None
        self.paused = False

    def describe(self) -> str:
        if not self.backend:
            return "未找到 parecord/arecord（只能导入 WAV）"
        return "%s · 输入源 %s" % (self.backend, self.device or "默认")

    def start(self, path: str) -> None:
        if not self.backend:
            raise RuntimeError("系统里没有 parecord 或 arecord，无法录音；可用 --wav-dir 导入")
        self.path = path
        self.paused = False
        if self.backend == "parecord":
            cmd = [
                "parecord",
                "--format=s16le",
                "--rate=%d" % SR,
                "--channels=1",
                "--file-format=wav",
            ]
            if self.device:
                cmd.append("--device=%s" % self.device)
            cmd.append(path)
        else:
            cmd = ["arecord", "-f", "S16_LE", "-r", str(SR), "-c", "1", "-t", "wav"]
            if self.device:
                cmd += ["-D", self.device]
            cmd.append(path)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def pause(self) -> None:
        if self.proc and not self.paused:
            self.proc.send_signal(signal.SIGSTOP)  # 冻结采集进程，不结束文件
            self.paused = True

    def resume(self) -> None:
        if self.proc and self.paused:
            self.proc.send_signal(signal.SIGCONT)
            self.paused = False

    def stop(self) -> Optional[str]:
        if self.proc is None:
            return None
        if self.paused:
            self.resume()
        self.proc.send_signal(signal.SIGINT)  # 让录音工具把 WAV 头写完
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)
        err = b""
        try:
            err = self.proc.stderr.read() if self.proc.stderr else b""
        except Exception:
            pass
        self.proc = None
        if err:
            text = err.decode("utf-8", "ignore").strip()
            if text:
                print("  [录音工具] %s" % text.splitlines()[0][:160])
        return self.path


def wav_stats(path: str) -> Dict[str, float]:
    """读 WAV 的时长/峰值/总能量，用来发现「录到静音」。"""
    try:
        with wave.open(path) as handle:
            frames = handle.getnframes()
            rate = handle.getframerate()
            raw = handle.readframes(frames)
        data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        return {
            "duration_s": float(frames) / float(rate) if rate else 0.0,
            "peak": float(np.max(np.abs(data))) if data.size else 0.0,
            "rms": float(np.sqrt(np.mean(data * data))) if data.size else 0.0,
        }
    except Exception:
        return {"duration_s": 0.0, "peak": 0.0, "rms": 0.0}


def write_wav_pcm(path: str, raw: bytes, sample_rate: int = SR) -> None:
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(raw)


# ---------------------------------------------------------------------------
# 板子：WiFi 拉一段音频（固件 /record 返回 base64 PCM）
# ---------------------------------------------------------------------------


class Board:
    def __init__(self, base_url: str, seconds: int = 6) -> None:
        self.base_url = (base_url or DEFAULT_BOARD).rstrip("/")
        self.seconds = max(1, min(20, int(seconds)))

    def probe(self, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
        try:
            with urllib.request.urlopen(self.base_url + "/status", timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

    def record(self, path: str) -> Optional[Dict[str, Any]]:
        """向板子要一段音频并写成 16k/16bit/单声道 WAV；返回板子的元信息。"""
        url = "%s/record?seconds=%d" % (self.base_url, self.seconds)
        try:
            with urllib.request.urlopen(url, timeout=self.seconds + 20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            print("  ✗ 板子录音失败：%s" % exc)
            if "404" in str(exc):
                print("    板子固件还没有 /record 接口，需要刷 2026-12-04 之后的固件。")
            return None
        encoded = payload.get("audio_b64") or ""
        if not encoded:
            print("  ✗ 板子返回里没有 audio_b64：%s" % str(payload)[:200])
            return None
        try:
            raw = base64.b64decode(encoded)
        except Exception as exc:
            print("  ✗ base64 解码失败：%s" % exc)
            return None
        write_wav_pcm(path, raw, int(payload.get("sample_rate") or SR))
        stats = wav_stats(path)
        print("  ● 板子录到 %.1fs（level %.1f dBFS）· 峰值 %.3f" % (
            stats["duration_s"], float(payload.get("level_dbfs") or 0), stats["peak"]))
        return payload


# ---------------------------------------------------------------------------
# 样本 / 基线存储
# ---------------------------------------------------------------------------


def _safe_name(name: str) -> str:
    """把用户输入变成安全的目录名：保留中英文/数字/-_，其余替换成 _。"""
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(name or "").strip())
    cleaned = cleaned.strip("_")
    return cleaned[:48] or DEFAULT_PROFILE


class Store:
    """一个 profile 一套数据：profiles/<名字>/{samples/, tests/, samples.jsonl, baseline.json}。

    兼容旧布局（data/emotion_demo 根目录直接放 samples/ + baseline.json）：
    第一次打开时自动迁移成 profiles/default/。
    """

    def __init__(self, root: str, profile: Optional[str] = None) -> None:
        self.root = root
        self.profiles_dir = os.path.join(root, "profiles")
        os.makedirs(self.profiles_dir, exist_ok=True)
        self._migrate_legacy()
        self.profile = _safe_name(profile or self._active_profile_name() or DEFAULT_PROFILE)
        self.dir = os.path.join(self.profiles_dir, self.profile)
        self.samples_dir = os.path.join(self.dir, "samples")
        self.tests_dir = os.path.join(self.dir, "tests")
        self.samples_jsonl = os.path.join(self.dir, "samples.jsonl")
        self.baseline_path = os.path.join(self.dir, "baseline.json")
        self.meta_path = os.path.join(self.dir, "profile.json")
        for folder in (self.samples_dir, self.tests_dir):
            os.makedirs(folder, exist_ok=True)
        self._write_meta_if_missing()

    def _migrate_legacy(self) -> None:
        """旧布局（root 下直接放 samples/ + samples.jsonl + baseline.json）迁移到 profiles/default/。"""
        legacy_samples = os.path.join(self.root, "samples")
        legacy_jsonl = os.path.join(self.root, "samples.jsonl")
        legacy_base = os.path.join(self.root, "baseline.json")
        if not (os.path.isdir(legacy_samples) or os.path.exists(legacy_jsonl) or os.path.exists(legacy_base)):
            return
        target = os.path.join(self.profiles_dir, DEFAULT_PROFILE)
        os.makedirs(target, exist_ok=True)
        if os.path.isdir(legacy_samples):
            dest = os.path.join(target, "samples")
            if not os.path.isdir(dest):
                shutil.move(legacy_samples, dest)
        for name in ("samples.jsonl", "baseline.json"):
            src = os.path.join(self.root, name)
            if os.path.exists(src):
                shutil.move(src, os.path.join(target, name))

    # ---- profile 元信息 ----
    def _meta(self) -> Dict[str, Any]:
        if not os.path.exists(self.meta_path):
            return {}
        try:
            with open(self.meta_path, "r", encoding="utf-8") as handle:
                return json.load(handle) or {}
        except Exception:
            return {}

    def _write_meta_if_missing(self) -> None:
        meta = self._meta()
        if meta:
            return
        payload = {
            "format": PROFILE_FORMAT,
            "version": PROFILE_VERSION,
            "name": self.profile,
            "note": "",
            "created_at": int(time.time()),
            "updated_at": int(time.time()),
        }
        with open(self.meta_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)

    def touch_meta(self, note: Optional[str] = None) -> None:
        meta = self._meta() or {"format": PROFILE_FORMAT, "version": PROFILE_VERSION, "name": self.profile,
                                "created_at": int(time.time())}
        if note is not None:
            meta["note"] = str(note)
        meta["updated_at"] = int(time.time())
        with open(self.meta_path, "w", encoding="utf-8") as handle:
            json.dump(meta, handle, ensure_ascii=False, indent=2)

    def _active_profile_name(self) -> Optional[str]:
        path = os.path.join(self.root, "active_profile.txt")
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return handle.read().strip() or None
        except Exception:
            return None

    def set_active(self) -> None:
        with open(os.path.join(self.root, "active_profile.txt"), "w", encoding="utf-8") as handle:
            handle.write(self.profile + "\n")

    # ---- 多 profile ----
    def list_profiles(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        if not os.path.isdir(self.profiles_dir):
            return rows
        for name in sorted(os.listdir(self.profiles_dir)):
            folder = os.path.join(self.profiles_dir, name)
            if not os.path.isdir(folder):
                continue
            meta: Dict[str, Any] = {}
            meta_path = os.path.join(folder, "profile.json")
            if os.path.exists(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as handle:
                        meta = json.load(handle) or {}
                except Exception:
                    meta = {}
            samples = 0
            usable = 0
            jsonl = os.path.join(folder, "samples.jsonl")
            if os.path.exists(jsonl):
                try:
                    with open(jsonl, "r", encoding="utf-8") as handle:
                        for line in handle:
                            line = line.strip()
                            if not line:
                                continue
                            samples += 1
                            try:
                                if bool((json.loads(line).get("features") or {}).get("usable")):
                                    usable += 1
                            except json.JSONDecodeError:
                                pass
                except OSError:
                    pass
            baseline_path = os.path.join(folder, "baseline.json")
            quality = "-"
            if os.path.exists(baseline_path):
                try:
                    with open(baseline_path, "r", encoding="utf-8") as handle:
                        quality = str(((json.load(handle) or {}).get("baseline") or {}).get("quality") or "-")
                except Exception:
                    quality = "?"
            rows.append({
                "name": name,
                "note": str(meta.get("note") or ""),
                "samples": samples,
                "usable": usable,
                "quality": quality,
                "updated_at": int(meta.get("updated_at") or 0),
                "active": name == self.profile,
            })
        return rows

    def switch(self, name: str) -> "Store":
        store = Store(self.root, name)
        store.set_active()
        return store

    def delete_profile(self, name: str) -> bool:
        target = os.path.join(self.profiles_dir, _safe_name(name))
        if not os.path.isdir(target):
            return False
        if _safe_name(name) == self.profile:
            # 删自己时把 active 指回复位
            path = os.path.join(self.root, "active_profile.txt")
            if os.path.exists(path):
                os.remove(path)
        shutil.rmtree(target, ignore_errors=True)
        return True

    # ---- 样本 / 基线 ----
    def load_samples(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        if not os.path.exists(self.samples_jsonl):
            return rows
        with open(self.samples_jsonl, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows

    def rewrite(self, rows: List[Dict[str, Any]]) -> None:
        with open(self.samples_jsonl, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def append_sample(self, wav_path: str, features: Dict[str, Any]) -> None:
        row = {
            "ts": int(time.time()),
            "path": os.path.relpath(wav_path, self.dir),
            "features": features,
        }
        with open(self.samples_jsonl, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def save_baseline(self, baseline: Dict[str, Any]) -> None:
        with open(self.baseline_path, "w", encoding="utf-8") as handle:
            json.dump({"baseline": baseline, "updated_at": int(time.time())}, handle, ensure_ascii=False, indent=2)
        self.touch_meta()

    def load_baseline(self) -> Optional[Dict[str, Any]]:
        if not os.path.exists(self.baseline_path):
            return None
        try:
            with open(self.baseline_path, "r", encoding="utf-8") as handle:
                return (json.load(handle) or {}).get("baseline")
        except Exception:
            return None

    def clear(self) -> None:
        for path in (self.samples_jsonl, self.baseline_path):
            if os.path.exists(path):
                os.remove(path)
        for folder in (self.tests_dir, self.samples_dir):
            for name in os.listdir(folder):
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass
        self.touch_meta()

    # ---- 导出 / 导入 ----
    def export_json(self, path: str, with_audio: bool = False) -> str:
        profile_meta = self._meta() or {"name": self.profile}
        samples: List[Dict[str, Any]] = []
        for row in self.load_samples():
            item = {"ts": int(row.get("ts") or 0), "features": row.get("features") or {}}
            if with_audio:
                wav = os.path.join(self.dir, str(row.get("path") or ""))
                if row.get("path") and os.path.exists(wav):
                    with open(wav, "rb") as handle:
                        item["wav_b64"] = base64.b64encode(handle.read()).decode("ascii")
                    item["wav_name"] = os.path.basename(wav)
            samples.append(item)
        payload = {
            "format": PROFILE_FORMAT,
            "version": PROFILE_VERSION,
            "exported_at": int(time.time()),
            "profile": {
                "name": self.profile,
                "note": profile_meta.get("note") or "",
                "created_at": int(profile_meta.get("created_at") or 0),
            },
            "baseline": self.load_baseline(),
            "samples": samples,
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        return path

    def import_json(self, path: str, name: Optional[str] = None) -> str:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if str(payload.get("format") or "") != PROFILE_FORMAT:
            raise ValueError("不是 %s 格式的基线文件" % PROFILE_FORMAT)
        source = payload.get("profile") or {}
        target_name = _safe_name(name or source.get("name") or os.path.splitext(os.path.basename(path))[0])
        # 重名就加后缀，绝不覆盖已有 profile
        candidate = target_name
        index = 2
        while os.path.exists(os.path.join(self.profiles_dir, candidate)):
            candidate = "%s_%d" % (target_name, index)
            index += 1
        store = Store(self.root, candidate)
        rows = []
        for item in payload.get("samples") or []:
            features = item.get("features") or {}
            entry: Dict[str, Any] = {"ts": int(item.get("ts") or time.time()), "features": features}
            wav_b64 = item.get("wav_b64")
            if wav_b64:
                wav_name = str(item.get("wav_name") or "imported_%d.wav" % len(rows))
                wav_path = os.path.join(store.samples_dir, os.path.basename(wav_name))
                with open(wav_path, "wb") as handle:
                    handle.write(base64.b64decode(wav_b64))
                entry["path"] = os.path.relpath(wav_path, store.dir)
            rows.append(entry)
        store.rewrite(rows)
        baseline = payload.get("baseline")
        if baseline:
            store.save_baseline(baseline)
        store.touch_meta(note=str(source.get("note") or ""))
        return store.profile


class Demo:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.store = Store(args.dir, args.profile)
        self.store.set_active()
        self.recorder = Recorder(args.device)
        self.board = Board(args.board, args.board_seconds)
        self.use_tail = not args.no_tail
        self.samples = self.store.load_samples()
        self.baseline = self.store.load_baseline()
        self.board_info: Optional[Dict[str, Any]] = None

    # ---- 状态 ----
    @property
    def usable_count(self) -> int:
        return sum(1 for row in self.samples if bool((row.get("features") or {}).get("usable")))

    def status_line(self) -> str:
        if self.baseline:
            base = "已建立（%d 段，quality=%s）" % (
                int(self.baseline.get("sample_count") or 0),
                self.baseline.get("quality") or "-",
            )
        else:
            base = "未建立"
        return "档案「%s」 · 样本 %d 段（可用 %d） · 基线 %s · 本机 %s" % (
            self.store.profile, len(self.samples), self.usable_count, base, self.recorder.describe())

    def board_line(self) -> str:
        if self.board_info is None:
            self.board_info = self.board.probe()
        if not self.board_info:
            return "板子 %s（不可达：检查通电/WiFi/固件）" % self.board.base_url
        return "板子 %s · node=%s · wifi=%s · rssi=%s dBm" % (
            self.board.base_url,
            self.board_info.get("node_id") or "?",
            "ok" if self.board_info.get("wifi") else "down",
            self.board_info.get("rssi_dbm"),
        )

    # ---- 样本管理 ----
    def _new_wav_path(self, tag: str = "s") -> str:
        name = "%s%03d_%d.wav" % (tag, len(self.samples) + 1, int(time.time()))
        return os.path.join(self.store.samples_dir, name)

    def _new_test_path(self) -> str:
        # 测试录音单独放 tests/，不混进样本目录（样本列表只列基线素材）
        return os.path.join(self.store.tests_dir, "t%03d_%d.wav" % (int(time.time()) % 100000, int(time.time())))

    def _row_path(self, row: Dict[str, Any]) -> str:
        path = str(row.get("path") or "")
        if not path:
            return ""
        return path if os.path.isabs(path) else os.path.join(self.store.root, path)

    def list_samples(self) -> None:
        if not self.samples:
            print("  （还没有样本）")
            return
        print("  序号  时间       时长   音高Hz  音量dB  音节/秒  状态")
        for index, row in enumerate(self.samples, 1):
            features = row.get("features") or {}
            stamp = time.strftime("%H:%M:%S", time.localtime(int(row.get("ts") or 0)))
            usable = "OK" if features.get("usable") else "不可用"
            print(
                "  %3d   %s   %4.1fs  %7.1f  %7.1f  %7.2f  %s"
                % (
                    index,
                    stamp,
                    float(features.get("duration_s") or 0),
                    float(features.get("f0_median") or 0),
                    float(features.get("rms_db_mean") or 0),
                    float(features.get("syllable_rate") or 0),
                    usable,
                )
            )
        print("  共 %d 段（可用 %d）；删除用 d 序号，重录用 r 序号" % (len(self.samples), self.usable_count))

    def _check_index(self, index: int) -> bool:
        if index < 1 or index > len(self.samples):
            print("  ✗ 序号超出范围（1~%d）" % len(self.samples))
            return False
        return True

    def delete_sample(self, index: int) -> None:
        if not self._check_index(index):
            return
        row = self.samples.pop(index - 1)
        path = self._row_path(row)
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        self.store.rewrite(self.samples)
        print("  ✓ 已删除第 %d 段；基线还是旧的，建议按 b 重建。%s" % (
            index, "" if self.baseline else ""))

    def replace_sample(self, index: int) -> None:
        if not self._check_index(index):
            return
        try:
            choice = input("  重录第 %d 段：回车=本机录音，f=板子 > " % index).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return
        path = self.capture("board" if choice == "f" else "mic")
        if not path:
            return
        features = eb.extract_features(wav_path=path)
        old = self.samples[index - 1]
        self.samples[index - 1] = {
            "ts": int(time.time()),
            "path": os.path.relpath(path, self.store.root),
            "features": features,
        }
        old_path = self._row_path(old)
        if old_path and os.path.abspath(old_path) != os.path.abspath(path) and os.path.exists(old_path):
            try:
                os.remove(old_path)
            except OSError:
                pass
        self.store.rewrite(self.samples)
        print("  ✓ 第 %d 段已替换（%s）；基线还是旧的，按 b 重建才生效。" % (
            index, "可用" if features.get("usable") else "不可用：" + str(features.get("reason"))))

    # ---- 采集 ----
    def add_wav(self, path: str, quiet: bool = False) -> Optional[Dict[str, Any]]:
        if not path or not os.path.exists(path):
            print("  ✗ 没有录到文件（录音进程可能启动失败，检查设备/后端）")
            return None
        if os.path.getsize(path) < 100:
            print("  ✗ 录音文件为空（%d 字节），当作失败处理" % os.path.getsize(path))
            return None
        stats = wav_stats(path)
        if stats["peak"] <= 0.0 or stats["rms"] < 1e-5:
            print("  ⚠ 这段是静音（全是 0）。检查：麦克风静音 / 选错输入源 / 设备没接。")
        if stats["duration_s"] < eb.MIN_DURATION_S:
            print("  ⚠ 只有 %.2fs，短于 %.1fs，质量门控会判不可用。" % (stats["duration_s"], eb.MIN_DURATION_S))
        elif stats["duration_s"] < 2.0:
            print("  ⚠ %.1fs 偏短，建议 5~10 秒（推荐 6 秒）。" % stats["duration_s"])
        features = eb.extract_features(wav_path=path)
        self.store.append_sample(path, features)
        self.samples.append({"ts": int(time.time()), "path": path, "features": features})
        if not quiet:
            if features.get("usable"):
                print(
                    "  ✓ 已加入第 %d 段：%.1fs · 音高 %.1fHz · 音量 %.1fdB · 音节率 %.2f/s"
                    % (
                        len(self.samples),
                        float(features.get("duration_s") or 0),
                        float(features.get("f0_median") or 0),
                        float(features.get("rms_db_mean") or 0),
                        float(features.get("syllable_rate") or 0),
                    )
                )
            else:
                print("  ✗ 样本不可用：%s（不参与基线）" % (features.get("reason") or "未知"))
        return features

    def record_once(self, target: Optional[str] = None) -> Optional[str]:
        target = target or self._new_wav_path()
        try:
            self.recorder.start(target)
        except Exception as exc:
            print("  ✗ 无法开始录音：%s" % exc)
            return None
        print("  ● 录音中…… 回车=停止  p=暂停  c=继续")
        while True:
            try:
                line = input().strip().lower()
            except (EOFError, KeyboardInterrupt):
                break
            if line == "p" and not self.recorder.paused:
                self.recorder.pause()
                print("  ⏸ 已暂停（c 继续，回车 停止）")
                continue
            if line == "c" and self.recorder.paused:
                self.recorder.resume()
                print("  ▶ 继续录音")
                continue
            break
        self.recorder.stop()
        if not os.path.exists(target):
            print("  ✗ 录音没有落盘（后端可能没启动成功）。用 --device 指定输入源，或改用 f 从板子录。")
            return None
        stats = wav_stats(target)
        if stats["duration_s"] <= 0:
            print("  ✗ 录音文件里没有音频帧。检查麦克风是否被占用/是否选对输入源。")
            return None
        print("  ● 已停止：%.1fs" % stats["duration_s"])
        return target

    def fetch_once(self, target: Optional[str] = None) -> Optional[str]:
        target = target or self._new_wav_path("board")
        return target if self.board.record(target) else None

    def capture(self, source: str = "mic", test: bool = False) -> Optional[str]:
        target = self._new_test_path() if test else None
        if source == "board":
            return self.fetch_once(target)
        return self.record_once(target)

    # ---- 基线 ----
    def publish_baseline(self) -> None:
        """把当前基线写入生产基线库（sy_data/emotion_baselines/<sha1(node_id)>.json）。"""
        if not getattr(self.args, "publish", False):
            return
        baseline = self.baseline or {}
        if not baseline.get("feature_stats"):
            print("  ✗ 基线未生成，跳过发布。")
            return
        node_id = str(getattr(self.args, "node_id", None) or self._default_node_id() or self.store.profile or "").strip()
        if not node_id:
            print("  ✗ 发布失败：没有 node_id（用 --node-id 指定）。")
            return
        try:
            from app import emotion_store
        except Exception as exc:
            print("  ✗ 发布失败：无法导入 app.emotion_store（需在仓库根目录）：%s" % exc)
            return
        try:
            record = emotion_store.save_baseline(node_id, baseline, node_id=node_id, source="demo")
        except Exception as exc:
            print("  ✗ 发布失败：%s" % exc)
            return
        print("  ✓ 已发布基线：node_id=%s quality=%s samples=%s"
              % (record.get("key"), record.get("quality"), record.get("sample_count")))

    def _default_node_id(self) -> str:
        """优先读仓库根目录 edge.yaml 的 node_id（部署在 .156 时即边缘节点号）。"""
        try:
            import yaml  # type: ignore
            with open("edge.yaml", "r", encoding="utf-8") as handle:
                data = yaml.safe_load(handle) or {}
            return str(data.get("node_id") or "")
        except Exception:
            return ""

    def rebuild_baseline(self, quiet: bool = False) -> Optional[Dict[str, Any]]:
        features = [row.get("features") or {} for row in self.samples]
        baseline = eb.build_baseline(features)
        if not baseline.get("feature_stats"):
            print("  ✗ 没有可用样本，基线未生成。先录至少 %d 段。" % eb.MIN_BASELINE_SAMPLES)
            return None
        self.store.save_baseline(baseline)
        self.baseline = baseline
        if not quiet:
            print("  ✓ 基线已建立：%d 段（quality=%s）" % (
                int(baseline.get("sample_count") or 0), baseline.get("quality")))
            if baseline.get("quality") != "ok":
                print("    ⚠ 少于 %d 段，偏离分只作参考。" % eb.MIN_BASELINE_SAMPLES)
        self.publish_baseline()
        return baseline

    # ---- 打分 ----
    def score_wav(self, path: str) -> str:
        if not self.baseline:
            return "⚠ 还没建立基线，先录 %d 段再按 b。" % eb.MIN_BASELINE_SAMPLES
        features = eb.extract_features(wav_path=path)
        profile = ep.build_profile(features, self.baseline)
        if not profile.get("usable"):
            return "⚠ 本段无法评估：%s" % (profile.get("reason") or "未知原因")
        tail = ep.estimate_tail_trend(path) if self.use_tail else None
        classification = ep.classify_emotion(profile, tail_trend=tail)
        text = ep.format_report(profile, classification)
        if tail:
            text += "\n  尾音趋势：%+0.1f Hz（前段 %.1f → 尾段 %.1f）" % (
                tail["tail_rise_hz"], tail["head_hz"], tail["tail_hz"])
        return text

    # ---- 通用命令 ----
    def pause(self) -> None:
        print("  ⏸ 已暂停。样本和基线都已保存，回车继续。")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
        print("  ▶ 继续")

    # ---- 多档案（profile） ----
    def list_profiles(self) -> None:
        rows = self.store.list_profiles()
        if not rows:
            print("  （还没有档案）")
            return
        print("  当前  档案名                  样本  可用  基线质量   更新时间")
        for row in rows:
            stamp = time.strftime("%m-%d %H:%M", time.localtime(row["updated_at"])) if row["updated_at"] else "-"
            print("  %s   %-20s  %4d  %4d  %-8s  %s" % (
                "*" if row["active"] else " ",
                row["name"],
                row["samples"],
                row["usable"],
                row["quality"],
                stamp,
            ))
        print("  切换：ps 名字   新建：pn 名字   改名：pr 新名字   删除：pd 名字   导出：px [文件]   导入：pi 文件")

    def switch_profile(self, name: str) -> None:
        store = self.store.switch(name)
        self.store = store
        self.samples = store.load_samples()
        self.baseline = store.load_baseline()
        print("  ✓ 已切换到档案「%s」：%d 段样本，基线 %s" % (
            store.profile, len(self.samples), "已建立" if self.baseline else "未建立"))

    def export_current(self, path: Optional[str] = None, with_audio: bool = False) -> None:
        target = path or os.path.join(
            self.store.root, "exports", "%s_%s.json" % (self.store.profile, time.strftime("%Y%m%d_%H%M%S")))
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        self.store.export_json(target, with_audio=with_audio)
        print("  ✓ 已导出档案「%s」（%d 段%s）→ %s" % (
            self.store.profile, len(self.samples), "，含 WAV" if with_audio else "，不含 WAV", os.path.abspath(target)))

    def import_file(self, path: str, name: Optional[str] = None) -> None:
        try:
            created = self.store.import_json(path, name=name)
        except Exception as exc:
            print("  ✗ 导入失败：%s" % exc)
            return
        print("  ✓ 已导入为档案「%s」；用 ps %s 切换过去。" % (created, created))

    def handle_common(self, cmd: str) -> bool:
        parts = cmd.split()
        if not parts:
            return False
        head = parts[0]
        if head in ("pl", "profiles"):
            self.list_profiles()
            return True
        if head in ("pn", "new"):
            if len(parts) < 2:
                print("  用法：pn 名字  （新建并切换到一个空档案）")
                return True
            self.switch_profile(parts[1])
            print("  新档案是空的：录满 %d 段后按 b 建基线。" % eb.MIN_BASELINE_SAMPLES)
            return True
        if head in ("ps", "switch"):
            if len(parts) < 2:
                print("  用法：ps 名字")
                return True
            self.switch_profile(parts[1])
            return True
        if head in ("pr", "rename"):
            if len(parts) < 2:
                print("  用法：pr 新名字（给当前档案改名）")
                return True
            old = self.store.profile
            target_name = _safe_name(parts[1])
            target_dir = os.path.join(self.store.profiles_dir, target_name)
            if target_name == old:
                print("  名字没变。")
                return True
            if os.path.exists(target_dir):
                print("  ✗ 已有同名档案：%s（换一个名字，或先 pd 删掉它）" % target_name)
                return True
            shutil.move(self.store.dir, target_dir)
            new_store = Store(self.store.root, target_name)
            new_store.set_active()
            self.store = new_store
            self.samples = new_store.load_samples()
            self.baseline = new_store.load_baseline()
            print("  ✓ 已把档案「%s」改名为「%s」" % (old, new_store.profile))
            return True
        if head in ("pd", "rmprofile"):
            if len(parts) < 2:
                print("  用法：pd 名字（删除整个档案，含 WAV）")
                return True
            target = parts[1]
            if _safe_name(target) == self.store.profile:
                print("  ✗ 不能删除当前正在用的档案；先 ps 切到别的档案。")
                return True
            ok = self.store.delete_profile(target)
            print("  ✓ 已删除档案「%s」" % target if ok else "  ✗ 没有这个档案：%s" % target)
            return True
        if head in ("px", "export"):
            self.export_current(parts[1] if len(parts) > 1 else None, with_audio=("--audio" in parts))
            return True
        if head in ("pi", "import"):
            if len(parts) < 2:
                print("  用法：pi 文件.json")
                return True
            self.import_file(parts[1])
            return True
        if head in ("s", "status"):
            print("  " + self.status_line())
            print("  " + self.board_line())
            return True
        if head in ("l", "list", "ls"):
            self.list_samples()
            return True
        if head in ("p", "pause"):
            self.pause()
            return True
        if head in ("c", "clear"):
            self.store.clear()
            self.samples = []
            self.baseline = None
            print("  已清空全部样本和基线。")
            return True
        if head in ("d", "delete", "del"):
            if len(parts) < 2 or not parts[1].isdigit():
                print("  用法：d 2  （删除第 2 段）")
                return True
            self.delete_sample(int(parts[1]))
            return True
        if head in ("r", "replace"):
            if len(parts) < 2 or not parts[1].isdigit():
                print("  用法：r 2  （重录第 2 段）")
                return True
            self.replace_sample(int(parts[1]))
            return True
        return False

    # ---- 交互 ----
    def run_interactive(self) -> int:
        print("=" * 66)
        print(" 个人基准线 · 情绪偏离 Demo")
        print("=" * 66)
        print(" 本机：" + self.recorder.describe())
        print(" " + self.board_line())
        print(" 数据：" + os.path.abspath(self.args.dir))
        print(" " + self.status_line())
        while True:
            if self.baseline:
                if self.test_loop() == 0:
                    return 0
                print("\n 回到采集阶段：当前档案「%s」没有基线。" % self.store.profile)
                continue
            if self.collect_loop() == 0:
                return 0
            # collect_loop 返回 1 = 基线建好了，进入测试

    def collect_loop(self) -> int:
        """采集阶段：返回 0=退出，1=基线已建立（进测试）。"""
        need = max(eb.MIN_BASELINE_SAMPLES, int(self.args.samples))
        print("\n 第一步：录 %d 段「平常状态」的话（当前档案「%s」）。" % (need, self.store.profile))
        print(" " + SEG_HINT)
        print(" 键盘：回车=本机录  f=板子录  l=列表  d N=删除  r N=重录  p=暂停  b=建基线  q=退出")
        while True:
            print("\n(采集) > ", end="")
            try:
                cmd = input().strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if cmd in ("q", "quit", "exit"):
                return 0
            if cmd in ("b", "build"):
                built = self.rebuild_baseline()
                if built and built.get("quality") == "ok":
                    return 1
                continue
            if self.handle_common(cmd):
                # pn/ps 切到的档案可能已经有基线：直接进测试，别再让用户困惑
                if cmd.split()[0] in ("pn", "ps", "pl") and self.baseline:
                    print("  档案「%s」已有基线，进入测试模式。" % self.store.profile)
                    return 1
                continue
            path = self.fetch_once() if cmd == "f" else self.record_once()
            if not path:
                continue
            if self.add_wav(path) is None:
                continue
            if self.usable_count >= need:
                print("  ✓ 可用样本已够 %d 段，按 b 建基线（或继续多录几段更稳）。" % need)

    def test_loop(self) -> int:
        """测试阶段：返回 0=退出，1=当前档案没有基线（回采集）。"""
        print("\n 第二步：测试（当前档案「%s」）。回车录一段，立刻看偏高/偏低；q 退出。" % self.store.profile)
        print(" 键盘：回车=本机  f=板子  l=列表  d N=删除  p=暂停  a=追加样本并重建  b=重建基线  q=退出")
        while True:
            if not self.baseline:
                return 1
            print("\n(测试) > ", end="")
            try:
                cmd = input().strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if cmd in ("q", "quit", "exit"):
                return 0
            if cmd in ("b", "build"):
                self.rebuild_baseline()
                continue
            if cmd in ("a", "add"):
                try:
                    src = input("  追加样本：回车=本机录音，f=板子 > ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    continue
                path = self.capture("board" if src == "f" else "mic")
                if path and self.add_wav(path) is not None:
                    self.rebuild_baseline()
                continue
            if self.handle_common(cmd):
                # pd/ps/pn 可能把当前档案换掉或删掉 → 没基线就回采集
                if not self.baseline:
                    return 1
                continue
            path = self.capture("board" if cmd == "f" else "mic", test=True)
            if not path:
                continue
            print()
            print(self.score_wav(path))

    # ---- 批处理 ----
    def run_import(self) -> int:
        folder = self.args.wav_dir
        if not os.path.isdir(folder):
            print("目录不存在：%s" % folder)
            return 2
        count = 0
        for name in sorted(os.listdir(folder)):
            if not name.lower().endswith(".wav"):
                continue
            print("导入 %s" % name)
            self.add_wav(os.path.join(folder, name))
            count += 1
        if not count:
            print("目录里没有 .wav")
            return 2
        self.rebuild_baseline()
        return 0 if self.baseline else 1

    def run_fetch(self, count: int) -> int:
        print(" 从板子 %s 连采 %d 段（每段 %d 秒）" % (self.board.base_url, count, self.board.seconds))
        for index in range(1, count + 1):
            print("\n[%d/%d] 采集…" % (index, count))
            path = self.fetch_once(self._new_test_path() if self.baseline else None)
            if not path:
                return 1
            if self.baseline:
                print(self.score_wav(path))
            elif self.add_wav(path) is not None and self.usable_count >= eb.MIN_BASELINE_SAMPLES:
                print("  可用样本已达 %d 段，建基线…" % self.usable_count)
                self.rebuild_baseline()
        if not self.baseline and self.usable_count:
            self.rebuild_baseline()
        return 0


# ---------------------------------------------------------------------------
# 合成音频自检（不需要麦克风）
# ---------------------------------------------------------------------------


def synth_voice(
    duration_s: float = 4.0,
    f0_hz: float = 150.0,
    syllables_per_s: float = 4.0,
    level_db: float = -24.0,
    f0_variation_hz: float = 12.0,
    pause_ratio: float = 0.1,
    tail_rise_hz: float = 0.0,
    long_pause_every: int = 0,
    long_pause_s: float = 0.22,
    seed: int = 7,
) -> np.ndarray:
    """生成一段可控的「类语音」：谐波 + 音节包络 + 可选停顿/颤音/尾音升降。

    long_pause_every: 每 N 个音节插一段长停顿（>200ms，能被 pause_ratio 检出）。
    """
    rng = np.random.default_rng(seed)
    n = int(duration_s * SR)
    t = np.arange(n, dtype=np.float64) / SR
    # 基频轨迹：基础 + 颤音 + 尾段抬升/下沉
    contour = np.full(n, float(f0_hz))
    contour += f0_variation_hz * np.sin(2 * math.pi * 2.7 * t)
    if tail_rise_hz:
        tail_start = int(n * 0.75)
        ramp = np.linspace(0.0, 1.0, n - tail_start)
        contour[tail_start:] += tail_rise_hz * ramp
    # 相位积分得到瞬时相位
    phase = 2 * math.pi * np.cumsum(contour) / SR
    signal = np.zeros(n, dtype=np.float64)
    for k in range(1, 9):
        if f0_hz * k >= SR / 2 * 0.9:
            break
        signal += np.sin(phase * k) / (k * 1.2)
    signal += 0.02 * rng.standard_normal(n)  # 轻微气声
    # 音节包络：占空比 = 1 - pause_ratio
    syllable_period = 1.0 / max(0.5, syllables_per_s)
    duty = max(0.2, 1.0 - pause_ratio)
    env = np.zeros(n, dtype=np.float64)
    syllables = [s for s in np.arange(0.0, duration_s, syllable_period)]
    for start in syllables:
        center = start + syllable_period * duty / 2
        width = syllable_period * duty / 2
        idx = (t >= center - width) & (t <= center + width)
        env[idx] = np.maximum(env[idx], np.sin(np.pi * (t[idx] - (center - width)) / (2 * width)))
    # 长停顿必须最后挖：否则后面的音节会把停顿时段重新填上，pause_ratio 永远是 0
    if long_pause_every:
        for order, start in enumerate(syllables):
            if (order + 1) % long_pause_every == 0:
                gap_start = start + syllable_period
                env[(t >= gap_start) & (t < gap_start + long_pause_s)] = 0.0
    signal *= env
    # 归一化到目标电平
    rms = float(np.sqrt(np.mean(signal * signal))) if signal.size else 0.0
    if rms > 0:
        target = 10 ** (level_db / 20.0)
        signal *= target / rms
    peak = float(np.max(np.abs(signal))) if signal.size else 0.0
    if peak > 0.95:  # 防削波
        signal *= 0.95 / peak
    return (signal * 32767.0).astype(np.int16)


def write_wav(path: str, samples: np.ndarray) -> None:
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes(samples.tobytes())


def run_selftest() -> int:
    import tempfile

    print("=" * 62)
    print(" 合成音频自检（不需要麦克风）")
    print("=" * 62)
    temp = tempfile.mkdtemp(prefix="emo_selftest_")
    try:
        # 1) 平静基线：5 段轻微抖动
        calm_features = []
        for index in range(5):
            path = os.path.join(temp, "calm_%d.wav" % index)
            write_wav(
                path,
                synth_voice(
                    f0_hz=150 + index * 1.5,
                    syllables_per_s=4.0 + index * 0.05,
                    level_db=-24.0 + index * 0.2,
                    f0_variation_hz=12,
                    pause_ratio=0.10,
                    seed=index + 1,
                ),
            )
            calm_features.append(eb.extract_features(wav_path=path))
        baseline = eb.build_baseline(calm_features)
        print("基线：%d 段，quality=%s" % (baseline["sample_count"], baseline["quality"]))

        cases = [
            ("平静", dict(f0_hz=151, syllables_per_s=4.0, level_db=-24.0, f0_variation_hz=12), {"平静"}),
            ("愤怒/喜悦（高能）", dict(f0_hz=215, syllables_per_s=6.4, level_db=-16.5, f0_variation_hz=34, tail_rise_hz=8), {"愤怒", "喜悦"}),
            ("悲伤（低能）", dict(f0_hz=112, syllables_per_s=2.8, level_db=-31.0, f0_variation_hz=5), {"悲伤"}),
            ("焦虑（快+停顿多+抖）", dict(f0_hz=176, syllables_per_s=7.2, level_db=-22.0, f0_variation_hz=40, pause_ratio=0.25, long_pause_every=3), {"焦虑"}),
        ]
        failures = 0
        for label, kwargs, expected in cases:
            path = os.path.join(temp, "case_%s.wav" % label.replace("/", "_"))
            write_wav(path, synth_voice(seed=99, **kwargs))
            features = eb.extract_features(wav_path=path)
            profile = ep.build_profile(features, baseline)
            tail = ep.estimate_tail_trend(path)
            result = ep.classify_emotion(profile, tail_trend=tail)
            ok = result.get("primary") in expected
            failures += 0 if ok else 1
            print("\n[%s] %s -> 判定 %s %.0f%%  %s" % (
                "PASS" if ok else "FAIL", label, result.get("primary"),
                float(result.get("confidence") or 0), "通过" if ok else "预期 %s" % "/".join(sorted(expected))))
            for line in ep.format_report(profile, result).splitlines():
                print("   " + line)
        print("\n自检结果：%s" % ("全部通过" if failures == 0 else "%d 项失败" % failures))
        return 0 if failures == 0 else 1
    finally:
        shutil.rmtree(temp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="个人基线情绪偏离 Demo")
    parser.add_argument("--device", default=None, help="本机录音设备（parecord 源/序号 或 arecord -D）")
    parser.add_argument("--samples", type=int, default=5, help="建议基线段数（默认 5）")
    parser.add_argument("--dir", default=DEFAULT_DIR, help="数据目录（默认 data/emotion_demo）")
    parser.add_argument("--profile", default=None, help="使用哪个档案（默认上次用的，或 default）")
    parser.add_argument("--list-profiles", action="store_true", help="列出所有档案后退出")
    parser.add_argument("--export", dest="export_path", default=None, help="导出当前档案 JSON 后退出")
    parser.add_argument("--export-audio", action="store_true", help="导出时把 WAV 一起打包（base64）")
    parser.add_argument("--import", dest="import_path", default=None, help="导入档案 JSON 后退出")
    parser.add_argument("--delete-profile", default=None, help="删除指定档案后退出")
    parser.add_argument("--board", default=DEFAULT_BOARD, help="板子地址（默认 %s）" % DEFAULT_BOARD)
    parser.add_argument("--board-seconds", type=int, default=6, help="板子每次录制秒数（默认 6，1~20）")
    parser.add_argument("--fetch", type=int, default=0, help="从板子连采 N 段（0=不进批处理）")
    parser.add_argument("--wav-dir", default=None, help="从目录批量导入 WAV 作为基线样本")
    parser.add_argument("--test-wav", default=None, help="对单个 WAV 打分并退出")
    parser.add_argument("--selftest", action="store_true", help="合成音频自检（无需麦克风）")
    parser.add_argument("--no-tail", action="store_true", help="关闭尾音趋势估计")
    parser.add_argument("--node-id", default=None,
                        help="发布基线的目标节点（默认读 edge.yaml 的 node_id，其次用档案名）")
    parser.add_argument("--publish", action="store_true",
                        help="建好基线后自动写入生产基线库（需在 .156 的仓库根目录运行）")
    return parser


def migrate_legacy_dir(root: str) -> None:
    """旧版本把档案放在 data/emotion_demo；首次运行搬到 sy_data/emotion_demo。"""
    target = os.path.abspath(root)
    if os.path.exists(target):
        return
    for legacy in LEGACY_DIRS:
        legacy_path = os.path.abspath(legacy)
        if not os.path.isdir(legacy_path):
            continue
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        shutil.move(legacy_path, target)
        print("[emotion_demo] 已把档案目录 %s 迁移到 %s" % (legacy_path, target))
        return


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest:
        return run_selftest()
    migrate_legacy_dir(args.dir)

    demo = Demo(args)
    if args.list_profiles:
        demo.list_profiles()
        return 0
    if args.delete_profile:
        if _safe_name(args.delete_profile) == demo.store.profile:
            print("不能删除当前正在使用的档案；先 --profile 切到别的。")
            return 2
        ok = demo.store.delete_profile(args.delete_profile)
        print("已删除档案「%s」" % args.delete_profile if ok else "没有这个档案：%s" % args.delete_profile)
        return 0 if ok else 2
    if args.import_path:
        demo.import_file(args.import_path)
        return 0
    if args.export_path:
        demo.export_current(args.export_path, with_audio=args.export_audio)
        return 0
    if args.test_wav:
        if not demo.baseline:
            print("还没建立基线：先用 --wav-dir 导入样本，或交互模式录音。")
            return 2
        print(demo.score_wav(args.test_wav))
        return 0
    if args.wav_dir:
        return demo.run_import()
    if args.fetch:
        return demo.run_fetch(int(args.fetch))
    return demo.run_interactive()


if __name__ == "__main__":
    raise SystemExit(main())
