"""AES-256-GCM 加密缓存：音频片段与待上报事件落盘，7 天滚动清理。

安全约束（architecture.md C-05/C-06）：
- 所有落盘内容（片段 wav、断线事件 JSON）均以 AES-256-GCM 加密，
  文件格式为 MAGIC(5B) + nonce(12B) + ciphertext(含 16B tag)；
- 密钥只从环境变量读取（默认 WSCF_CACHE_KEY），不写日志、不落盘、不打印；
  缺失或长度不符时拒绝启动并给出明确报错；
- 目录权限 0700、文件 0600，密钥长度 32 字节（64 位十六进制最稳妥）；
- clip_ref 保持 api-contract §3.2 的 {box_id}/{yyyymmdd}/{hhmmss}_{seq}.wav 形式，
  磁盘文件为 clip_ref + ".enc"。

本模块只负责“安全保存与清理”，不做上传与识别。
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import logging
import os
import re
import tempfile
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

MAGIC = b"WSCF1"
NONCE_SIZE = 12
KEY_SIZE = 32
SAFE_BOX_RE = re.compile(r"[^0-9A-Za-z._-]")
SAFE_ID_RE = re.compile(r"[^0-9A-Za-z._-]")


class CacheError(RuntimeError):
    """缓存读写失败（磁盘、权限、损坏、密钥不匹配等）。"""


class CacheKeyError(CacheError):
    """缓存密钥缺失或非法；属于启动期致命错误。"""


def parse_key(raw: str) -> bytes:
    """把环境变量值解析为 32 字节密钥。

    支持：64 位十六进制（推荐）、32 字节 base64、32 字节原始字符串。
    长度不符直接报错，不做哈希/截断，避免“以为有密钥其实被静默降级”。
    """
    text = str(raw or "").strip()
    if not text:
        raise CacheKeyError("缓存密钥为空")
    if len(text) == KEY_SIZE * 2 and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return bytes.fromhex(text)
    # 标准 base64 与 urlsafe base64 都尝试；两种都只在解析出恰好 32 字节时采用
    for altchars in (None, b"-_"):
        try:
            decoded = base64.b64decode(text.encode("ascii"), altchars=altchars, validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError):
            continue
        if len(decoded) == KEY_SIZE:
            return decoded
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) == KEY_SIZE:
        logger.warning("缓存密钥使用 32 字节原始字符串形式；建议改用 64 位十六进制")
        return raw_bytes
    raise CacheKeyError(
        "缓存密钥长度非法：解析后需为 %d 字节（当前输入长度 %d 字符）。"
        "请使用 64 位十六进制，例如：python3 -c 'import secrets; print(secrets.token_hex(32))'"
        % (KEY_SIZE, len(text))
    )


def load_key_from_env(env_name: str) -> bytes:
    """从环境变量读取并解析密钥；缺失时给出可执行的修复提示。"""
    value = os.environ.get(str(env_name))
    if value is None or not str(value).strip():
        raise CacheKeyError(
            "环境变量 %s 未设置：边缘缓存使用 AES-256-GCM，禁止无密钥启动。\n"
            "生成密钥：python3 -c 'import secrets; print(secrets.token_hex(32))'\n"
            "写入（权限 600）：mkdir -p ~/.config/wscf && chmod 700 ~/.config/wscf &&\n"
            "  printf 'WSCF_CACHE_KEY=%%s\\n' \"$KEY\" > ~/.config/wscf/edge.env\n"
            "systemd 单元需配置 EnvironmentFile=-/home/uw/.config/wscf/edge.env；"
            "手动运行时先 export %s=<64 位十六进制>。" % (env_name, env_name)
        )
    return parse_key(value)


def _require_aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as exc:  # pragma: no cover
        raise CacheKeyError(
            "缺少 cryptography，无法使用 AES-256-GCM：%s\n"
            "Ubuntu 22.04 可装系统包：sudo apt install python3-cryptography；"
            "或 pip install --user cryptography" % exc
        ) from exc
    return AESGCM


@dataclass
class ClipResult:
    """一次片段落盘的结果。"""

    clip_ref: str
    path: Path
    duration_ms: int
    size_bytes: int


class Cache:
    """加密缓存目录；线程内单实例使用（主循环单线程）。"""

    def __init__(
        self,
        directory: str,
        retain_days: int = 7,
        key_env: str = "WSCF_CACHE_KEY",
        max_outbox: int = 500,
    ) -> None:
        if int(retain_days) < 1:
            raise CacheError("cache.retain_days 必须 >= 1")
        self.root = Path(os.path.expanduser(os.path.expandvars(str(directory)))).resolve()
        self.retain_days = int(retain_days)
        self.key_env = str(key_env)
        self.max_outbox = max(1, int(max_outbox))
        self.key = load_key_from_env(self.key_env)
        aesgcm_cls = _require_aesgcm()
        self._aesgcm = aesgcm_cls(self.key)

        self.clips_dir = self.root / "clips"
        self.outbox_dir = self.root / "outbox"
        try:
            for path in (self.root, self.clips_dir, self.outbox_dir):
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            for path in (self.root, self.clips_dir, self.outbox_dir):
                try:
                    path.chmod(0o700)
                except OSError:
                    pass
        except OSError as exc:
            raise CacheError("无法创建缓存目录 %s: %s" % (self.root, exc)) from exc
        logger.info("加密缓存就绪: dir=%s retain_days=%d key_env=%s", self.root, self.retain_days, self.key_env)
        purged = self.purge_expired()
        if purged:
            logger.info("启动清理过期缓存文件 %d 个", purged)

    # ---------- 加密原语 ----------

    def _encrypt(self, plaintext: bytes, aad: bytes) -> bytes:
        nonce = os.urandom(NONCE_SIZE)
        ciphertext = self._aesgcm.encrypt(nonce, plaintext, aad)
        return MAGIC + nonce + ciphertext

    def _decrypt(self, blob: bytes, aad: bytes, source: str) -> bytes:
        if len(blob) < len(MAGIC) + NONCE_SIZE + 16 or not blob.startswith(MAGIC):
            raise CacheError("缓存文件格式非法（magic/nonce/tag 缺失）: %s" % source)
        nonce = blob[len(MAGIC) : len(MAGIC) + NONCE_SIZE]
        ciphertext = blob[len(MAGIC) + NONCE_SIZE :]
        try:
            return self._aesgcm.decrypt(nonce, ciphertext, aad)
        except Exception as exc:
            raise CacheError(
                "缓存解密失败（密钥不匹配或文件被篡改/损坏）: %s（%s）" % (source, exc)
            ) from exc

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                tmp.chmod(0o600)
            except OSError:
                pass
            os.replace(str(tmp), str(path))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # ---------- 音频片段 ----------

    def save_clip(self, samples, sample_rate: int, box_id: str, ts_ms: int) -> ClipResult:
        """把 float32 单声道片段编码为 PCM16 wav，AES-GCM 加密后落盘。"""
        import numpy as np  # 延迟导入，缓存模块可在无 numpy 环境做密钥/outbox 自检

        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim != 1:
            raise CacheError("save_clip 只接受单声道一维数组，收到 shape=%s" % (audio.shape,))
        if int(sample_rate) <= 0:
            raise CacheError("sample_rate 必须为正数")
        if audio.size == 0:
            raise CacheError("拒绝保存空片段")
        clip_ref, path = self._allocate_clip_path(box_id, ts_ms)
        plaintext = self._encode_wav(audio, int(sample_rate))
        ciphertext = self._encrypt(plaintext, clip_ref.encode("utf-8"))
        try:
            self._atomic_write(path, ciphertext)
        except OSError as exc:
            raise CacheError("写入加密片段失败 %s: %s" % (path, exc)) from exc
        duration_ms = int(round(audio.size * 1000.0 / int(sample_rate)))
        logger.info("片段落盘: clip_ref=%s duration=%d ms size=%d B", clip_ref, duration_ms, len(ciphertext))
        return ClipResult(clip_ref=clip_ref, path=path, duration_ms=duration_ms, size_bytes=len(ciphertext))

    def load_clip(self, clip_ref: str) -> Tuple[Any, int]:
        """解密并读取片段，返回 (float32 ndarray, sample_rate)；用于自检/取证。"""
        import numpy as np

        path = self._clip_path(clip_ref)
        if not path.is_file():
            raise CacheError("片段不存在: %s（%s）" % (clip_ref, path))
        blob = path.read_bytes()
        plaintext = self._decrypt(blob, clip_ref.encode("utf-8"), str(path))
        try:
            with wave.open(io.BytesIO(plaintext), "rb") as handle:
                channels = handle.getnchannels()
                width = handle.getsampwidth()
                rate = handle.getframerate()
                frames = handle.readframes(handle.getnframes())
        except (wave.Error, EOFError) as exc:
            raise CacheError("片段 wav 解码失败 %s: %s" % (path, exc)) from exc
        if channels != 1 or width != 2:
            raise CacheError("片段 wav 非 16-bit 单声道: channels=%d width=%d" % (channels, width))
        audio = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        return audio, int(rate)

    def delete_clip(self, clip_ref: str) -> bool:
        path = self._clip_path(clip_ref)
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise CacheError("删除片段失败 %s: %s" % (path, exc)) from exc

    def _clip_path(self, clip_ref: str) -> Path:
        ref = str(clip_ref or "").strip()
        if not ref or Path(ref).is_absolute() or ".." in Path(ref).parts:
            raise CacheError("非法 clip_ref: %r" % clip_ref)
        if Path(ref).suffix.lower() != ".wav":
            raise CacheError("clip_ref 必须以 .wav 结尾: %r" % clip_ref)
        candidate = (self.clips_dir / ref).resolve()
        root = self.clips_dir.resolve()
        if candidate != root and not str(candidate).startswith(str(root) + os.sep):
            raise CacheError("clip_ref 越出缓存目录: %r" % clip_ref)
        return candidate.with_name(candidate.name + ".enc")

    def _allocate_clip_path(self, box_id: str, ts_ms: int) -> Tuple[str, Path]:
        safe_box = SAFE_BOX_RE.sub("_", str(box_id or "BOX"))[:40] or "BOX"
        moment = datetime.fromtimestamp(int(ts_ms) / 1000.0)
        relative_dir = "%s/%s" % (safe_box, moment.strftime("%Y%m%d"))
        stem = moment.strftime("%H%M%S")
        for seq in range(1, 1000):
            ref = "%s/%s_%03d.wav" % (relative_dir, stem, seq)
            path = (self.clips_dir / ref).with_name(Path(ref).name + ".enc")
            if not path.exists():
                return ref, path
        raise CacheError("同一秒内片段序号耗尽（>999）: %s/%s" % (relative_dir, stem))

    @staticmethod
    def _encode_wav(samples, sample_rate: int) -> bytes:
        import numpy as np

        clipped = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
        pcm = np.round(clipped * 32767.0).astype("<i2")
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(int(sample_rate))
            handle.writeframes(pcm.tobytes())
        return buffer.getvalue()

    # ---------- 断线事件 outbox ----------

    def save_outbox(self, event: Dict[str, object]) -> Path:
        """把上报失败的事件加密暂存，等待网络恢复后重发。"""
        try:
            event_id = str(event.get("event_id") or "")
            ts_ms = int(event.get("ts") or int(time.time() * 1000))
        except (TypeError, ValueError) as exc:
            raise CacheError("事件缺少可用的 event_id/ts: %s" % exc) from exc
        safe_id = SAFE_ID_RE.sub("_", event_id)[:80] or "event"
        filename = "%013d-%s.json.enc" % (max(0, ts_ms), safe_id)
        path = self.outbox_dir / filename
        plaintext = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ciphertext = self._encrypt(plaintext, path.stem.encode("utf-8"))
        try:
            self._atomic_write(path, ciphertext)
        except OSError as exc:
            raise CacheError("写入 outbox 失败 %s: %s" % (path, exc)) from exc
        logger.warning("事件已进入离线缓存: %s", path.name)
        self._trim_outbox()
        return path

    def _trim_outbox(self) -> None:
        files = sorted(self.outbox_dir.glob("*.json.enc"))
        overflow = len(files) - self.max_outbox
        if overflow <= 0:
            return
        for path in files[:overflow]:
            try:
                path.unlink()
                logger.warning("outbox 超过上限 %d，丢弃最旧事件: %s", self.max_outbox, path.name)
            except OSError:
                pass

    def load_outbox(self) -> List[Tuple[Path, Dict[str, object]]]:
        """读取全部离线事件，按时间升序；损坏文件重命名为 .corrupt 并跳过。"""
        items: List[Tuple[Path, Dict[str, object]]] = []
        for path in sorted(self.outbox_dir.glob("*.json.enc")):
            try:
                blob = path.read_bytes()
                plaintext = self._decrypt(blob, path.stem.encode("utf-8"), str(path))
                event = json.loads(plaintext.decode("utf-8"))
                if not isinstance(event, dict):
                    raise ValueError("outbox 内容不是 JSON 对象")
                items.append((path, event))
            except (CacheError, ValueError, UnicodeDecodeError, OSError) as exc:
                logger.error("离线事件损坏，跳过并标记: %s（%s）", path.name, exc)
                try:
                    path.rename(path.with_suffix(path.suffix + ".corrupt"))
                except OSError:
                    pass
        return items

    def delete_outbox(self, path: Path) -> None:
        try:
            Path(path).unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise CacheError("删除 outbox 失败 %s: %s" % (path, exc)) from exc

    @property
    def outbox_count(self) -> int:
        return len(list(self.outbox_dir.glob("*.json.enc")))

    # ---------- 滚动清理 ----------

    def purge_expired(self, now_ts: Optional[float] = None) -> int:
        """删除超过 retain_days 的片段与 outbox 文件，并清理空目录。"""
        now = float(now_ts if now_ts is not None else time.time())
        cutoff = now - self.retain_days * 86400.0
        removed = 0
        for base in (self.clips_dir, self.outbox_dir):
            if not base.exists():
                continue
            for path in base.rglob("*"):
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink()
                        removed += 1
                except OSError as exc:
                    logger.warning("清理缓存文件失败 %s: %s", path, exc)
            # 自底向上删除空目录（保留 clips/outbox 根）
            for path in sorted((p for p in base.rglob("*") if p.is_dir()), reverse=True):
                try:
                    if path != base and not any(path.iterdir()):
                        path.rmdir()
                except OSError:
                    pass
        if removed:
            logger.info("滚动清理：删除 %d 个超过 %d 天的缓存文件", removed, self.retain_days)
        return removed

    # ---------- 统计 ----------

    def stats(self) -> Dict[str, int]:
        clip_files = list(self.clips_dir.rglob("*.enc")) if self.clips_dir.exists() else []
        outbox_files = list(self.outbox_dir.glob("*.json.enc")) if self.outbox_dir.exists() else []
        return {
            "clips": len(clip_files),
            "clips_bytes": sum(p.stat().st_size for p in clip_files if p.is_file()),
            "outbox": len(outbox_files),
            "retain_days": self.retain_days,
        }
