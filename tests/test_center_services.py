# -*- coding: utf-8 -*-
"""中心四服务拆分测试（AI-2，任务书 §5）。

覆盖：
1. 三个独立服务（8081/8082/8083）各自可启动：路由形状、健康字段、错误码与降级；
2. ``service_clients``：超时、重试 1 次、失败标记 unavailable 而不抛断主链路、健康缓存；
3. 真实进程启动（``python -m app.services.*_service``）+ ``/health`` 探活（本机无模型也能起）；
4. ``WSCF_SERVICE_MODE`` 切换：split 注入客户端 / legacy 保持原 pipeline 不变；
5. ``app/main.py`` 判级入口 ``POST /v1/audio``（合同 §3.7）已注册。

运行：``./.venv/bin/python -m pytest tests/test_center_services.py -q``
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.adapters.asr import ASRNotReady  # noqa: E402
from app.adapters.emotion import EmotionNotReady  # noqa: E402
from app.adapters.vector import VectorNotReady  # noqa: E402
from app.service_clients import (  # noqa: E402
    MODE_ENV,
    ASRClient,
    EmotionClient,
    ServiceUnavailable,
    VectorClient,
    apply_service_clients,
    build_clients,
    reset_service_caches,
    service_base_url,
    service_mode,
    using_split_mode,
)
from app.services import asr_service, emotion_service, vector_service  # noqa: E402

AUDIO_BYTES = b"RIFF$(fake wav)$WAVEfmt "
AUDIO_B64 = base64.b64encode(AUDIO_BYTES).decode("ascii")


# ---------- 服务桩：不加载任何真实模型 ----------


class StubASR:
    """SenseVoiceASR 的替身：记录调用参数，按开关返回/抛错。"""

    def __init__(self, ready: bool = True, error: Optional[BaseException] = None) -> None:
        self.ready = ready
        self.error = error
        self.calls: List[Dict[str, Any]] = []

    def is_ready(self) -> bool:
        return self.ready

    def load(self) -> "StubASR":
        if self.error is not None and isinstance(self.error, ASRNotReady):
            raise self.error
        return self

    def transcribe(
        self,
        audio_path: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        sample_rate: int = 16000,
        language: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.calls.append({"audio_bytes": audio_bytes, "sample_rate": sample_rate, "language": language})
        if self.error is not None:
            raise self.error
        return {"text": "我想走了", "lang": "zh", "emotion_tag": "neutral", "text_raw": "<|zh|>我想走了"}


class StubEmotion:
    """EmotionTagger 的替身。"""

    def __init__(self, ready: bool = True, error: Optional[BaseException] = None) -> None:
        self.ready = ready
        self.error = error
        self.calls: List[Dict[str, Any]] = []

    def is_ready(self) -> bool:
        return self.ready

    def load(self) -> "StubEmotion":
        if isinstance(self.error, EmotionNotReady):
            raise self.error
        return self

    def infer(
        self,
        audio_path: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        self.calls.append({"audio_bytes": audio_bytes})
        if self.error is not None:
            raise self.error
        return {
            "label": "fearful",
            "label_zh": "恐惧",
            "score": 0.87,
            "scores": {"fearful": 0.87, "neutral": 0.13},
            "ready": True,
        }


class StubVector:
    """SlangIndex 的替身。"""

    def __init__(self, ready: bool = True, error: Optional[BaseException] = None) -> None:
        self.ready = ready
        self.error = error
        self._loaded = False
        self.reloads: List[List[Dict[str, Any]]] = []

    def is_ready(self) -> bool:
        return self.ready

    @property
    def loaded(self) -> bool:
        return self._loaded

    def ensure_index(self) -> None:
        if isinstance(self.error, VectorNotReady):
            raise self.error
        self._loaded = True

    def search(
        self,
        query: str,
        top_k: Optional[int] = None,
        threshold: Optional[float] = None,
        semantic_gate: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        if isinstance(self.error, VectorNotReady):
            raise self.error
        self._loaded = True
        return [
            {
                "term": "开饭",
                "meaning": "疑似集合动手或越狱行动暗语",
                "risk_dir": "none",
                "note": "",
                "score": 0.91,
                "exact": True,
            }
        ]

    @property
    def entries(self) -> List[Dict[str, Any]]:
        if isinstance(self.error, VectorNotReady):
            raise self.error
        return [{"term": "开饭", "meaning": "暗语", "risk_dir": "none"}]

    def reload(self, entries: Optional[List[Dict[str, Any]]] = None) -> None:
        if isinstance(self.error, VectorNotReady):
            raise self.error
        self.reloads.append(list(entries or []))


@pytest.fixture()
def asr_client() -> TestClient:
    with TestClient(asr_service.create_app(backend=StubASR(), preload=False)) as client:
        yield client


@pytest.fixture()
def emotion_client() -> TestClient:
    with TestClient(emotion_service.create_app(backend=StubEmotion(), preload=False)) as client:
        yield client


@pytest.fixture()
def vector_client() -> TestClient:
    with TestClient(vector_service.create_app(backend=StubVector(), preload=False)) as client:
        yield client


# ---------- 1. ASR 服务 8081 ----------


def test_asr_health_contract(asr_client: TestClient) -> None:
    """合同 §3.1：/health 返回 ok/ready/model_loaded/version。"""
    response = asr_client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["service"] == "asr"
    assert data["ready"] is True
    assert data["model_loaded"] is False  # 未预热（preload=False）
    assert isinstance(data["version"], str) and data["version"]


def test_asr_transcribe_contract() -> None:
    """合同 §3.2：POST /v1/transcribe -> {text, latency_ms, model}，并把音频字节交给模型。"""
    stub = StubASR()
    with TestClient(asr_service.create_app(backend=stub, preload=False)) as client:
        response = client.post(
            "/v1/transcribe",
            json={
                "audio_b64": AUDIO_B64,
                "sample_rate": 16000,
                "channels": 1,
                "request_id": "req-1",
            },
        )
    assert response.status_code == 200
    data = response.json()
    assert data["text"] == "我想走了"
    assert isinstance(data["latency_ms"], (int, float))
    assert data["model"] == "SenseVoiceSmall"
    assert stub.calls and stub.calls[0]["audio_bytes"] == AUDIO_BYTES
    assert stub.calls[0]["sample_rate"] == 16000


def test_asr_missing_audio_returns_400(asr_client: TestClient) -> None:
    """缺 audio_b64 -> 400 E_INVALID_PAYLOAD（合同错误体）。"""
    response = asr_client.post("/v1/transcribe", json={})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"


def test_asr_model_not_ready_returns_503() -> None:
    """模型未就绪 -> 503 E_MODEL_NOT_READY（failed closed，不返回空转写冒充成功）。"""
    stub = StubASR(ready=False, error=ASRNotReady("模型目录缺失"))
    with TestClient(asr_service.create_app(backend=stub, preload=False)) as client:
        health = client.get("/health")
        response = client.post("/v1/transcribe", json={"audio_b64": AUDIO_B64})
    assert health.json()["ok"] is True and health.json()["ready"] is False
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "E_MODEL_NOT_READY"


def test_asr_infer_failure_returns_500() -> None:
    """推理异常 -> 500 E_INFER_FAILED（客户端按不可用降级）。"""
    stub = StubASR(error=RuntimeError("推理崩了"))
    with TestClient(asr_service.create_app(backend=stub, preload=False)) as client:
        response = client.post("/v1/transcribe", json={"audio_b64": AUDIO_B64})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "E_INFER_FAILED"


# ---------- 2. 情绪服务 8082 ----------


def test_emotion_health_contract(emotion_client: TestClient) -> None:
    data = emotion_client.get("/health").json()
    assert data["service"] == "emotion"
    assert data["ok"] is True and data["ready"] is True
    assert data["model_loaded"] is False


def test_emotion_assess_contract() -> None:
    """合同 §3.3：{label, score, dims, baseline_deviation, latency_ms}。"""
    stub = StubEmotion()
    with TestClient(emotion_service.create_app(backend=stub, preload=False)) as client:
        response = client.post("/v1/assess", json={"audio_b64": AUDIO_B64, "sample_rate": 16000})
    assert response.status_code == 200
    data = response.json()
    assert data["label"] == "fearful"
    assert data["score"] == pytest.approx(0.87)
    assert data["dims"] == {"fearful": 0.87, "neutral": 0.13}
    assert data["baseline_deviation"] == {}
    assert isinstance(data["latency_ms"], (int, float))
    assert stub.calls and stub.calls[0]["audio_bytes"] == AUDIO_BYTES


def test_emotion_missing_audio_returns_400(emotion_client: TestClient) -> None:
    response = emotion_client.post("/v1/assess", json={})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"


def test_emotion_model_not_ready_returns_503() -> None:
    stub = StubEmotion(ready=False, error=EmotionNotReady("模型目录缺失"))
    with TestClient(emotion_service.create_app(backend=stub, preload=False)) as client:
        response = client.post("/v1/assess", json={"audio_b64": AUDIO_B64})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "E_MODEL_NOT_READY"


# ---------- 3. vector（黑话）服务 8083 ----------


def test_vector_health_contract(vector_client: TestClient) -> None:
    data = vector_client.get("/health").json()
    assert data["service"] == "vector"
    assert data["ok"] is True and data["ready"] is True


def test_vector_search_contract() -> None:
    """合同 §3.4：hits 至少含 term/meaning/risk_dir（本实现额外带 score/exact/note）。"""
    stub = StubVector()
    with TestClient(vector_service.create_app(backend=stub, preload=False)) as client:
        response = client.post("/v1/slang/search", json={"text": "今晚开饭，老地方见"})
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data["latency_ms"], (int, float))
    hit = data["hits"][0]
    for key in ("term", "meaning", "risk_dir"):
        assert key in hit
    assert hit["term"] == "开饭"
    assert stub.loaded is True


def test_vector_empty_text_returns_empty_hits(vector_client: TestClient) -> None:
    """空文本不查模型，直接 200 空 hits（避免判级空转写把服务打挂）。"""
    response = vector_client.post("/v1/slang/search", json={"text": ""})
    assert response.status_code == 200
    assert response.json()["hits"] == []


def test_vector_entries_and_reload_extension() -> None:
    """扩展接口：中心 rules 热更新时读取/重建词条（只新增，不改合同 §3.4）。"""
    stub = StubVector()
    with TestClient(vector_service.create_app(backend=stub, preload=False)) as client:
        entries = client.get("/v1/slang/entries")
        reload_ok = client.post(
            "/v1/slang/reload",
            json={"entries": [{"term": "开饭", "meaning": "暗语", "risk_dir": "none"}]},
        )
        reload_bad = client.post("/v1/slang/reload", json={"entries": []})
    assert entries.status_code == 200
    assert entries.json()["entries"][0]["term"] == "开饭"
    assert reload_ok.status_code == 200 and reload_ok.json()["ok"] is True
    assert stub.reloads and stub.reloads[0][0]["term"] == "开饭"
    assert reload_bad.status_code == 400
    assert reload_bad.json()["error"]["code"] == "E_INVALID_PAYLOAD"


def test_vector_model_not_ready_returns_503() -> None:
    stub = StubVector(ready=False, error=VectorNotReady("bge-m3 缺失"))
    with TestClient(vector_service.create_app(backend=stub, preload=False)) as client:
        response = client.post("/v1/slang/search", json={"text": "开饭"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "E_MODEL_NOT_READY"


# ---------- 4. 真实进程启动（合同 §5 验收） ----------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(url: str, proc: subprocess.Popen, timeout_s: float = 20.0) -> Dict[str, Any]:
    """轮询 /health 直到服务起或进程退出；失败时带上子进程输出。"""
    deadline = time.monotonic() + timeout_s
    last_error = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = ""
            if proc.stderr is not None:
                try:
                    output = proc.stderr.read().decode("utf-8", "replace")
                except Exception:
                    output = ""
            raise AssertionError("服务进程提前退出 code=%s\n%s" % (proc.returncode, output[-2000:]))
        try:
            response = httpx.get(url + "/health", timeout=0.5)
        except Exception as exc:
            last_error = str(exc)
            time.sleep(0.1)
            continue
        if response.status_code == 200:
            return response.json()
        last_error = "HTTP %d: %s" % (response.status_code, response.text[:200])
        time.sleep(0.1)
    raise AssertionError("%s 在 %ss 内未就绪: %s" % (url, timeout_s, last_error))


@pytest.mark.parametrize(
    "module,service_id",
    [
        ("app.services.asr_service", "asr"),
        ("app.services.emotion_service", "emotion"),
        ("app.services.vector_service", "vector"),
    ],
)
def test_service_starts_as_real_process(module: str, service_id: str) -> None:
    """三服务能单独 `python -m` 启动并响应 /health（本机无模型权重也应能起）。"""
    pytest.importorskip("uvicorn", reason="需要 uvicorn（requirements.txt 已声明）")
    port = _free_port()
    env = dict(os.environ)
    env.update({
        "WSCF_SERVICE_PRELOAD": "0",
        "WSCF_SERVICE_MODE": "split",
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
    })
    proc = subprocess.Popen(
        [sys.executable, "-m", module, "--host", "127.0.0.1", "--port", str(port), "--no-preload"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        data = _wait_health("http://127.0.0.1:%d" % port, proc)
        assert data["ok"] is True
        assert data["service"] == service_id
        assert isinstance(data["ready"], bool)
        assert isinstance(data["model_loaded"], bool)
        # 缺字段的请求必须 400，且与模型是否就绪无关（进程确实在服务）
        if service_id == "vector":
            response = httpx.post(
                "http://127.0.0.1:%d/v1/slang/search" % port,
                json={"text": ""},
                timeout=5.0,
            )
            assert response.status_code == 200
            assert response.json()["hits"] == []
        else:
            path = "/v1/transcribe" if service_id == "asr" else "/v1/assess"
            response = httpx.post("http://127.0.0.1:%d%s" % (port, path), json={}, timeout=5.0)
            assert response.status_code == 400
            assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


# ---------- 5. 服务客户端：超时/重试/降级 ----------


def _transport(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def test_asr_client_success() -> None:
    seen: Dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"text": "别过来", "latency_ms": 88.5, "model": "SenseVoiceSmall"})

    client = ASRClient(base_url="http://asr.test", transport=_transport(handler))
    result = client.request_transcribe(audio_bytes=AUDIO_BYTES, request_id="r-1")
    assert result["available"] is True
    assert result["text"] == "别过来"
    assert seen["path"] == "/v1/transcribe"
    assert seen["body"]["audio_b64"] == AUDIO_B64
    assert seen["body"]["request_id"] == "r-1"
    # 适配器兼容层：pipeline 直接拿 text
    assert client.transcribe(audio_bytes=AUDIO_BYTES)["text"] == "别过来"


def test_client_retry_once_then_unavailable() -> None:
    """合同 §4：timeout=5s、重试 1 次；两次都失败 -> available=False，不抛异常。"""
    attempts: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise httpx.ConnectError("connection refused", request=request)

    client = ASRClient(base_url="http://asr.test", retries=1, transport=_transport(handler))
    result = client.request_transcribe(audio_bytes=AUDIO_BYTES)
    assert result["available"] is False
    assert "不可用" in result["error"]
    assert len(attempts) == 2  # 首次 + 重试 1 次


def test_client_4xx_not_retried() -> None:
    """4xx 是请求问题，重试无意义 -> 只调用 1 次。"""
    attempts: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(400, json={"ok": False, "error": {"code": "E_INVALID_PAYLOAD"}})

    client = ASRClient(base_url="http://asr.test", retries=1, transport=_transport(handler))
    result = client.request_transcribe(audio_bytes=AUDIO_BYTES)
    assert result["available"] is False
    assert len(attempts) == 1


class _SlowHandler(http.server.BaseHTTPRequestHandler):
    """只用于验证客户端超时：收到请求后睡 0.5s 再回。"""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
        time.sleep(0.5)
        body = b"{}"
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端已按超时断开，属于本用例预期行为，静默即可。
            pass

    def log_message(self, *args: Any) -> None:
        pass


def test_client_timeout_degrades() -> None:
    """服务超时 -> 标记不可用（判级继续），且总耗时约等于 timeout x 重试次数。"""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        client = ASRClient(base_url=base_url, timeout_s=0.1, retries=1)
        started = time.monotonic()
        result = client.request_transcribe(audio_bytes=AUDIO_BYTES)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert result["available"] is False
    assert elapsed < 2.0
    assert elapsed >= 0.15  # 至少等过一次超时


def test_emotion_client_degrade_and_exception() -> None:
    """情绪服务不可用：request_assess 返回 available=False；infer() 抛 ServiceUnavailable。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client = EmotionClient(base_url="http://emotion.test", transport=_transport(handler))
    result = client.request_assess(audio_bytes=AUDIO_BYTES)
    assert result["available"] is False
    assert result["label"] == "unknown"
    with pytest.raises(ServiceUnavailable):
        client.infer(audio_bytes=AUDIO_BYTES)


