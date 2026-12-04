"""音频输入抽象：文件回放（FileSource）与 USB 麦克风采集（MicSource）。

统一契约：始终产出 16 kHz、单声道、float32、归一化到 [-1, 1] 的定长块，
块长由触发器的帧长决定（默认 30 ms = 480 采样）。上游只关心块序列，
不关心数据来自 wav 还是 arecord。

麦克风路径优先用 arecord 子进程（不引入额外 Python 依赖），
可选 sounddevice 后端（需要单独 pip 安装 sounddevice）。
"""
from __future__ import annotations

import glob as globlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
SUPPORTED_SUFFIXES = (".wav", ".flac", ".ogg")


class AudioSourceError(RuntimeError):
    """音频输入不可用（文件缺失、设备忙、arecord 缺失等）。"""


def _to_float32_mono(data: np.ndarray) -> np.ndarray:
    """任意 shape 的音频数组转 float32 单声道并归一化到 [-1, 1]。"""
    samples = np.asarray(data)
    if samples.ndim == 2:
        samples = samples.mean(axis=1)  # (n, channels) -> (n,)
    elif samples.ndim > 2:
        raise AudioSourceError("不支持的音频维度: shape=%s" % (samples.shape,))
    if samples.dtype.kind in ("i", "u"):
        info = np.iinfo(samples.dtype)
        scale = float(max(abs(info.min), info.max))
        samples = samples.astype(np.float32) / scale
    else:
        samples = samples.astype(np.float32, copy=False)
    samples = np.nan_to_num(samples, nan=0.0, posinf=1.0, neginf=-1.0)
    return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)


