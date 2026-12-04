#!/usr/bin/env python3
"""WSCF 边缘音频检测自诊断脚本：检查依赖/模型/配置/密钥/音频/中心，跑两段素材并判定。"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = Path.home() / ".config" / "wscf" / "edge.env"
DEFAULT_ANOMALY = "demo-inputs/audio/demo-anomaly.wav"
DEFAULT_NORMAL = "demo-inputs/audio/demo-normal.wav"
REQUIRED_MODULES = ("sherpa_onnx", "onnxruntime", "soundfile", "numpy")


def _bootstrap_interpreter() -> None:
    """若当前解释器缺依赖（典型原因：conda/venv 遮蔽系统 Python），自动换系统 python3 重跑。"""
    if os.environ.get("WSCF_REEXEC") == "1":
        return
    missing = [name for name in REQUIRED_MODULES if importlib.util.find_spec(name) is None]
    if not missing:
        return
    for candidate in ("/usr/bin/python3", "/usr/bin/python3.12", "/usr/bin/python3.10"):
        if not os.path.exists(candidate):
            continue
        if os.path.realpath(candidate) == os.path.realpath(sys.executable):
            continue
        probe = subprocess.run(
            [candidate, "-c", "import " + ", ".join(REQUIRED_MODULES)],
            capture_output=True,
        )
        if probe.returncode == 0:
            print("[提示] 当前解释器 %s 缺少依赖：%s" % (sys.executable, "、".join(missing)))
            print("[提示] 常见原因是 conda base 或 venv 遮蔽了系统 Python；自动改用 %s 重新执行\n" % candidate)
            os.execve(
                candidate,
                [candidate, os.path.abspath(__file__)] + sys.argv[1:],
                dict(os.environ, WSCF_REEXEC="1"),
            )
    print("[警告] %s 缺少依赖 %s，且没找到可用的系统 python3。" % (sys.executable, "、".join(missing)))
    print("        conda 用户可先 conda deactivate；或直接 /usr/bin/python3 scripts/audio_detect_test.py\n")


_bootstrap_interpreter()

CASE_TIMEOUT_S = 300.0
CENTER_TIMEOUT_S = 5.0
TABLE_MAX_CELL = 88


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class Check:
    """结果表的一行：检查项、期望、实际与结论（失败时附原因和修复命令）。"""

    item: str
    expected: str
    actual: str
    conclusion: str  # PASS / FAIL / SKIP / WARN（WARN 不阻塞执行）
    symptom: str = ""
    cause: str = ""
    commands: List[str] = field(default_factory=list)


@dataclass
class CaseResult:
    """单段音频的执行结果：退出码、耗时、原始输出与解析出的指标。"""

    name: str
    audio: str
    command: List[str]
    returncode: int
    duration_s: float
    stdout: str
    stderr: str
    metrics: Dict[str, Any]
    timed_out: bool = False


# ---------------------------------------------------------------------------
# 输出与表格
# ---------------------------------------------------------------------------


def _char_width(char: str) -> int:
    """返回单字符在等宽终端中的显示宽度（全角/宽字符按 2 计）。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _text_width(text: str) -> int:
    """按等宽终端显示宽度计算字符串宽度。"""
    return sum(_char_width(char) for char in str(text))


def _pad(text: str, width: int) -> str:
    """按显示宽度在右侧补空格。"""
    return str(text) + " " * max(0, width - _text_width(str(text)))


def _truncate(text: str, limit: int) -> str:
    """按显示宽度截断字符串并在末尾加省略号。"""
    text = str(text)
    if _text_width(text) <= limit:
        return text
    kept: List[str] = []
    width = 0
    for char in text:
        char_width = _char_width(char)
        if width + char_width > limit - 1:
            break
        kept.append(char)
        width += char_width
    return "".join(kept) + "…"


def print_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    """打印按中文显示宽度对齐的表格，超长单元格自动截断。"""
    prepared = [[_truncate(str(cell), TABLE_MAX_CELL) for cell in row] for row in rows]
    widths = [_text_width(str(header)) for header in headers]
    for row in prepared:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], _text_width(cell))
    print("  ".join(_pad(str(headers[index]), widths[index]) for index in range(len(headers))))
    print("  ".join("-" * widths[index] for index in range(len(headers))))
    for row in prepared:
        print("  ".join(_pad(row[index], widths[index]) for index in range(len(headers))))


def _section(title: str) -> None:
    """打印分节标题。"""
    print("\n== %s ==" % title)


def _print_command(command: str) -> None:
    """缩进打印一段可直接复制的多行命令。"""
    for line in str(command).splitlines() or [""]:
        print("    %s" % line)


def _print_failure(check: Check) -> None:
    """打印单项失败的实际状态、可能原因与可复制修复命令。"""
    print("\n[FAIL] %s" % check.item)
    print("  实际状态: %s" % check.actual)
    if check.cause:
        print("  可能原因: %s" % check.cause)
    if check.commands:
        print("  修复命令:")
        for command in check.commands:
            _print_command(command)


def _print_check_table(checks: List[Check]) -> None:
    """打印前置检查表，并逐项展开失败详情。"""
    rows = [[check.item, check.expected, check.actual, check.conclusion] for check in checks]
    print_table(["检查项", "期望", "实际", "结论"], rows)
    for check in checks:
        if check.conclusion == "FAIL":
            _print_failure(check)


def _ensure_utf8_output() -> None:
    """把标准输出/错误切到 UTF-8，避免 C locale 下中文输出报编码错误。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def resolve_input_path(value: str) -> Path:
    """解析用户路径：绝对路径直用，相对路径先按当前目录再按仓库根目录查找。"""
    expanded = Path(os.path.expandvars(str(value))).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    candidates = (Path.cwd() / expanded, REPO_ROOT / expanded)
    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()
    return candidates[0].resolve()


def _as_text(value: Any) -> str:
    """把子进程输出的 bytes/str 统一成字符串。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _shell_quote(value: str) -> str:
    """把命令参数转成可复制粘贴的 shell 片段。"""
    return shlex.quote(str(value))


_CONFIG_HELPER = r"""
import json
import sys

try:
    from edge.config import load_config
except Exception as exc:
    payload = {"error": "导入 edge.config 失败: %s: %s" % (type(exc).__name__, exc)}
else:
    try:
        cfg = load_config(sys.argv[1])
    except Exception as exc:
        payload = {"error": "%s: %s" % (type(exc).__name__, exc)}
    else:
        payload = {
            "center_url": cfg.center_url,
            "node_id": cfg.node_id,
            "box_id": cfg.box_id,
            "source_path": cfg.source_path,
            "base_dir": cfg.base_dir,
            "audio": {
                "source": cfg.audio.source,
                "input": cfg.audio.input,
                "loop": bool(cfg.audio.loop),
                "realtime": bool(cfg.audio.realtime),
                "sample_rate": int(cfg.audio.sample_rate),
            },
            "kws": {
                "enabled": bool(cfg.kws.enabled),
                "model_dir": cfg.kws.model_dir,
                "keywords": cfg.kws.keywords,
                "model_prefix": cfg.kws.model_prefix,
                "int8": bool(cfg.kws.int8),
                "keywords_threshold": float(cfg.kws.keywords_threshold),
            },
            "aed": {
                "enabled": bool(cfg.aed.enabled),
                "model": cfg.aed.model,
                "labels": cfg.aed.labels,
                "min_conf": float(cfg.aed.min_conf),
                "hop_ms": int(cfg.aed.hop_ms),
            },
            "cache": {"dir": cfg.cache.dir, "retain_days": int(cfg.cache.retain_days)},
            "crypto": {"key_env": cfg.crypto.key_env},
            "trigger": {
                "open_db": float(cfg.trigger.open_db),
                "close_db": float(cfg.trigger.close_db),
                "trigger_frames": int(cfg.trigger.trigger_frames),
            },
            "log": {"level": cfg.log.level},
        }

print(json.dumps(payload, ensure_ascii=False))
"""