def test_vector_client_search_degrades_to_exception() -> None:
    """黑话服务不可用：search() 抛 VectorNotReady（pipeline 已按此降级为纯规则）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client = VectorClient(base_url="http://vector.test", transport=_transport(handler))
    result = client.request_slang_search("开饭")
    assert result["available"] is False
    with pytest.raises(VectorNotReady):
        client.search("开饭")


def test_vector_client_empty_text_no_request() -> None:
    """空转写不发起 HTTP 调用（避免整句空白也打 vector 服务）。"""
    calls: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"hits": [], "latency_ms": 0.0})

    client = VectorClient(base_url="http://vector.test", transport=_transport(handler))
    assert client.request_slang_search("   ")["hits"] == []
    assert client.request_slang_search("")["available"] is True
    assert calls == []


def test_client_health_cache() -> None:
    """health_ok 5s 缓存：连续调用只打一次 /health。"""
    calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "ready": True, "model_loaded": True, "version": "0.1.0"})

    client = ASRClient(base_url="http://asr.test", transport=_transport(handler))
    assert client.health_ok() is True
    assert client.health_ok() is True
    assert calls == ["/health"]


# ---------- 6. 模式切换与地址解析 ----------


def test_service_mode_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """合同 §11：默认 split；显式 legacy 才回退单进程。"""
    monkeypatch.delenv(MODE_ENV, raising=False)
    assert service_mode() == "split"
    assert using_split_mode() is True
    monkeypatch.setenv(MODE_ENV, "legacy")
    assert service_mode() == "legacy"
    assert using_split_mode() is False
    monkeypatch.setenv(MODE_ENV, "split")
    assert service_mode() == "split"


def test_service_base_url_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSCF_ASR_URL", "http://10.0.0.9:18081/")
    assert service_base_url("asr") == "http://10.0.0.9:18081"


def test_service_base_url_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """注册表（AI-1 写域）只读解析：host=local 映射回环，未知 host 原样使用。"""
    registry = tmp_path / "service_registry.yaml"
    registry.write_text(
        "version: 1\n"
        "services:\n"
        "  emotion: {kind: cpu, host: local, port: 9082, health: /health}\n"
        "  vector: {kind: cpu, host: 10.1.2.3, port: 9083, health: /health}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WSCF_SERVICE_REGISTRY", str(registry))
    monkeypatch.delenv("WSCF_EMOTION_URL", raising=False)
    monkeypatch.delenv("WSCF_VECTOR_URL", raising=False)
    reset_service_caches()
    assert service_base_url("emotion") == "http://127.0.0.1:9082"
    assert service_base_url("vector") == "http://10.1.2.3:9083"
    reset_service_caches()


def test_legacy_mode_keeps_pipeline_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """legacy：不注入客户端，pipeline 的 asr/emotion/vector 保持原对象。"""
    monkeypatch.setenv(MODE_ENV, "legacy")
    local_vector = object()
    pipeline = SimpleNamespace(asr=None, emotion=None, vector=local_vector)
    clients = apply_service_clients(pipeline)
    assert clients == {}
    assert pipeline.asr is None and pipeline.emotion is None
    assert pipeline.vector is local_vector


def test_split_mode_injects_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    """split：pipeline 三个模块被替换成 HTTP 客户端（不加载任何模型）。"""
    monkeypatch.setenv(MODE_ENV, "split")
    monkeypatch.setenv("WSCF_ASR_URL", "http://127.0.0.1:18081")
    monkeypatch.setenv("WSCF_EMOTION_URL", "http://127.0.0.1:18082")
    monkeypatch.setenv("WSCF_VECTOR_URL", "http://127.0.0.1:18083")
    pipeline = SimpleNamespace(asr=None, emotion=None, vector=None)
    clients = apply_service_clients(pipeline)
    assert set(clients) == {"asr", "emotion", "vector"}
    assert isinstance(pipeline.asr, ASRClient)
    assert isinstance(pipeline.emotion, EmotionClient)
    assert isinstance(pipeline.vector, VectorClient)
    assert pipeline.vector.base_url == "http://127.0.0.1:18083"


def test_build_clients_three_services() -> None:
    clients = build_clients(timeout_s=1.0, retries=0)
    assert set(clients) == {"asr", "emotion", "vector"}
    assert clients["asr"].timeout_s == 1.0
    assert clients["vector"].retries == 0


# ---------- 7. legacy 兼容：中心入口仍可导入/判级入口已注册 ----------


def test_main_imports_and_audio_entry_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    """legacy 下 app.main 可正常导入；合同 §3.7 判级入口 POST /v1/audio 已注册。"""
    monkeypatch.setenv(MODE_ENV, "legacy")
    import app.main as center_main  # 延迟导入：避免影响其它用例的环境判断

    paths = {getattr(route, "path", "") for route in center_main.app.routes}
    assert "/v1/audio" in paths
    assert "/v1/ingest" in paths
    assert "/v1/health" in paths
    # legacy 模式下 ServiceState 不会注入客户端（readiness 仍读本地适配器）
    assert service_mode() == "legacy"