def resample_linear(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """线性插值重采样；只用于把素材对齐到 16 kHz，不用于生产级音质变换。"""
    if src_rate == dst_rate or len(samples) == 0:
        return samples.astype(np.float32, copy=False)
    duration = float(len(samples)) / float(src_rate)
    out_len = max(1, int(round(duration * dst_rate)))
    src_pos = np.linspace(0.0, float(len(samples) - 1), out_len, dtype=np.float64)
    out = np.interp(src_pos, np.arange(len(samples), dtype=np.float64), samples.astype(np.float64))
    return out.astype(np.float32)


def load_wav_16k_mono(path: str) -> np.ndarray:
    """读取 wav 并转 16 kHz 单声道 float32；供 FileSource 与 --selftest 共用。"""
    try:
        import soundfile as sf  # 依赖在函数内导入，保证无 soundfile 环境仍可 py_compile
    except Exception as exc:  # pragma: no cover
        raise AudioSourceError(
            "缺少 soundfile，无法读取 wav：%s（pip install --user soundfile）" % exc
        ) from exc
    try:
        data, rate = sf.read(str(path), dtype="float32", always_2d=False)
    except Exception as exc:
        raise AudioSourceError("读取音频失败 %s: %s" % (path, exc)) from exc
    samples = _to_float32_mono(data)
    if int(rate) != SAMPLE_RATE:
        logger.info("重采样 %s: %d Hz -> %d Hz", Path(path).name, int(rate), SAMPLE_RATE)
        samples = resample_linear(samples, int(rate), SAMPLE_RATE)
    return samples


def _discover_files(pattern: str, max_files: Optional[int] = None) -> List[str]:
    """展开 audio.input：通配符 / 目录 / 单文件。"""
    expanded = os.path.expandvars(os.path.expanduser(str(pattern)))
    if any(ch in expanded for ch in "*?["):
        files = sorted(globlib.glob(expanded))
    else:
        target = Path(expanded)
        if target.is_dir():
            files = sorted(str(p) for p in target.iterdir() if p.is_file())
        else:
            files = [str(target)]
    files = [str(Path(p).resolve()) for p in files if Path(p).is_file()]
    files = [p for p in files if Path(p).suffix.lower() in SUPPORTED_SUFFIXES]
    if max_files is not None:
        files = files[: max(0, int(max_files))]
    return files


class AudioSource:
    """音频输入基类：子类实现 iter_blocks()；块长固定、float32 单声道。"""

    def __init__(self, sample_rate: int, block_samples: int) -> None:
        if sample_rate != SAMPLE_RATE:
            raise AudioSourceError("采样率必须为 %d，当前 %d" % (SAMPLE_RATE, sample_rate))
        if block_samples <= 0:
            raise AudioSourceError("block_samples 必须为正数")
        self.sample_rate = SAMPLE_RATE
        self.block_samples = int(block_samples)
        self._closed = False

    def iter_blocks(self, stop_event: Optional[threading.Event] = None) -> Iterator[np.ndarray]:
        raise NotImplementedError

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> "AudioSource":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class FileSource(AudioSource):
    """循环读取一个或多个 wav，重采样为 16 kHz 单声道，按帧长切块。

    realtime=True 时按音频时间节奏 sleep，用于演示（接近实时）；
    --once 批处理模式取 loop=False、realtime=False，尽快跑完。
    """

    def __init__(
        self,
        pattern: str,
        sample_rate: int = SAMPLE_RATE,
        block_samples: int = 480,
        loop: bool = True,
        realtime: bool = False,
        max_files: Optional[int] = None,
    ) -> None:
        super().__init__(sample_rate, block_samples)
        self.pattern = str(pattern)
        self.loop = bool(loop)
        self.realtime = bool(realtime)
        self.files = _discover_files(self.pattern, max_files=max_files)
        if not self.files:
            raise AudioSourceError(
                "audio.input 未匹配到可读音频：%s（支持 %s）"
                % (self.pattern, "/".join(SUPPORTED_SUFFIXES))
            )
        self.current_file: Optional[str] = None

    def iter_blocks(self, stop_event: Optional[threading.Event] = None) -> Iterator[np.ndarray]:
        budget = time.monotonic()
        fed_samples = 0
        while not self._closed:
            for path in self.files:
                self.current_file = path
                samples = load_wav_16k_mono(path)
                padded = self._pad_to_block(samples)
                for start in range(0, len(padded), self.block_samples):
                    if self._closed or (stop_event is not None and stop_event.is_set()):
                        return
                    block = padded[start : start + self.block_samples]
                    if self.realtime:
                        target = budget + float(fed_samples) / self.sample_rate
                        delay = target - time.monotonic()
                        if delay > 0:
                            time.sleep(delay)
                    fed_samples += len(block)
                    yield np.ascontiguousarray(block, dtype=np.float32)
            if not self.loop:
                return

    def _pad_to_block(self, samples: np.ndarray) -> np.ndarray:
        """末尾补零到整块，保证触发器收到定长帧。"""
        if len(samples) == 0:
            return np.zeros(self.block_samples, dtype=np.float32)
        remainder = len(samples) % self.block_samples
        if remainder == 0:
            return samples
        pad = self.block_samples - remainder
        return np.concatenate([samples, np.zeros(pad, dtype=np.float32)])


class MicSource(AudioSource):
    """从 ALSA 采集设备（默认 hw:1,0）实时采集 16 kHz 单声道。

    arecord 后端：arecord -q -t raw -f S16_LE -r 16000 -c 1 -D hw:1,0，
    读 stdout 的 s16le 字节并归一化；进程异常/设备忙给出明确报错。
    sounddevice 后端：RawInputStream，用于 arecord 不可用或需要换设备的场景。
    """

    def __init__(
        self,
        device: str = "hw:1,0",
        sample_rate: int = SAMPLE_RATE,
        block_samples: int = 480,
        backend: str = "arecord",
        arecord_bin: str = "arecord",
    ) -> None:
        super().__init__(sample_rate, block_samples)
        self.device = str(device)
        self.backend = str(backend)
        self.arecord_bin = arecord_bin
        self._process: Optional[subprocess.Popen] = None
        self._proc_lock = threading.Lock()

    # ---------- arecord 后端 ----------

    def _iter_arecord(self, stop_event: Optional[threading.Event]) -> Iterator[np.ndarray]:
        binary = shutil.which(self.arecord_bin)
        if not binary:
            raise AudioSourceError(
                "未找到 %s：请安装 alsa-utils（sudo apt install alsa-utils），"
                "或把 audio.mic_backend 改为 sounddevice" % self.arecord_bin
            )
        cmd = [
            binary,
            "-q",
            "-t",
            "raw",
            "-f",
            "S16_LE",
            "-r",
            str(self.sample_rate),
            "-c",
            "1",
            "-D",
            self.device,
        ]
        logger.info("启动麦克风采集: %s", " ".join(cmd))
        # stderr 落到临时文件：既避免 PIPE 写满阻塞 arecord，又能在中断时给出 ALSA 原因
        stderr_file = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                bufsize=0,
            )
        except OSError as exc:
            stderr_file.close()
            raise AudioSourceError("启动 arecord 失败: %s" % exc) from exc
        with self._proc_lock:
            self._process = proc
        block_bytes = self.block_samples * 2  # s16le 单声道
        try:
            while not self._closed and (stop_event is None or not stop_event.is_set()):
                data = self._read_exact(proc, block_bytes)
                if not data or len(data) < block_bytes:
                    if self._closed or (stop_event is not None and stop_event.is_set()):
                        return
                    err = self._read_stderr(stderr_file)
                    raise AudioSourceError(
                        "arecord 采集中断（device=%s）：%s" % (self.device, err or "无 stderr 输出")
                    )
                samples = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
                yield np.ascontiguousarray(np.clip(samples, -1.0, 1.0), dtype=np.float32)
        finally:
            self._terminate(proc)
            stderr_file.close()

    @staticmethod
    def _read_exact(proc: subprocess.Popen, nbytes: int) -> bytes:
        chunks = bytearray()
        assert proc.stdout is not None
        while len(chunks) < nbytes:
            try:
                piece = proc.stdout.read(nbytes - len(chunks))
            except (OSError, ValueError):
                break
            if not piece:
                break
            chunks.extend(piece)
        return bytes(chunks)

    @staticmethod
    def _read_stderr(handle: Any) -> str:
        try:
            handle.seek(0)
            data = handle.read()
        except (OSError, ValueError):
            return ""
        return data.decode("utf-8", errors="replace").strip()[-2000:]

    def _terminate(self, proc: subprocess.Popen) -> None:
        with self._proc_lock:
            if self._process is proc:
                self._process = None
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    # ---------- sounddevice 后端 ----------

    def _iter_sounddevice(self, stop_event: Optional[threading.Event]) -> Iterator[np.ndarray]:
        try:
            import sounddevice as sd  # 可选依赖，函数内导入
        except Exception as exc:  # pragma: no cover
            raise AudioSourceError(
                "缺少 sounddevice：pip install --user sounddevice；"
                "或把 audio.mic_backend 改回 arecord（%s）" % exc
            ) from exc
        device: object = self.device
        try:
            device = int(self.device)
        except (TypeError, ValueError):
            pass
        logger.info("启动 sounddevice 采集: device=%s", device)
        try:
            stream = sd.RawInputStream(
                samplerate=self.sample_rate,
                blocksize=self.block_samples,
                device=device,
                channels=1,
                dtype="int16",
            )
        except Exception as exc:
            raise AudioSourceError("打开采集设备失败 device=%s: %s" % (device, exc)) from exc
        with stream:
            while not self._closed and (stop_event is None or not stop_event.is_set()):
                try:
                    data, _overflow = stream.read(self.block_samples)
                except Exception as exc:
                    raise AudioSourceError("sounddevice 读取失败: %s" % exc) from exc
                samples = np.frombuffer(bytes(data), dtype="<i2").astype(np.float32) / 32768.0
                yield np.ascontiguousarray(np.clip(samples, -1.0, 1.0), dtype=np.float32)

    def iter_blocks(self, stop_event: Optional[threading.Event] = None) -> Iterator[np.ndarray]:
        if self.backend == "sounddevice":
            yield from self._iter_sounddevice(stop_event)
        else:
            yield from self._iter_arecord(stop_event)

    def close(self) -> None:
        super().close()
        with self._proc_lock:
            proc = self._process
            self._process = None
        if proc is not None:
            self._terminate(proc)


def make_source(
    audio_cfg: object,
    block_samples: int,
    max_files: Optional[int] = None,
    loop: Optional[bool] = None,
    realtime: Optional[bool] = None,
) -> AudioSource:
    """按配置构造音频源；--once 通过 max_files=1/loop=False 只处理一个文件。"""
    source = str(getattr(audio_cfg, "source", "file")).lower()
    sample_rate = int(getattr(audio_cfg, "sample_rate", SAMPLE_RATE))
    if source == "mic":
        return MicSource(
            device=str(getattr(audio_cfg, "device", "hw:1,0")),
            sample_rate=sample_rate,
            block_samples=block_samples,
            backend=str(getattr(audio_cfg, "mic_backend", "arecord")),
        )
    if source != "file":
        raise AudioSourceError("不支持的 audio.source: %s（仅 file / mic）" % source)
    use_loop = getattr(audio_cfg, "loop", True) if loop is None else loop
    use_realtime = getattr(audio_cfg, "realtime", False) if realtime is None else realtime
    return FileSource(
        pattern=str(getattr(audio_cfg, "input", "")),
        sample_rate=sample_rate,
        block_samples=block_samples,
        loop=bool(use_loop),
        realtime=bool(use_realtime),
        max_files=max_files,
    )
