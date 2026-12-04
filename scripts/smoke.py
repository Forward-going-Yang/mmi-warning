"""自检脚本：依次检查 LLM 可达、ASR 可用、情绪可用、向量可用，打印 PASS/FAIL。"""
from __future__ import annotations

import argparse
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.adapters.emotion import get_emotion  # noqa: E402
from app.adapters.llm import get_llm  # noqa: E402
from app.adapters.vector import get_vector  # noqa: E402
from app.config import get_config  # noqa: E402


def _check_llm(config: Any, quick: bool) -> Tuple[bool, str]:
    client = get_llm(config)
    if not client.is_ready(timeout=2.0):
        return False, "GET %s/models 不可达（检查 systemctl status vllm）" % config.llm.base_url
    if quick:
        return True, "模型 %s 在线" % config.llm.model
    started = time.time()
    answer = client.chat_text("你是自检助手。", "只回复两个字：正常", max_tokens=16)
    return True, "模型 %s 推理正常（%.1fs）：%s" % (
        config.llm.model, time.time() - started, answer[:30]
    )


def _check_asr(config: Any, quick: bool) -> Tuple[bool, str]:
    from app.adapters.asr import get_asr

    adapter = get_asr(config)
    if not adapter.is_ready():
        return False, "模型目录不存在或未下载完: %s" % config.asr.model_dir
    if quick:
        return True, "模型目录就绪: %s" % config.asr.model_dir
    started = time.time()
    adapter.load()
    return True, "SenseVoice 加载成功（%.1fs，device=%s）" % (time.time() - started, config.asr.device)


def _check_emotion(config: Any, quick: bool) -> Tuple[bool, str]:
    adapter = get_emotion(config)
    if not adapter.is_ready():
        return False, "模型目录不存在或未下载完: %s" % config.emotion.model_dir
    if quick:
        return True, "模型目录就绪: %s" % config.emotion.model_dir
    started = time.time()
    adapter.load()
    return True, "emotion2vec 加载成功（%.1fs，device=%s）" % (
        time.time() - started, config.emotion.device
    )


def _check_vector(config: Any, quick: bool) -> Tuple[bool, str]:
    adapter = get_vector(config)
    if not adapter.is_ready():
        return False, "模型目录不存在或未下载完: %s" % config.vector.model_dir
    if quick:
        return True, "模型目录就绪: %s" % config.vector.model_dir
    started = time.time()
    adapter.ensure_index()
    matches = adapter.search("今晚老地方见，都到齐点，开饭。")
    terms = "、".join(str(item.get("term")) for item in matches[:3]) or "无命中"
    return True, "bge-m3 + FAISS 就绪（%.1fs，索引 %d 条，检索：%s）" % (
        time.time() - started, len(adapter.entries), terms
    )


CHECKS = (
    ("LLM 可达", _check_llm),
    ("ASR 可用", _check_asr),
    ("情绪可用", _check_emotion),
    ("向量可用", _check_vector),
)


def main() -> int:
    parser = argparse.ArgumentParser(description="中心服务模型自检")
    parser.add_argument("--config", help="配置文件路径，默认 WSCF_CONFIG 或 config.yaml")
    parser.add_argument("--quick", action="store_true", help="只检查目录/接口就绪，不加载模型")
    args = parser.parse_args()

    try:
        config = get_config(args.config)
    except Exception as exc:
        print("[FAIL] 配置加载失败: %s" % exc)
        traceback.print_exc()
        return 1

    print("=" * 72)
    print("WSCF 中心自检  %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    print("配置: %s" % (config.source_path or "内置默认值"))
    print("LLM : %s  model=%s" % (config.llm.base_url, config.llm.model))
    print("ASR : %s" % config.asr.model_dir)
    print("情绪: %s" % config.emotion.model_dir)
    print("向量: %s  index=%s" % (config.vector.model_dir, config.vector.index_dir))
    print("DB  : %s" % config.db.path)
    print("=" * 72)

    results: List[Dict[str, Any]] = []
    for name, checker in CHECKS:
        started = time.time()
        try:
            passed, detail = checker(config, args.quick)
        except Exception as exc:
            passed, detail = False, "%s: %s" % (type(exc).__name__, exc)
        cost = time.time() - started
        results.append({"name": name, "passed": passed, "detail": detail, "cost": cost})
        print("[%s] %-8s %5.1fs  %s" % ("PASS" if passed else "FAIL", name, cost, detail))

    failed = [item for item in results if not item["passed"]]
    print("-" * 72)
    if failed:
        print("自检未通过：%d/%d 项失败。请检查模型目录、vLLM 服务与配置。" % (len(failed), len(results)))
        return 1
    print("自检全部通过：%d/%d 项 PASS。" % (len(results), len(results)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