def load_resolved_config(config_path: Path) -> Tuple[Optional[Dict[str, Any]], str]:
    """调用 edge.config 加载并校验 edge.yaml，返回解析后的配置字典或错误文本。"""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _CONFIG_HELPER, str(config_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "无法启动配置解析子进程: %s" % exc
    payload: Optional[Dict[str, Any]] = None
    for line in reversed(stdout.strip().splitlines()):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break
    if payload is None:
        detail = (stdout + "\n" + stderr).strip()
        return None, "edge.config 未返回可解析结果: %s" % _truncate(detail[-500:], 500)
    if payload.get("error"):
        return None, str(payload["error"])
    return payload, ""


# ---------------------------------------------------------------------------
# 前置检查
# ---------------------------------------------------------------------------


def check_python_deps() -> Check:
    """检查 sherpa_onnx/onnxruntime/soundfile/numpy 是否可导入。"""
    missing: List[str] = []
    found: List[str] = []
    for name in REQUIRED_MODULES:
        try:
            module = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - 依赖缺失必须转成检查结果
            missing.append("%s（%s）" % (name, type(exc).__name__))
        else:
            found.append("%s=%s" % (name, getattr(module, "__version__", "?")))
    if missing:
        return Check(
            "Python 依赖",
            "4 个模块均可 import",
            "缺失: " + "、".join(missing),
            "FAIL",
            symptom="deps",
            cause="边缘机未安装对应依赖、pip 装到了别的解释器，或 venv 未激活",
            commands=[
                "pip3 install --user -i https://pypi.tuna.tsinghua.edu.cn/simple sherpa-onnx onnxruntime soundfile numpy",
                "python3 -c \"import sherpa_onnx, onnxruntime, soundfile, numpy; print('deps ok')\"",
            ],
        )
    return Check("Python 依赖", "4 个模块均可 import", "、".join(found), "PASS")


def check_config(config_path: Path, cfg: Optional[Dict[str, Any]], config_error: str) -> Check:
    """检查 edge.yaml 是否存在并能被 edge.config 解析校验。"""
    if not config_path.is_file():
        return Check(
            "配置文件",
            "edge.yaml 存在且可解析",
            "文件不存在: %s" % config_path,
            "FAIL",
            symptom="config",
            cause="尚未从 edge.yaml.example 复制，或 --config/运行目录写错（edge.yaml 被 .gitignore 排除）",
            commands=[
                "cd ~/wscf && cp edge.yaml.example edge.yaml",
                "cd ~/wscf && python3 -m edge.main --config edge.yaml --selftest",
            ],
        )
    if cfg is None:
        return Check(
            "配置文件",
            "edge.yaml 存在且可解析",
            "解析/校验失败: %s" % _truncate(config_error, 220),
            "FAIL",
            symptom="config",
            cause="YAML 语法/缩进错误、字段值未通过边缘配置校验，或缺少 PyYAML 依赖",
            commands=[
                "cd ~/wscf && python3 -c \"import yaml; yaml.safe_load(open('edge.yaml', encoding='utf-8')); print('YAML OK')\"",
                "pip3 install --user -i https://pypi.tuna.tsinghua.edu.cn/simple PyYAML",
                "cd ~/wscf && python3 -m edge.main --config edge.yaml --selftest",
                "cd ~/wscf && cp edge.yaml.example edge.yaml   # 最后手段：恢复默认配置后逐项改回",
            ],
        )
    return Check(
        "配置文件",
        "edge.yaml 存在且可解析",
        "解析成功：center_url=%s box_id=%s" % (cfg.get("center_url"), cfg.get("box_id")),
        "PASS",
    )


def _missing_files(paths: Sequence[Path]) -> List[Path]:
    """返回不存在或为空文件的路径列表。"""
    return [path for path in paths if not path.is_file() or path.stat().st_size <= 0]


MODEL_COMMANDS = [
    "rsync -av --progress xb@192.168.1.142:~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01 ~/wscf/models/",
    "rsync -av --progress xb@192.168.1.142:~/wscf/models/panns-cnn14-audioset ~/wscf/models/",
    "du -sh ~/wscf/models/*; ls -l ~/wscf/models/panns-cnn14-audioset/",
]


def check_kws_model(cfg: Dict[str, Any]) -> Check:
    """检查 KWS 模型目录、tokens.txt 与 encoder/decoder/joiner 是否齐全。"""
    kws = cfg.get("kws", {})
    if not kws.get("enabled", True):
        return Check("KWS 模型", "KWS 目录 + tokens.txt + 3 个 onnx", "已跳过（kws.enabled=false）", "SKIP")
    model_dir = Path(str(kws.get("model_dir", "")))
    prefix = str(kws.get("model_prefix", ""))
    suffix = ".int8.onnx" if kws.get("int8") else ".onnx"
    expected = [model_dir / "tokens.txt"] + [
        model_dir / ("%s-%s%s" % (part, prefix, suffix)) for part in ("encoder", "decoder", "joiner")
    ]
    if not model_dir.is_dir():
        return Check(
            "KWS 模型",
            "KWS 目录 + tokens.txt + 3 个 onnx",
            "目录不存在: %s" % model_dir,
            "FAIL",
            symptom="models",
            cause="模型未从中心机拷贝到 ~/wscf/models，或 kws.model_dir 配错/目录名不一致",
            commands=MODEL_COMMANDS,
        )
    missing = _missing_files(expected)
    if missing:
        return Check(
            "KWS 模型",
            "KWS 目录 + tokens.txt + 3 个 onnx",
            "目录存在，但缺失 %d 个文件: %s" % (len(missing), "、".join(path.name for path in missing)),
            "FAIL",
            symptom="models",
            cause="kws.model_prefix/int8 与目录内实际文件名不一致，或模型拷贝不完整（0 字节）",
            commands=MODEL_COMMANDS + [
                "grep -nE 'model_dir|model_prefix|int8' ~/wscf/edge.yaml",
                "ls -l ~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01 | head -20",
            ],
        )
    return Check(
        "KWS 模型",
        "KWS 目录 + tokens.txt + 3 个 onnx",
        "目录存在，tokens.txt 与 encoder/decoder/joiner 就绪",
        "PASS",
    )


def check_aed_model(cfg: Dict[str, Any]) -> Check:
    """检查声学事件模型是否就绪。

    现网引擎是 PANNs CNN14（onnxruntime 直连），需要三个文件：
      model.onnx            计算图（约 80 KB）
      model.onnx.data       外部权重（约 313 MB，必须与计算图同目录）
      class_labels_indices.csv  AudioSet 527 类标签
    旧引擎 CED（sherpa-onnx）只有 model.onnx + 标签，配置仍指向它时会给出迁移提示。
    """
    aed = cfg.get("aed", {})
    expectation = "PANNs model.onnx + model.onnx.data + class_labels_indices.csv"
    if not aed.get("enabled", True):
        return Check("AED 模型", expectation, "已跳过（aed.enabled=false）", "SKIP")
    model_path = Path(str(aed.get("model", "")))
    resolved_model: Optional[Path] = None
    if model_path.is_dir():
        for candidate in (model_path / "model.onnx", model_path / "model.int8.onnx"):
            if candidate.is_file() and candidate.stat().st_size > 0:
                resolved_model = candidate
                break
    elif model_path.is_file() and model_path.stat().st_size > 0:
        resolved_model = model_path
    labels_cfg = str(aed.get("labels") or "").strip()
    label_base = resolved_model.parent if resolved_model is not None else model_path.parent
    labels_path = Path(labels_cfg) if labels_cfg else label_base / "class_labels_indices.csv"

    missing: List[str] = []
    if resolved_model is None:
        missing.append("model.onnx")
    if not labels_path.is_file() or labels_path.stat().st_size <= 0:
        missing.append("class_labels_indices.csv")

    # PANNs 的权重在外部 data 文件里，缺了只有 80 KB 的计算图会加载失败
    still_ced = "ced" in str(model_path).lower()
    data_path = label_base / "model.onnx.data"
    has_external_data = data_path.is_file() and data_path.stat().st_size > 0
    if resolved_model is not None and not has_external_data and not still_ced:
        missing.append("model.onnx.data")

    if missing:
        return Check(
            "AED 模型",
            expectation,
            "缺失: %s（model=%s）" % ("、".join(missing), model_path),
            "FAIL",
            symptom="models",
            cause="PANNs 模型未拷贝完整（必须是 model.onnx + model.onnx.data 两个文件），或 aed.model 路径配错",
            commands=MODEL_COMMANDS + [
                "grep -nE 'model:|labels:' ~/wscf/edge.yaml",
                "ls -l ~/wscf/models/panns-cnn14-audioset/",
            ],
        )

    if still_ced:
        return Check(
            "AED 模型",
            expectation,
            "当前仍指向旧 CED 模型（%s）；CED 玻璃召回仅 27–36%%，建议换 PANNs" % model_path.name,
            "WARN",
            symptom="models",
            cause="配置未从 CED 迁移到 PANNs（见 ADR-0006）",
            commands=[
                "grep -n 'model:' ~/wscf/edge.yaml",
                "ls -l ~/wscf/models/panns-cnn14-audioset/",
            ],
        )

    size_mb = (resolved_model.stat().st_size + data_path.stat().st_size) / 1048576.0  # type: ignore[union-attr]
    return Check(
        "AED 模型",
        expectation,
        "就绪：PANNs 计算图 + 权重（合计 %.0f MB）与 %s" % (size_mb, labels_path.name),
        "PASS",
    )


# 当前词表 227 条（2026-11-26 从 17 条扩容，见 ADR-0007）；低于该数量视为词表被回退
KEYWORD_EXPECTED_MIN = 200

KEYWORD_COMMANDS = [
    "cd ~/wscf && wc -l config/keywords.zh.txt      # 期望 227 条",
    "cd ~/wscf && git checkout -- config/keywords.zh.txt   # 从仓库恢复词表",
    "cd ~/wscf && grep -c ' @' config/keywords.zh.txt",
    "cd ~/wscf && head -3 config/keywords.zh.txt",
    "head -5 ~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/tokens.txt",
]


def check_keywords(cfg: Dict[str, Any]) -> Check:
    """检查关键词文件存在、非空，并逐 token 对照模型 tokens.txt 校验。"""
    kws = cfg.get("kws", {})
    if not kws.get("enabled", True):
        return Check("关键词文件", "config/keywords.zh.txt 存在且非空", "已跳过（kws.enabled=false）", "SKIP")
    path = Path(str(kws.get("keywords", "")))
    if not path.is_file():
        return Check(
            "关键词文件",
            "config/keywords.zh.txt 存在且非空",
            "文件不存在: %s" % path,
            "FAIL",
            symptom="keywords",
            cause="词表被删除/移动，或 kws.keywords 路径配错",
            commands=KEYWORD_COMMANDS,
        )
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return Check(
            "关键词文件",
            "config/keywords.zh.txt 存在且非空",
            "读取失败: %s" % exc,
            "FAIL",
            symptom="keywords",
            cause="文件不是 UTF-8 编码或权限不足",
            commands=KEYWORD_COMMANDS,
        )
    entries = [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not entries:
        return Check(
            "关键词文件",
            "config/keywords.zh.txt 存在且非空",
            "文件为空或只有注释: %s" % path,
            "FAIL",
            symptom="keywords",
            cause="词表被清空，KWS 无法加载",
            commands=KEYWORD_COMMANDS,
        )
    tokens_path = Path(str(kws.get("model_dir", ""))) / "tokens.txt"
    token_set = set()
    if tokens_path.is_file():
        try:
            for row in tokens_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = row.split()
                if parts:
                    token_set.add(parts[0])
        except OSError:
            token_set = set()
    bad: List[Tuple[int, str]] = []
    if token_set:
        for line_no, line in enumerate(raw.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            pinyin_part = stripped.split("@", 1)[0].strip()
            for token in pinyin_part.split():
                if token not in token_set:
                    bad.append((line_no, token))
    if bad:
        first = "、".join("第 %d 行 %r" % (line_no, token) for line_no, token in bad[:3])
        return Check(
            "关键词文件",
            "config/keywords.zh.txt 存在且非空",
            "%d 条关键词，%d 个 token 不在 tokens.txt: %s" % (len(entries), len(bad), first),
            "FAIL",
            symptom="keywords",
            cause="拼音 token 拼写错误（应为声母+带调韵母分开，如 j iù m ìng @救命，不是 jiuming/jiu4ming）",
            commands=KEYWORD_COMMANDS,
        )
    actual = "%d 条，token 全部命中 tokens.txt" % len(entries) if token_set else "%d 条（tokens.txt 不可读，未做 token 校验）" % len(entries)
    expectation = "config/keywords.zh.txt 存在、非空、token 合法，且不少于 %d 条" % KEYWORD_EXPECTED_MIN
    if len(entries) < KEYWORD_EXPECTED_MIN:
        return Check(
            "关键词文件",
            expectation,
            "%s；但只有 %d 条（期望 >= %d，可能是词表被回退到旧版 17 条）" % (actual, len(entries), KEYWORD_EXPECTED_MIN),
            "WARN",
            symptom="keywords",
            cause="词表条数不足，覆盖面下降；确认 config/keywords.zh.txt 是否为最新版",
            commands=KEYWORD_COMMANDS,
        )
    return Check("关键词文件", expectation, actual, "PASS")


def read_env_file(path: Path) -> Dict[str, str]:
    """读取 KEY=VALUE 形式的 env 文件，忽略注释、export 前缀与引号。"""
    result: Dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].strip()
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


def _describe_key_state(value: str) -> str:
    """描述单个密钥来源的状态（未设置/64 位 hex/长度格式不符）。"""
    if not value:
        return "未设置"
    if _HEX64.match(value):
        return "64 位 hex"
    return "长度/格式不符（%d 字符）" % len(value)


def check_cache_key(cfg: Optional[Dict[str, Any]]) -> Tuple[Check, str, Optional[str]]:
    """检查缓存密钥来自环境变量或 edge.env 且为 64 位十六进制，返回可用密钥。"""
    name = "WSCF_CACHE_KEY"
    if cfg:
        name = str(cfg.get("crypto", {}).get("key_env") or name)
    env_value = os.environ.get(name, "").strip()
    file_values = read_env_file(ENV_FILE)
    file_value = file_values.get(name, "").strip()
    env_ok = bool(_HEX64.match(env_value))
    file_ok = bool(_HEX64.match(file_value))
    selected = env_value if env_ok else (file_value if file_ok else None)
    actual = "环境变量 %s: %s；~/.config/wscf/edge.env: %s" % (
        name,
        _describe_key_state(env_value),
        _describe_key_state(file_value),
    )
    if selected:
        if file_ok and ENV_FILE.is_file():
            mode = ENV_FILE.stat().st_mode & 0o777
            if mode & 0o077:
                actual += "（建议 chmod 600，当前 %o）" % mode
        return Check("缓存密钥", "环境变量或 edge.env 中 %s 为 64 位 hex" % name, actual, "PASS"), name, selected
    commands = [
        "mkdir -p ~/.config/wscf",
        "python3 -c \"import secrets; print('%s=' + secrets.token_hex(32))\" > ~/.config/wscf/edge.env" % name,
        "chmod 600 ~/.config/wscf/edge.env",
        "set -a; . ~/.config/wscf/edge.env; set +a; python3 -c \"import os; print(len(os.environ['%s']))\"   # 期望 64" % name,
        "rm -rf ~/wscf/data/cache/*   # 换密钥后旧密文无法解密，确认不需要旧片段再执行",
    ]
    return (
        Check(
            "缓存密钥",
            "环境变量或 edge.env 中 %s 为 64 位 hex" % name,
            actual,
            "FAIL",
            symptom="key",
            cause="尚未生成密钥、edge.env 未写该变量、systemd 未配置 EnvironmentFile，或密钥不是 32 字节",
            commands=commands,
        ),
        name,
        None,
    )


def _soundfile_module() -> Any:
    """延迟导入 soundfile，缺失时返回 None。"""
    try:
        return importlib.import_module("soundfile")
    except Exception:  # noqa: BLE001 - 缺失时由调用方转成检查结果
        return None


def _audio_fix_commands(path: Path) -> List[str]:
    """生成把指定音频转成 16 kHz 单声道的可复制命令。"""
    stem = re.sub(r"[^0-9A-Za-z_.-]+", "-", path.stem) or "audio"
    resample = (
        "python3 -c \"import soundfile as sf, numpy as np; d, sr = sf.read('%s', always_2d=True); "
        "m = d.mean(axis=1); n = int(round(len(m) * 16000.0 / sr)); "
        "sf.write('/tmp/%s-16k.wav', np.interp(np.arange(n) * sr / 16000.0, "
        "np.arange(len(m)), m).astype('float32'), 16000, subtype='PCM_16')\""
    ) % (path, stem)
    return [
        "ffmpeg -y -i '%s' -ar 16000 -ac 1 -sample_fmt s16 /tmp/%s-16k.wav" % (path, stem),
        resample,
        "python3 -c \"import soundfile as sf; print(sf.info('/tmp/%s-16k.wav'))\"   # 应为 16000 Hz / 1 ch" % stem,
        "# 演示素材也可在中心机重新生成：python3 scripts/make_demo_audio.py --force",
    ]


AUDIO_FILE_COMMANDS = [
    "cd ~/wscf && ls -l demo-inputs/audio/",
    "cd ~/wscf && python3 scripts/audio_detect_test.py --help",
    "# 在中心机执行（需要外网 TTS）：python3 scripts/make_demo_audio.py --force，生成后拷到边缘 ~/wscf/demo-inputs/audio/",
    "python3 -c \"import soundfile as sf; print(sf.info('demo-inputs/audio/demo-anomaly.wav'))\"",
]


def check_audio_file(path: Path, label: str) -> Check:
    """用 soundfile.info 检查音频存在且为 16 kHz 单声道。"""
    item = "%s音频" % label
    expected = "存在，16000 Hz / 1 ch"
    soundfile = _soundfile_module()
    if soundfile is None:
        return Check(
            item,
            expected,
            "缺少 soundfile，无法校验（见 Python 依赖项）",
            "FAIL",
            symptom="deps",
            cause="soundfile 未安装，无法读取 wav 头信息",
            commands=[
                "pip3 install --user -i https://pypi.tuna.tsinghua.edu.cn/simple soundfile",
                "python3 -c \"import soundfile; print(soundfile.__version__)\"",
            ],
        )
    if not path.is_file():
        return Check(
            item,
            expected,
            "文件不存在: %s" % path,
            "FAIL",
            symptom="audio",
            cause="演示素材未生成、--anomaly/--normal 路径写错，或被清理脚本删除",
            commands=AUDIO_FILE_COMMANDS,
        )
    try:
        info = soundfile.info(str(path))
    except Exception as exc:  # noqa: BLE001 - 损坏文件要转成检查结果
        return Check(
            item,
            expected,
            "无法读取音频信息: %s" % exc,
            "FAIL",
            symptom="audio",
            cause="文件损坏，或不是 wav/flac/ogg 有效音频",
            commands=AUDIO_FILE_COMMANDS,
        )
    samplerate = int(info.samplerate)
    channels = int(info.channels)
    duration = float(info.frames) / float(samplerate) if samplerate else 0.0
    size_mb = path.stat().st_size / 1048576.0
    actual = "%d Hz / %d ch / %.2f s / %.2f MB" % (samplerate, channels, duration, size_mb)
    if samplerate != 16000 or channels != 1 or info.frames <= 0:
        return Check(
            item,
            expected,
            actual + "（不匹配）",
            "FAIL",
            symptom="audio_format",
            cause="素材由手机/录音笔导出为 44.1/48 kHz 或立体声；KWS/AED 模型按 16 kHz 单声道训练",
            commands=_audio_fix_commands(path),
        )
    return Check(item, expected, actual, "PASS")


def _center_commands(center_url: str) -> List[str]:
    """生成中心不可达时的排查/修复命令。"""
    base = str(center_url).rstrip("/")
    return [
        "curl -sS -m 5 -i %s/v1/health" % base,
        "# 在中心机 192.168.1.142 执行：服务与端口",
        "systemctl status wscf-api --no-pager; ss -lntp | grep 8080",
        "# 在中心机执行：ufw 放行内网 8080",
        "sudo ufw status verbose",
        "sudo ufw allow from 192.168.1.0/24 to any port 8080 proto tcp",
        "sudo ufw reload",
        "# 在边缘机确认配置后重试",
        "grep -nE 'center_url|allow_public_ip' ~/wscf/edge.yaml",
        "cd ~/wscf && python3 scripts/audio_detect_test.py",
    ]


def check_center(cfg: Dict[str, Any], skip_center: bool) -> Check:
    """GET {center_url}/v1/health 校验 HTTP 200 且 data.ready=true（--skip-center 时跳过）。"""
    if skip_center:
        return Check("中心连通", "HTTP 200 且 ready=true", "已跳过（--skip-center 离线模式）", "SKIP")
    center_url = str(cfg.get("center_url", "")).rstrip("/")
    url = center_url + "/v1/health"
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "wscf-audio-test/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=CENTER_TIMEOUT_S) as response:
            code = int(response.getcode() or 0)
            body = response.read(65536)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(300).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读错误体失败不影响结论
            pass
        return Check(
            "中心连通",
            "HTTP 200 且 ready=true",
            "HTTP %s: %s" % (exc.code, _truncate(detail, 140)),
            "FAIL",
            symptom="center",
            cause="中心 API 返回错误（服务异常/路由不存在/内部错误）",
            commands=_center_commands(center_url),
        )
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return Check(
            "中心连通",
            "HTTP 200 且 ready=true",
            "连接失败: %s" % exc,
            "FAIL",
            symptom="center",
            cause="中心 wscf-api 未启动、ufw 未放行 8080、边缘到中心网络不通，或 center_url 配错",
            commands=_center_commands(center_url),
        )
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError) as exc:
        return Check(
            "中心连通",
            "HTTP 200 且 ready=true",
            "HTTP %d 但响应不是合法 JSON: %s" % (code, exc),
            "FAIL",
            symptom="center",
            cause="center_url 指向了别的 HTTP 服务，或中心版本不匹配",
            commands=_center_commands(center_url),
        )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        data = {}
    ready = bool(data.get("ready"))
    component_keys = ("llm", "asr", "emotion", "vector", "edge", "db")
    components = " ".join("%s=%s" % (key, data.get(key)) for key in component_keys if key in data)
    actual = "HTTP %d，ready=%s，%s" % (code, str(ready).lower(), components or "无组件字段")
    if code != 200 or not payload.get("ok") or not ready:
        return Check(
            "中心连通",
            "HTTP 200 且 ready=true",
            actual,
            "FAIL",
            symptom="center",
            cause="中心服务在但未就绪（模型仍在加载/组件异常），或健康检查返回 ok=false",
            commands=_center_commands(center_url),
        )
    return Check("中心连通", "HTTP 200 且 ready=true", actual, "PASS")


def run_prechecks(
    args: argparse.Namespace, config_path: Path
) -> Tuple[List[Check], Optional[Dict[str, Any]], str, Optional[str]]:
    """依次执行依赖/配置/模型/关键词/密钥/音频/中心检查并返回结果。"""
    checks: List[Check] = []
    cfg: Optional[Dict[str, Any]] = None
    config_error = ""
    if config_path.is_file():
        cfg, config_error = load_resolved_config(config_path)
    checks.append(check_python_deps())
    checks.append(check_config(config_path, cfg, config_error))
    if cfg is not None:
        checks.append(check_kws_model(cfg))
        checks.append(check_aed_model(cfg))
        checks.append(check_keywords(cfg))
    else:
        reason = "配置无法解析，无法确定模型/关键词路径"
        checks.append(Check("KWS 模型", "KWS 目录 + tokens.txt + 3 个 onnx", reason, "SKIP"))
        checks.append(Check("AED 模型", "PANNs model.onnx + model.onnx.data + class_labels_indices.csv", reason, "SKIP"))
        checks.append(Check("关键词文件", "config/keywords.zh.txt 存在且非空", reason, "SKIP"))
    key_check, key_name, key_value = check_cache_key(cfg)
    checks.append(key_check)
    checks.append(check_audio_file(resolve_input_path(args.anomaly), "异常"))
    checks.append(check_audio_file(resolve_input_path(args.normal), "正常"))
    if cfg is not None:
        checks.append(check_center(cfg, args.skip_center))
    else:
        checks.append(Check("中心连通", "HTTP 200 且 ready=true", "配置无法解析，跳过", "SKIP"))
    return checks, cfg, key_name, key_value


# ---------------------------------------------------------------------------
# 临时配置与执行
# ---------------------------------------------------------------------------


def _yaml_scalar(value: Any) -> str:
    """把 Python 标量渲染成 YAML 行内值。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def patch_audio_section(text: str, updates: Dict[str, Any]) -> str:
    """在 edge.yaml 文本中定位 audio 节并替换/补齐指定键，其余内容原样保留。"""
    lines = text.splitlines()
    start: Optional[int] = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1].isspace():
            continue
        if re.match(r"^audio\s*:\s*(?:#.*)?$", line):
            start = index
            break
        if re.match(r"^audio\s*:\s*\{", line):
            raise ValueError("edge.yaml 的 audio 节使用了行内映射，无法安全改写；请改成分块缩进写法")
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("audio:")
        for key, value in updates.items():
            lines.append("  %s: %s" % (key, _yaml_scalar(value)))
        return "\n".join(lines) + "\n"
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():
            end = index
            break
    remaining = dict(updates)
    for index in range(start + 1, end):
        match = re.match(r"^(\s+)([A-Za-z0-9_]+)\s*:.*$", lines[index])
        if not match:
            continue
        key = match.group(2)
        if key not in remaining:
            continue
        lines[index] = "%s%s: %s" % (match.group(1), key, _yaml_scalar(remaining.pop(key)))
    insert_at = end
    for key, value in remaining.items():
        lines.insert(insert_at, "  %s: %s" % (key, _yaml_scalar(value)))
        insert_at += 1
    return "\n".join(lines) + "\n"


def build_temp_config(source_path: Path, audio_path: Path, work_dir: Path) -> Path:
    """复制 edge.yaml 到临时目录，并强制 audio.input/loop/realtime 用于单文件测试。"""
    text = source_path.read_text(encoding="utf-8")
    patched = patch_audio_section(
        text,
        {"source": "file", "input": str(audio_path), "loop": False, "realtime": False},
    )
    stem = re.sub(r"[^0-9A-Za-z_.-]+", "-", audio_path.stem) or "audio"
    target = work_dir / ("edge-test-%s.yaml" % stem)
    target.write_text(patched, encoding="utf-8")
    return target


def parse_metrics(output: str) -> Dict[str, Any]:
    """从边缘日志解析 KWS/AED 命中、事件计数、跳过原因与错误行。"""
    metrics: Dict[str, Any] = {
        "kws": [],
        "aed": [],
        "events": 0,
        "reported": 0,
        "failed": 0,
        "skipped": 0,
        "segments": 0,
        "blocks": 0,
        "clips_cached": 0,
        "event_lines": [],
        "reported_events": [],
        "dry_run": False,
        "startup_failed": False,
        "error_lines": [],
    }
    summary = re.search(
        r"处理结束：blocks=(\d+)\s+segments=(\d+)\s+events=(\d+)\s+reported=(\d+)\s+"
        r"failed=(\d+)\s+skipped_no_evidence=(\d+)\s+clips_cached=(\d+)",
        output,
    )
    if summary:
        metrics.update(
            {
                "blocks": int(summary.group(1)),
                "segments": int(summary.group(2)),
                "events": int(summary.group(3)),
                "reported": int(summary.group(4)),
                "failed": int(summary.group(5)),
                "skipped": int(summary.group(6)),
                "clips_cached": int(summary.group(7)),
            }
        )
    seen_kws = set()
    for match in re.finditer(r"KWS 命中:\s*(\S+)\s+offset≈(\d+)\s*ms\s+conf=([0-9.]+)", output):
        word = match.group(1)
        if word in seen_kws:
            continue
        seen_kws.add(word)
        metrics["kws"].append(
            {"word": word, "offset_ms": int(match.group(2)), "conf": float(match.group(3))}
        )
    aed_best: Dict[str, float] = {}
    for match in re.finditer(r"AED 命中:\s*(.+)", output):
        for item in re.finditer(r"([a-z_]+)/([^=\s,]*)=([0-9.]+)@(\d+)ms", match.group(1)):
            category = item.group(1)
            conf = float(item.group(3))
            if category not in aed_best or conf > aed_best[category]:
                aed_best[category] = conf
    metrics["aed"] = [{"event": key, "conf": value} for key, value in aed_best.items()]
    event_lines = re.findall(
        r"事件：(\S+)\s+type=(\S+)\s+trigger=(\S+)\s+score=([0-9.]+)", output
    )
    metrics["event_lines"] = [
        {"event_id": event_id, "type": event_type, "trigger": trigger, "score": float(score)}
        for event_id, event_type, trigger, score in event_lines
    ]
    reported = re.findall(
        r"事件已上报: event_id=(\S+)\s+type=(\S+)\s+trigger=(\S+)\s+score=([0-9.]+)", output
    )
    dry_run = re.findall(r"dry-run 未发送事件: event_id=(\S+)\s+type=(\S+)\s+trigger=(\S+)", output)
    metrics["reported_events"] = [
        {"event_id": event_id, "type": event_type, "trigger": trigger, "score": float(score)}
        for event_id, event_type, trigger, score in reported
    ] + [
        {"event_id": event_id, "type": event_type, "trigger": trigger, "score": None}
        for event_id, event_type, trigger in dry_run
    ]
    metrics["dry_run"] = bool(dry_run)
    if not summary:
        metrics["events"] = len(metrics["event_lines"])
        metrics["reported"] = len(metrics["reported_events"])
        metrics["skipped"] = output.count("片段无 KWS/AED 命中，仅加密留档不上报")
        metrics["segments"] = output.count("处理片段：")
    metrics["startup_failed"] = any(
        marker in output for marker in ("启动失败", "配置加载失败", "音频输入失败")
    )
    metrics["error_lines"] = [
        line
        for line in output.splitlines()
        if any(marker in line for marker in ("ERROR", "Traceback", "启动失败", "ModuleNotFoundError"))
    ]
    return metrics


def run_edge_case(
    name: str,
    audio_path: Path,
    config_path: Path,
    key_name: str,
    key_value: str,
    skip_center: bool,
    verbose: bool,
) -> CaseResult:
    """用临时配置副本执行一次 edge.main --once，捕获输出并解析指标。"""
    started = time.monotonic()
    work_dir = Path(tempfile.mkdtemp(prefix="wscf-audio-test-"))
    try:
        try:
            case_config = build_temp_config(config_path, audio_path, work_dir)
        except (OSError, ValueError) as exc:
            return CaseResult(
                name,
                str(audio_path),
                [],
                -1,
                time.monotonic() - started,
                "",
                "临时配置生成失败: %s" % exc,
                {"error": str(exc)},
                False,
            )
        command = [sys.executable, "-m", "edge.main", "--config", str(case_config), "--once"]
        if skip_center:
            command.append("--no-report")
        if verbose:
            command.extend(["--log-level", "DEBUG"])
        env = os.environ.copy()
        env[key_name] = key_value
        try:
            proc = subprocess.run(
                command,
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=CASE_TIMEOUT_S,
                check=False,
            )
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            returncode = int(proc.returncode)
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            stdout = _as_text(exc.stdout)
            stderr = _as_text(exc.stderr)
            returncode = -1
            timed_out = True
        metrics = parse_metrics(stdout + "\n" + stderr)
        metrics["timed_out"] = timed_out
        return CaseResult(
            name,
            str(audio_path),
            command,
            returncode,
            time.monotonic() - started,
            stdout,
            stderr,
            metrics,
            timed_out,
        )
    finally:
        shutil.rmtree(str(work_dir), ignore_errors=True)


# ---------------------------------------------------------------------------
# 断言与诊断
# ---------------------------------------------------------------------------


def format_hits(metrics: Dict[str, Any]) -> str:
    """把 KWS/AED 命中整理成一行可读文本。"""
    kws = metrics.get("kws") or []
    aed = metrics.get("aed") or []
    kws_text = (
        "、".join(
            "%s(%.2f@%dms)" % (hit["word"], hit["conf"], hit["offset_ms"]) for hit in kws[:6]
        )
        or "无"
    )
    aed_text = "、".join("%s(%.2f)" % (hit["event"], hit["conf"]) for hit in aed) or "无"
    return "KWS: %s；AED: %s" % (kws_text, aed_text)


def print_case_result(case: CaseResult, verbose: bool) -> None:
    """打印单段音频的执行摘要，--verbose 时附完整边缘日志。"""
    status = "TIMEOUT" if case.timed_out else "rc=%d" % case.returncode
    print("\n[执行] %s  %s  %s  %.1f s" % (case.name, case.audio, status, case.duration_s))
    if case.command:
        print("  命令: %s" % " ".join(_shell_quote(part) for part in case.command))
    metrics = case.metrics
    print("  命中: %s" % format_hits(metrics))
    print(
        "  计数: events=%d reported=%d failed=%d skipped_no_evidence=%d segments=%d%s"
        % (
            int(metrics.get("events", 0)),
            int(metrics.get("reported", 0)),
            int(metrics.get("failed", 0)),
            int(metrics.get("skipped", 0)),
            int(metrics.get("segments", 0)),
            "（dry-run 离线计数）" if metrics.get("dry_run") else "",
        )
    )
    for event in metrics.get("event_lines") or []:
        print(
            "  事件: %s type=%s trigger=%s score=%.2f"
            % (event["event_id"], event["type"], event["trigger"], event["score"])
        )
    if case.timed_out:
        print("  [FAIL] 执行超时（> %.0f s），可能模型加载过慢或进程卡住" % CASE_TIMEOUT_S)
    if verbose:
        output = (case.stdout or "") + (case.stderr or "")
        print("  ----- 边缘 stdout/stderr（完整） -----")
        print(output.rstrip() or "（无输出）")
        print("  ----- 边缘日志结束 -----")


EXIT_COMMANDS = [
    "cd ~/wscf && python3 scripts/audio_detect_test.py --verbose   # 看完整边缘日志",
    "cd ~/wscf && python3 -m edge.main --config edge.yaml --selftest",
    "journalctl -u wscf-edge -n 200 --no-pager",
    "free -h; df -h ~/wscf; dmesg | tail -20   # 排查内存/磁盘/OOM",
]

NO_HIT_COMMANDS = [
    "cd ~/wscf && python3 scripts/audio_detect_test.py --verbose --anomaly demo-inputs/audio/demo-anomaly.wav",
    "cp ~/wscf/edge.yaml /tmp/edge-test.yaml && sed -i 's/keywords_threshold:.*/keywords_threshold: 0.15/' /tmp/edge-test.yaml",
    "cd ~/wscf && python3 -m edge.main --config /tmp/edge-test.yaml --once   # 低阈值复跑，确认是否阈值问题",
    "sed -i 's/min_conf:.*/min_conf: 0.25/' /tmp/edge-test.yaml   # 再放宽 AED 后复跑",
    "grep -nE '救命|别打了|来人' ~/wscf/config/keywords.zh.txt   # 确认词表含目标词",
    "# 在中心机重新生成演示素材：python3 scripts/make_demo_audio.py --force",
]

FALSE_POSITIVE_COMMANDS = [
    "cp ~/wscf/edge.yaml /tmp/edge-test.yaml && sed -i 's/open_db:.*/open_db: 12.0/; s/trigger_frames:.*/trigger_frames: 5/; s/min_conf:.*/min_conf: 0.5/' /tmp/edge-test.yaml",
    "cd ~/wscf && python3 -m edge.main --config /tmp/edge-test.yaml --once",
    "cd ~/wscf && python3 scripts/audio_detect_test.py --verbose --normal demo-inputs/audio/demo-normal.wav",
    "grep -nE 'open_db|close_db|trigger_frames|min_conf|keywords_threshold' ~/wscf/edge.yaml",
]


def judge_anomaly(case: CaseResult) -> List[Check]:
    """按异常音频期望（有命中且 reported≥1）生成判定行。"""
    metrics = case.metrics
    rows: List[Check] = []
    code_ok = (not case.timed_out) and case.returncode == 0
    actual_code = "超时（> %.0f s）" % CASE_TIMEOUT_S if case.timed_out else str(case.returncode)
    rows.append(
        Check(
            "异常音频-退出码",
            "0",
            actual_code,
            "PASS" if code_ok else "FAIL",
            symptom="" if code_ok else "exit_code",
            cause="" if code_ok else "启动失败/超时：配置、密钥、模型或音频输入有问题（--verbose 看完整日志）",
            commands=[] if code_ok else EXIT_COMMANDS,
        )
    )
    hit_count = len(metrics.get("kws") or []) + len(metrics.get("aed") or [])
    hit_ok = hit_count >= 1
    rows.append(
        Check(
            "异常音频-命中",
            "KWS/AED 命中 ≥ 1",
            format_hits(metrics),
            "PASS" if hit_ok else "FAIL",
            symptom="" if hit_ok else "no_hit",
            cause="" if hit_ok else "音频不含关键词/异常声，或阈值过高、词表缺词、触发切窗截掉了关键词",
            commands=[] if hit_ok else NO_HIT_COMMANDS,
        )
    )
    reported = int(metrics.get("reported", 0))
    reported_ok = reported >= 1
    actual_report = "reported=%d，events=%d，failed=%d%s" % (
        reported,
        int(metrics.get("events", 0)),
        int(metrics.get("failed", 0)),
        "（dry-run 离线计数）" if metrics.get("dry_run") else "",
    )
    if reported_ok:
        report_symptom, report_cause, report_commands = "", "", []
    elif hit_ok:
        report_symptom = "center"
        report_cause = "已有命中但上报失败：中心不可达/拒收、事件校验失败，或 outbox 补发受阻"
        report_commands = [
            "cd ~/wscf && python3 scripts/audio_detect_test.py --verbose --anomaly demo-inputs/audio/demo-anomaly.wav",
            "curl -sS -m 5 -i http://192.168.1.142:8080/v1/health",
            "cd ~/wscf && python3 scripts/audio_detect_test.py --skip-center   # 先验证边缘本地链路，排除网络因素",
        ]
    else:
        report_symptom = "no_hit"
        report_cause = "没有命中自然没有事件可上报，先解决异常音频无命中问题"
        report_commands = NO_HIT_COMMANDS
    rows.append(
        Check(
            "异常音频-上报",
            "reported ≥ 1",
            actual_report,
            "PASS" if reported_ok else "FAIL",
            symptom=report_symptom,
            cause=report_cause,
            commands=report_commands,
        )
    )
    return rows


def judge_normal(case: CaseResult) -> List[Check]:
    """按正常音频期望（events==0 且出现 skipped_no_evidence）生成判定行。"""
    metrics = case.metrics
    rows: List[Check] = []
    code_ok = (not case.timed_out) and case.returncode == 0
    actual_code = "超时（> %.0f s）" % CASE_TIMEOUT_S if case.timed_out else str(case.returncode)
    rows.append(
        Check(
            "正常音频-退出码",
            "0",
            actual_code,
            "PASS" if code_ok else "FAIL",
            symptom="" if code_ok else "exit_code",
            cause="" if code_ok else "启动失败/超时：配置、密钥、模型或音频输入有问题（--verbose 看完整日志）",
            commands=[] if code_ok else EXIT_COMMANDS,
        )
    )
    events = int(metrics.get("events", 0))
    events_ok = events == 0
    rows.append(
        Check(
            "正常音频-无事件",
            "events == 0",
            "events=%d，reported=%d" % (events, int(metrics.get("reported", 0))),
            "PASS" if events_ok else "FAIL",
            symptom="" if events_ok else "false_positive",
            cause="" if events_ok else "open_db 过低/trigger_frames 过小，或 KWS/AED 阈值过低，正常对话被误报",
            commands=[] if events_ok else FALSE_POSITIVE_COMMANDS,
        )
    )
    skipped = int(metrics.get("skipped", 0))
    skipped_ok = skipped >= 1
    if skipped_ok:
        trigger_symptom, trigger_cause, trigger_commands = "", "", []
    elif events > 0:
        trigger_symptom = ""
        trigger_cause = "正常段已产生上报事件，不会出现 skipped_no_evidence；先按“正常音频-无事件”的误报项修复"
        trigger_commands = FALSE_POSITIVE_COMMANDS
    else:
        trigger_symptom = "trigger_miss"
        trigger_cause = "能量触发门限过高或素材音量为零，片段没有产生"
        trigger_commands = [
            "cd ~/wscf && python3 scripts/audio_detect_test.py --verbose --normal demo-inputs/audio/demo-normal.wav",
            "grep -nE 'open_db|trigger_frames|initial_floor_db|floor_window_s' ~/wscf/edge.yaml",
            "cp ~/wscf/edge.yaml /tmp/edge-test.yaml && sed -i 's/open_db:.*/open_db: 8.0/; s/trigger_frames:.*/trigger_frames: 3/' /tmp/edge-test.yaml && cd ~/wscf && python3 -m edge.main --config /tmp/edge-test.yaml --once",
        ]
    rows.append(
        Check(
            "正常音频-触发后跳过",
            "skipped_no_evidence ≥ 1",
            "skipped_no_evidence=%d，segments=%d" % (skipped, int(metrics.get("segments", 0))),
            "PASS" if skipped_ok else "FAIL",
            symptom=trigger_symptom,
            cause=trigger_cause,
            commands=trigger_commands,
        )
    )
    return rows


DIAGNOSTICS: Dict[str, Dict[str, Any]] = {
    "deps": {
        "title": "缺少 Python 依赖（ModuleNotFoundError）",
        "causes": [
            "边缘机未安装 sherpa-onnx / onnxruntime / soundfile / numpy，或只装到了别的解释器",
            "pip 装进了 conda/venv，但运行时用的是系统 python3",
            "系统 Python 版本与 wheel 不匹配，安装中途失败未察觉",
        ],
        "commands": [
            "pip3 install --user -i https://pypi.tuna.tsinghua.edu.cn/simple sherpa-onnx onnxruntime soundfile numpy",
            "python3 -c \"import sys; print(sys.executable)\"; python3 -m pip --version",
            "python3 -c \"import sherpa_onnx, onnxruntime, soundfile, numpy; print('deps ok')\"",
        ],
    },
    "models": {
        "title": "模型文件缺失或不完整",
        "causes": [
            "模型未从中心机拷贝到 ~/wscf/models，或目录名与 edge.yaml 不一致",
            "kws.model_prefix / kws.int8 与目录内实际 onnx 文件名不匹配",
            "拷贝中断导致 onnx 文件不完整或为 0 字节",
        ],
        "commands": [
            # 复用脚本顶部的 MODEL_COMMANDS，避免排障命令再次与现网引擎脱节
            *MODEL_COMMANDS,
            "grep -nE 'model_dir|model:|model_prefix|int8' ~/wscf/edge.yaml",
        ],
    },
    "config": {
        "title": "edge.yaml 缺失或无法解析",
        "causes": [
            "未从 edge.yaml.example 复制（edge.yaml 在 .gitignore 中，重装/清理后可能丢失）",
            "YAML 缩进/冒号/中文引号写错，或字段值未通过边缘配置校验",
            "缺少 PyYAML（python3 -c 'import yaml' 会报 ModuleNotFoundError）",
        ],
        "commands": [
            "cd ~/wscf && cp edge.yaml.example edge.yaml",
            "cd ~/wscf && python3 -c \"import yaml; yaml.safe_load(open('edge.yaml', encoding='utf-8')); print('YAML OK')\"",
            "pip3 install --user -i https://pypi.tuna.tsinghua.edu.cn/simple PyYAML",
            "cd ~/wscf && python3 -m edge.main --config edge.yaml --selftest",
        ],
    },
    "keywords": {
        "title": "关键词文件缺失、为空或 token 非法",
        "causes": [
            "config/keywords.zh.txt 被删/清空，或路径与 kws.keywords 不一致",
            "拼音 token 不是模型 tokens.txt 中的条目（如 jiuming 或 xiao3 数字声调格式）",
            "文件不是 UTF-8 编码，或含非法字符",
        ],
        "commands": [
            "cd ~/wscf && ls -l config/keywords.zh.txt && wc -l config/keywords.zh.txt",
            "cd ~/wscf && git checkout -- config/keywords.zh.txt",
            "cd ~/wscf && grep -nE '救命|别打了|来人' config/keywords.zh.txt",
            "head -5 ~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/tokens.txt",
        ],
    },
    "key": {
        "title": "缓存密钥缺失或不是 64 位 hex",
        "causes": [
            "尚未生成 ~/.config/wscf/edge.env（或其中没有 WSCF_CACHE_KEY 行）",
            "当前 shell 未 export 密钥；systemd 单元未配置 EnvironmentFile",
            "密钥不是 32 字节（64 hex），或复制时行尾被截断",
        ],
        "commands": [
            "mkdir -p ~/.config/wscf",
            "python3 -c \"import secrets; print('WSCF_CACHE_KEY=' + secrets.token_hex(32))\" > ~/.config/wscf/edge.env",
            "chmod 600 ~/.config/wscf/edge.env",
            "set -a; . ~/.config/wscf/edge.env; set +a; python3 -c \"import os; print(len(os.environ.get('WSCF_CACHE_KEY', '')))\"   # 期望 64",
            "rm -rf ~/wscf/data/cache/*   # 换密钥后旧密文无法解密，确认不需要旧片段再执行",
        ],
    },
    "audio": {
        "title": "音频文件不存在或不可读",
        "causes": [
            "演示音频未生成，或 --anomaly/--normal 路径、文件名写错",
            "文件被删除/被 .gitignore 清理，或不是 wav/flac/ogg",
            "文件损坏、编码不支持或权限不足",
        ],
        "commands": [
            "cd ~/wscf && ls -l demo-inputs/audio/",
            "python3 -c \"import soundfile as sf; print(sf.info('demo-inputs/audio/demo-anomaly.wav'))\"",
            "# 在中心机执行（需要外网 TTS）：python3 scripts/make_demo_audio.py --force，再把 wav 拷到边缘",
        ],
    },
    "audio_format": {
        "title": "音频不是 16 kHz 单声道",
        "causes": [
            "素材由手机/录音笔导出为 44.1/48 kHz 或立体声，而 KWS/AED 模型按 16 kHz 单声道训练",
            "剪辑/混音软件导出时改了采样率或声道数",
        ],
        "commands": [
            "ffmpeg -y -i demo-inputs/audio/demo-anomaly.wav -ar 16000 -ac 1 -sample_fmt s16 /tmp/demo-anomaly-16k.wav",
            "python3 -c \"import soundfile as sf, numpy as np; d, sr = sf.read('demo-inputs/audio/demo-anomaly.wav', always_2d=True); m = d.mean(axis=1); n = int(round(len(m) * 16000.0 / sr)); sf.write('/tmp/demo-anomaly-16k.wav', np.interp(np.arange(n) * sr / 16000.0, np.arange(len(m)), m).astype('float32'), 16000, subtype='PCM_16')\"",
            "python3 -c \"import soundfile as sf; print(sf.info('/tmp/demo-anomaly-16k.wav'))\"",
        ],
    },
    "center": {
        "title": "中心不可达或未就绪",
        "causes": [
            "中心 wscf-api 服务未启动/崩溃，8080 端口未监听",
            "中心 ufw 未放行 192.168.1.0/24 到 8080，或边缘到中心网络不通",
            "edge.yaml 的 center_url 写错（IP/端口），或健康检查 ready=false（模型仍在加载）",
        ],
        "commands": [
            "curl -sS -m 5 -i http://192.168.1.142:8080/v1/health",
            "# 在中心机 192.168.1.142 执行：systemctl status wscf-api --no-pager; ss -lntp | grep 8080",
            "# 在中心机执行：sudo ufw status verbose; sudo ufw allow from 192.168.1.0/24 to any port 8080 proto tcp",
            "grep -nE 'center_url|allow_public_ip' ~/wscf/edge.yaml",
        ],
    },
    "no_hit": {
        "title": "异常音频无命中（未检出关键词/声学事件）",
        "causes": [
            "音频内容确实不含关键词/异常声，或音量过低、削波、关键词被触发切窗截掉",
            "kws.keywords_threshold 过高，或关键词表缺少对应词、token 拼写错误",
            "aed.min_conf 过高，或 PANNs 模型未加载（缺 model.onnx.data / 加载失败，--verbose 看不到 AED 日志）",
        ],
        "commands": NO_HIT_COMMANDS,
    },
    "false_positive": {
        "title": "正常音频误报（不应上报却上报）",
        "causes": [
            "open_db 过低/trigger_frames 过小，环境噪声或短促响动被当成事件",
            "KWS 阈值过低导致正常对话误命中关键词（如 来人），或 AED min_conf 过低",
            "正常素材本身含近音词/撞击声，与该场景真实底噪分布不一致",
        ],
        "commands": FALSE_POSITIVE_COMMANDS,
    },
    "trigger_miss": {
        "title": "正常音频没有触发（skipped_no_evidence=0）",
        "causes": [
            "open_db/trigger_frames 过高，正常音量素材未达到触发门限",
            "素材太短/太轻，或 initial_floor_db 与现场底噪不匹配",
            "audio.input 指向错误文件，--once 没读到目标素材",
        ],
        "commands": [
            "cd ~/wscf && python3 scripts/audio_detect_test.py --verbose --normal demo-inputs/audio/demo-normal.wav",
            "grep -nE 'open_db|trigger_frames|initial_floor_db|floor_window_s' ~/wscf/edge.yaml",
            "cp ~/wscf/edge.yaml /tmp/edge-test.yaml && sed -i 's/open_db:.*/open_db: 8.0/; s/trigger_frames:.*/trigger_frames: 3/' /tmp/edge-test.yaml && cd ~/wscf && python3 -m edge.main --config /tmp/edge-test.yaml --once",
        ],
    },
    "exit_code": {
        "title": "边缘进程退出码非 0 或超时",
        "causes": [
            "配置、密钥或模型加载失败（启动失败）",
            "Python 依赖缺失（ModuleNotFoundError）或音频输入不可读",
            "进程超时、被 OOM Killer 杀掉，或磁盘/权限问题",
        ],
        "commands": EXIT_COMMANDS,
    },
}


def collect_symptoms(checks: List[Check], cases: List[CaseResult]) -> List[str]:
    """汇总检查与执行日志中的失败症状（去重并保持固定顺序）。"""
    found: List[str] = []

    def add(symptom: str) -> None:
        """记录一个新症状（去重且忽略未知症状）。"""
        if symptom and symptom in DIAGNOSTICS and symptom not in found:
            found.append(symptom)

    for check in checks:
        if check.conclusion == "FAIL":
            add(check.symptom)
    patterns = [
        (r"ModuleNotFoundError|No module named", "deps"),
        (r"模型文件缺失|模型不存在|标签文件不存在|关键词文件不存在|关键词文件为空|非法拼音 token|tokens.txt 为空", "models"),
        (r"CacheKeyError|缓存密钥|环境变量 \S+ 未设置|密钥长度", "key"),
        (r"上报网络异常|上报失败|中心返回非 2xx|上报 HTTP", "center"),
        (r"未匹配到可读音频|读取音频失败|音频输入失败", "audio"),
    ]
    for case in cases:
        output = (case.stdout or "") + "\n" + (case.stderr or "")
        if case.timed_out or case.returncode != 0:
            add("exit_code")
        for pattern, symptom in patterns:
            if re.search(pattern, output):
                add(symptom)
    order = list(DIAGNOSTICS)
    found.sort(key=order.index)
    return found


def print_diagnostics(symptoms: List[str]) -> None:
    """按表驱动打印每个失败症状的可能原因与可复制修复命令。"""
    if not symptoms:
        return
    _section("失败诊断")
    for index, symptom in enumerate(symptoms, 1):
        info = DIAGNOSTICS.get(symptom)
        if not info:
            continue
        print("\n[诊断 %d] %s" % (index, info["title"]))
        print("  可能原因：")
        for cause in info["causes"]:
            print("    - %s" % cause)
        print("  修复命令：")
        for command in info["commands"]:
            _print_command(command)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(
        prog="python3 scripts/audio_detect_test.py",
        description="WSCF 边缘音频检测自诊断测试（异常段应命中并上报，正常段应仅留档）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--anomaly", default=DEFAULT_ANOMALY, help="异常音频路径")
    parser.add_argument("--normal", default=DEFAULT_NORMAL, help="正常音频路径")
    parser.add_argument("--config", default="edge.yaml", help="边缘配置文件路径")
    parser.add_argument(
        "--skip-center",
        action="store_true",
        help="不检查中心（离线模式；执行时加 --no-report，只做本地识别与加密缓存）",
    )
    parser.add_argument("--verbose", action="store_true", help="打印边缘完整日志（含 DEBUG）")
    return parser.parse_args(argv)


def _count_conclusions(checks: List[Check]) -> Tuple[int, int, int]:
    """统计检查结果：PASS / FAIL / SKIP（WARN 计入 SKIP 但会单独打印）。"""
    passed = sum(1 for check in checks if check.conclusion == "PASS")
    failed = sum(1 for check in checks if check.conclusion == "FAIL")
    skipped = sum(1 for check in checks if check.conclusion in ("SKIP", "WARN"))
    warned = sum(1 for check in checks if check.conclusion == "WARN")
    if warned:
        print("提示：%d 项 WARN（不影响执行，但建议处理）" % warned)
    return passed, failed, skipped


def main(argv: Optional[Sequence[str]] = None) -> int:
    """脚本入口：跑前置检查、执行两段音频、输出判定表与诊断，返回进程退出码。"""
    _ensure_utf8_output()
    args = parse_args(argv)
    started = time.monotonic()
    config_path = resolve_input_path(args.config)
    anomaly_path = resolve_input_path(args.anomaly)
    normal_path = resolve_input_path(args.normal)
    print("== WSCF 边缘音频检测自诊断 ==")
    print("仓库目录: %s" % REPO_ROOT)
    print("Python: %s" % sys.version.split()[0])
    print("配置: %s" % config_path)
    print("异常音频: %s" % anomaly_path)
    print("正常音频: %s" % normal_path)
    print("模式: %s" % ("离线（--skip-center，不上报中心）" if args.skip_center else "在线（上报中心）"))

    _section("1. 前置检查")
    checks, cfg, key_name, key_value = run_prechecks(args, config_path)
    _print_check_table(checks)
    failed_pre = [check for check in checks if check.conclusion == "FAIL"]
    judgment: List[Check] = []
    cases: List[CaseResult] = []

    _section("2. 实际检测")
    if failed_pre or cfg is None or not key_value:
        print("前置检查未通过（%d 项 FAIL），跳过实际音频检测。" % len(failed_pre))
        judgment.append(Check("执行检测", "前置检查全部 PASS", "未执行（前置检查失败）", "FAIL"))
    else:
        if args.verbose:
            print("提示：--verbose 会完整打印 edge.main 的 stdout/stderr。")
        anomaly_case = run_edge_case(
            "异常音频", anomaly_path, config_path, key_name, key_value, args.skip_center, args.verbose
        )
        cases.append(anomaly_case)
        print_case_result(anomaly_case, args.verbose)
        judgment.extend(judge_anomaly(anomaly_case))
        normal_case = run_edge_case(
            "正常音频", normal_path, config_path, key_name, key_value, args.skip_center, args.verbose
        )
        cases.append(normal_case)
        print_case_result(normal_case, args.verbose)
        judgment.extend(judge_normal(normal_case))

    passed, failed, skipped = _count_conclusions(checks)
    judgment.insert(
        0,
        Check(
            "前置检查",
            "全部项 PASS/SKIP",
            "%d 项通过，%d 项失败，%d 项跳过" % (passed, failed, skipped),
            "PASS" if not failed_pre else "FAIL",
        ),
    )

    _section("3. 判定结果")
    print_table(
        ["项目", "期望", "实际", "结论"],
        [[check.item, check.expected, check.actual, check.conclusion] for check in judgment],
    )
    for check in judgment:
        if check.conclusion == "FAIL":
            _print_failure(check)

    symptoms = collect_symptoms(checks + judgment, cases)
    print_diagnostics(symptoms)

    all_checks = checks + judgment
    judge_passed, judge_failed, judge_skipped = _count_conclusions(all_checks)
    elapsed = time.monotonic() - started
    _section("4. 总结")
    print("前置检查: PASS %d / FAIL %d / SKIP %d" % (passed, failed, skipped))
    print("全部检查: PASS %d / FAIL %d / SKIP %d" % (judge_passed, judge_failed, judge_skipped))
    print("总耗时:   %.1f s" % elapsed)
    overall_pass = judge_failed == 0
    print("总体: %s" % ("PASS" if overall_pass else "FAIL"))
    if overall_pass:
        print("结论：边缘音频检测链路正常（异常段有命中并上报，正常段触发但仅加密留档）。")
    else:
        print("结论：存在 %d 项 FAIL，请按上方诊断逐项修复后重跑。" % judge_failed)
    return 0 if overall_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
