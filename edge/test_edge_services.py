"""边缘三服务拆分（ingest 8765 / KWS 8770 / AED 8771）测试。

覆盖：
- 三服务各自 /health 合同字段与 /v1/*/audio 接口；
- ingest 音频一次编码、并行分发（kws 与 aed 收到完全相同的 audio_b64）；
- 断句后送 grading /v1/audio，无 ASR（本测试没有 ASR 服务）时 KWS/AED 命中事件仍到
  grading /v1/events；
- 关闭单服务（进程停掉 / 地址不可达 / 配置关闭）时 ingest 与 grading 主链路不受影响；
- legacy 模式入口保持原 edge.main / edge.ingest_server。

全部使用 mock 引擎 + 本地假 grading，因此不依赖模型权重、sherpa-onnx 或 onnxruntime。

运行：.venv/bin/python -m pytest edge/test_edge_services.py -q
"""
from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from edge import aed_service, ingest_service, kws_service
from edge.audio_bus import AudioBus
from edge.service_config import ServiceEndpoint, load_split_config
from edge.service_http import (
    JsonHttpServer,
    ServiceCallError,
    encode_wav_b64,
    get_json,
    post_json,
)

SAMPLE_RATE = 16000


def _tone(seconds: float, *, amp: float = 0.1, freq: float = 440.0) -> np.ndarray:
    """生成 16 kHz 单声道正弦（默认 RMS 约 -23 dBFS，高于边缘静音门限）。"""
    n = max(1, int(round(seconds * SAMPLE_RATE)))
    t = np.arange(n, dtype=np.float32) / float(SAMPLE_RATE)
    return (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def _silence(seconds: float) -> np.ndarray:
    """生成 16 kHz 单声道静音。"""
    return np.zeros(max(1, int(round(seconds * SAMPLE_RATE))), dtype=np.float32)


def _closed_port() -> int:
    """返回一个刚释放的本地端口（用于模拟服务进程已关闭）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _wait_until(predicate, *, timeout_s: float = 5.0, interval_s: float = 0.02) -> bool:
    """轮询等待条件成立；超时返回 False。"""
    deadline = time.monotonic() + float(timeout_s)
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(float(interval_s))
    return predicate()


class _FakeDownstream:
    """本地假下游：kws/aed 返回固定命中，grading 记录 /v1/audio 与 /v1/events。"""

    def __init__(self, kind: str) -> None:
        self.kind = str(kind)
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self._lock = threading.Lock()
        routes: Dict[str, Any] = {}
        if self.kind == "kws":
            routes["/v1/kws/audio"] = self._handle_kws_audio
        elif self.kind == "aed":
            routes["/v1/aed/audio"] = self._handle_aed_audio
        else:
            routes["/v1/audio"] = self._handle_grading_audio
            routes["/v1/events"] = self._handle_grading_event
        self.server = JsonHttpServer(
            "fake-" + self.kind,
            host="127.0.0.1",
            port=0,
            health=lambda: {"ok": True, "service": "fake-" + self.kind},
            post_routes=routes,
        )

    @property
    def url(self) -> str:
        return self.server.base_url

    def _record(self, path: str, body: Dict[str, Any]) -> None:
        with self._lock:
            self.calls.append((path, body))

    def requests(self, path: str) -> List[Dict[str, Any]]:
        """返回指定路径收到的请求体列表（快照）。"""
        with self._lock:
            return [body for item_path, body in self.calls if item_path == path]

    def all_requests(self) -> List[Tuple[str, Dict[str, Any]]]:
        with self._lock:
            return list(self.calls)

    def _handle_kws_audio(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        self._record("/v1/kws/audio", body)
        return 200, {
            "ok": True,
            "hits": [{"word": "救命", "conf": 0.9, "offset_ms": 400}],
            "latency_ms": 2,
        }

    def _handle_aed_audio(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        self._record("/v1/aed/audio", body)
        return 200, {
            "ok": True,
            "hits": [{"event": "impact", "conf": 0.8, "offset_ms": 600}],
            "speech_prob": 0.6,
            "latency_ms": 3,
        }

    def _handle_grading_audio(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        self._record("/v1/audio", body)
        return 200, {"ok": True, "clue_id": "clue-1", "level": "L2"}

    def _handle_grading_event(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        self._record("/v1/events", body)
        return 200, {"ok": True}

    def start(self) -> "_FakeDownstream":
        self.server.start_background()
        return self

    def stop(self) -> None:
        self.server.stop()


def _split_for(grading_url: str) -> Any:
    """基于内置默认 edge 配置构造 SplitConfig，只替换 grading 地址。"""
    split = load_split_config(None)
    split.grading = ServiceEndpoint("grading", grading_url, True, 2.0)
    return split


def _start_kws_service(grading_url: str):
    service = kws_service.KwsService(
        engine=kws_service.MockKeywordEngine(keywords=["救命"]),
        split=_split_for(grading_url),
        mock=True,
    )
    server = kws_service.create_server(service, host="127.0.0.1", port=0)
    server.start_background()
    return service, server


def _start_aed_service(grading_url: str):
    service = aed_service.AedService(
        engine=aed_service.MockAedEngine(),
        split=_split_for(grading_url),
        mock=True,
    )
    server = aed_service.create_server(service, host="127.0.0.1", port=0)
    server.start_background()
    return service, server


def _audio_payload(samples: np.ndarray, *, node_id: str = "cell-07-bed-01") -> Dict[str, Any]:
    return {
        "audio_b64": encode_wav_b64(samples),
        "sample_rate": SAMPLE_RATE,
        "channels": 1,
        "ts_ms": int(time.time() * 1000),
        "node_id": node_id,
    }


def test_audio_bus_fans_out_one_encoding() -> None:
    """音频只编码一次，kws/aed 收到完全相同的 base64；grading 收到 §3.7 body。"""
    kws = _FakeDownstream("kws").start()
    aed = _FakeDownstream("aed").start()
    grading = _FakeDownstream("grading").start()
    bus = AudioBus(
        kws=ServiceEndpoint("kws", kws.url, True, 2.0),
        aed=ServiceEndpoint("aed", aed.url, True, 2.0),
        grading=ServiceEndpoint("grading", grading.url, True, 2.0),
        box_id="BOX01",
    )
    try:
        samples = _tone(1.0)
        result = bus.dispatch(
            samples=samples,
            node_id="cell-07-bed-01",
            ts_ms=1700000000000,
            meta={"case": "dispatch"},
            clip_ref="BOX01/20260101/000000_001.wav",
            duration_ms=1000,
            energy_db=-20.0,
        )
        assert result.kws_ok and result.aed_ok and result.grading_ok
        assert result.kws_hits[0]["word"] == "救命"
        assert result.aed_hits[0]["event"] == "impact"
        assert abs(result.speech_prob - 0.6) < 1e-6
        assert result.grading is not None and result.grading["clue_id"] == "clue-1"
        kws_body = kws.requests("/v1/kws/audio")[0]
        aed_body = aed.requests("/v1/aed/audio")[0]
        assert kws_body["audio_b64"] == aed_body["audio_b64"], "一次分发：两个服务必须收到同一份音频"
        grading_body = grading.requests("/v1/audio")[0]
        assert grading_body["audio_b64"] == kws_body["audio_b64"]
        assert grading_body["box_id"] == "BOX01"
        assert grading_body["sample_rate"] == SAMPLE_RATE
        assert grading_body["channels"] == 1
        assert grading_body["meta"]["clip_ref"].endswith(".wav")
        assert grading_body["meta"]["duration_ms"] == 1000
        health = bus.health()
        assert health["targets"]["kws"]["ok"] is True
        assert health["targets"]["aed"]["ok"] is True
        assert health["targets"]["grading"]["ok"] is True
        assert health["counters"]["dispatches"] == 1
    finally:
        bus.close()
        kws.stop()
        aed.stop()
        grading.stop()


def test_audio_bus_survives_one_service_down() -> None:
    """AED 关闭时 kws/grading 仍成功，且冷却期内不再对 AED 发起请求。"""
    kws = _FakeDownstream("kws").start()
    grading = _FakeDownstream("grading").start()
    dead_port = _closed_port()
    bus = AudioBus(
        kws=ServiceEndpoint("kws", kws.url, True, 2.0),
        aed=ServiceEndpoint("aed", "http://127.0.0.1:%d" % dead_port, True, 2.0),
        grading=ServiceEndpoint("grading", grading.url, True, 2.0),
        box_id="BOX01",
        cooldown_s=30.0,
    )
    try:
        first = bus.dispatch(
            samples=_tone(0.5),
            node_id="node-down",
            ts_ms=1700000001000,
            meta={},
            duration_ms=500,
            energy_db=-20.0,
        )
        assert first.kws_ok is True
        assert first.aed_ok is False
        assert first.grading_ok is True
        assert "aed" in first.errors
        second = bus.dispatch(
            samples=_tone(0.5),
            node_id="node-down",
            ts_ms=1700000002000,
            meta={},
            duration_ms=500,
            energy_db=-20.0,
        )
        assert "aed" in second.skipped, "冷却期内应跳过已关闭的 AED"
        assert second.kws_ok is True and second.grading_ok is True
    finally:
        bus.close()
        kws.stop()
        grading.stop()


def test_kws_service_health_audio_and_grading_event() -> None:
    """KWS 服务：health 合同字段、/v1/kws/audio hits、命中事件到 grading。"""
    grading = _FakeDownstream("grading").start()
    service, server = _start_kws_service(grading.url)
    try:
        health = get_json(server.base_url + "/health", timeout_s=2.0)
        assert health["ok"] is True
        assert health["ready"] is True
        assert health["model_loaded"] is True
        assert health["service"] == "kws"
        assert isinstance(health["version"], str) and health["version"]
        response = post_json(server.base_url + "/v1/kws/audio", _audio_payload(_tone(0.5)), 2.0)
        assert response["hits"] and response["hits"][0]["word"] == "救命"
        assert response["hits"][0]["offset_ms"] >= 0
        assert "latency_ms" in response
        assert _wait_until(lambda: len(grading.requests("/v1/events")) >= 1, timeout_s=3.0)
        event = grading.requests("/v1/events")[0]
        assert event["type"] == "keyword"
        assert event["kws"][0]["word"] == "救命"
        assert event["audio"]["clip_ref"]
        assert event["meta"]["split_service"] == "kws"
        silent = post_json(
            server.base_url + "/v1/kws/audio",
            _audio_payload(_silence(0.5)),
            2.0,
        )
        assert silent["hits"] == []
        with pytest.raises(ServiceCallError) as excinfo:
            post_json(server.base_url + "/v1/kws/audio", {"sample_rate": SAMPLE_RATE}, 2.0)
        assert excinfo.value.status == 400
    finally:
        server.stop()
        service.stop()
        grading.stop()


def test_aed_service_health_audio_and_grading_event() -> None:
    """AED 服务：health 合同字段、/v1/aed/audio hits、命中事件到 grading。"""
    grading = _FakeDownstream("grading").start()
    service, server = _start_aed_service(grading.url)
    try:
        health = get_json(server.base_url + "/health", timeout_s=2.0)
        assert health["ok"] is True
        assert health["ready"] is True
        assert health["model_loaded"] is True
        assert health["service"] == "aed"
        assert isinstance(health["version"], str) and health["version"]
        response = post_json(server.base_url + "/v1/aed/audio", _audio_payload(_tone(0.5)), 2.0)
        assert response["hits"] and response["hits"][0]["event"] in (
            "scream",
            "impact",
            "glass_break",
            "metal_scrape",
        )
        assert "speech_prob" in response
        assert "latency_ms" in response
        assert _wait_until(lambda: len(grading.requests("/v1/events")) >= 1, timeout_s=3.0)
        event = grading.requests("/v1/events")[0]
        assert event["type"] == "acoustic"
        assert event["aed"][0]["event"] in ("scream", "impact", "glass_break", "metal_scrape")
        assert event["audio"]["clip_ref"]
        assert event["meta"]["split_service"] == "aed"
        silent = post_json(
            server.base_url + "/v1/aed/audio",
            _audio_payload(_silence(0.5)),
            2.0,
        )
        assert silent["hits"] == []
        with pytest.raises(ServiceCallError) as excinfo:
            post_json(server.base_url + "/v1/aed/audio", {}, 2.0)
        assert excinfo.value.status == 400
    finally:
        server.stop()
        service.stop()
        grading.stop()


def _start_ingest(kws_url: str, aed_url: str, grading_url: str, **kwargs: Any):
    """构造并启动 split ingest（端口 0），返回 (app, server, base_url, thread)。"""
    app = ingest_service.build_app(
        kws_url=kws_url,
        aed_url=aed_url,
        grading_url=grading_url,
        enable_cache=False,
        **kwargs,
    )
    # 缩短断句与断流 flush，测试无需等线上默认 1.5 s / 10 s
    app.cfg.ingest.utterance_silence_s = 0.3
    app.cfg.ingest.utterance_min_s = 0.2
    app.cfg.ingest.utterance_idle_flush_s = 0.5
    server = ingest_service.create_server(app, host="127.0.0.1", port=0)
    app.start()
    thread = threading.Thread(target=server.serve_forever, name="ingest-test", daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return app, server, "http://%s:%d" % (host, port), thread


def _stop_ingest(app: Any, server: Any, thread: Any) -> None:
    app.stop()
    server.shutdown()
    server.server_close()
    thread.join(timeout=3.0)


def _upload_utterance(base_url: str, *, node_id: str = "cell-07-bed-01") -> Dict[str, Any]:
    """上传一整句（0.8 s 有声 + 2.0 s 静音）触发断句。"""
    samples = np.concatenate([_tone(0.8), _silence(2.0)]).astype(np.float32)
    payload = {
        "node_id": node_id,
        "ts": int(time.time() * 1000),
        "sample_rate": SAMPLE_RATE,
        "channels": 1,
        "audio_b64": encode_wav_b64(samples),
    }
    return post_json(base_url + "/v1/node/audio", payload, 6.0)


def test_ingest_split_end_to_end() -> None:
    """三服务联调：ingest 断句 -> 一次分发 kws/aed + grading；命中事件到 grading。"""
    grading = _FakeDownstream("grading").start()
    kws_service_obj, kws_server = _start_kws_service(grading.url)
    aed_service_obj, aed_server = _start_aed_service(grading.url)
    app, server, base_url, thread = _start_ingest(kws_server.base_url, aed_server.base_url, grading.url)
    try:
        response = _upload_utterance(base_url)
        assert response["ok"] is True
        assert response["data"]["accepted"] is True
        assert _wait_until(lambda: len(grading.requests("/v1/audio")) >= 1, timeout_s=6.0)
        grading_body = grading.requests("/v1/audio")[0]
        assert grading_body["node_id"] == "cell-07-bed-01"
        assert grading_body["box_id"] == "BOX01"
        assert grading_body["meta"]["duration_ms"] > 0
        # 无 ASR 服务：KWS/AED 命中事件仍由各自服务异步送到 grading
        assert _wait_until(
            lambda: any(e["type"] == "keyword" for e in grading.requests("/v1/events")),
            timeout_s=6.0,
        )
        assert _wait_until(
            lambda: any(e["type"] == "acoustic" for e in grading.requests("/v1/events")),
            timeout_s=6.0,
        )
        keyword_event = next(e for e in grading.requests("/v1/events") if e["type"] == "keyword")
        acoustic_event = next(e for e in grading.requests("/v1/events") if e["type"] == "acoustic")
        # 一次分发：kws/aed 事件里附带的音频与 ingest 送 grading 的音频逐字节一致
        assert keyword_event["audio"]["data_b64"] == grading_body["audio_b64"]
        assert acoustic_event["audio"]["data_b64"] == grading_body["audio_b64"]
        health = get_json(base_url + "/health", timeout_s=2.0)
        assert health["ok"] is True and health["ready"] is True
        assert health["service"] == "ingest"
        assert "version" in health
        targets = health["data"]["downstream"]["targets"]
        assert targets["kws"]["ok"] is True and targets["aed"]["ok"] is True
        assert targets["grading"]["ok"] is True
    finally:
        _stop_ingest(app, server, thread)
        kws_server.stop()
        kws_service_obj.stop()
        aed_server.stop()
        aed_service_obj.stop()
        grading.stop()


def test_ingest_survives_kws_aed_down() -> None:
    """KWS/AED 服务进程关闭：ingest 仍 200、grading 仍收到 /v1/audio。"""
    grading = _FakeDownstream("grading").start()
    dead_kws = "http://127.0.0.1:%d" % _closed_port()
    dead_aed = "http://127.0.0.1:%d" % _closed_port()
    app, server, base_url, thread = _start_ingest(dead_kws, dead_aed, grading.url)
    try:
        response = _upload_utterance(base_url, node_id="node-kws-aed-down")
        assert response["ok"] is True
        assert _wait_until(lambda: len(grading.requests("/v1/audio")) >= 1, timeout_s=6.0)
        assert grading.requests("/v1/audio")[0]["node_id"] == "node-kws-aed-down"
        health = get_json(base_url + "/health", timeout_s=2.0)
        assert health["ready"] is True, "下游全挂时 ingest 仍应 ready（常开服务）"
        targets = health["data"]["downstream"]["targets"]
        assert targets["kws"]["ok"] is False and targets["aed"]["ok"] is False
        assert targets["grading"]["ok"] is True
    finally:
        _stop_ingest(app, server, thread)
        grading.stop()


def test_ingest_skips_disabled_kws_and_aed() -> None:
    """配置关闭 KWS/AED（enabled=false）：ingest 不发请求，但 grading 主链路照常。"""
    grading = _FakeDownstream("grading").start()
    kws = _FakeDownstream("kws").start()
    aed = _FakeDownstream("aed").start()
    app, server, base_url, thread = _start_ingest(
        kws.url,
        aed.url,
        grading.url,
        kws_enabled=False,
        aed_enabled=False,
    )
    try:
        response = _upload_utterance(base_url, node_id="node-disabled")
        assert response["ok"] is True
        assert _wait_until(lambda: len(grading.requests("/v1/audio")) >= 1, timeout_s=6.0)
        assert kws.requests("/v1/kws/audio") == []
        assert aed.requests("/v1/aed/audio") == []
        health = get_json(base_url + "/health", timeout_s=2.0)
        targets = health["data"]["downstream"]["targets"]
        assert targets["kws"]["enabled"] is False and targets["aed"]["enabled"] is False
    finally:
        _stop_ingest(app, server, thread)
        kws.stop()
        aed.stop()
        grading.stop()


def test_stop_aed_service_then_ingest_still_works() -> None:
    """运行中关掉 AED：ingest 不 500、grading 仍收到音频、KWS 事件仍到 grading。"""
    grading = _FakeDownstream("grading").start()
    kws_service_obj, kws_server = _start_kws_service(grading.url)
    aed_service_obj, aed_server = _start_aed_service(grading.url)
    app, server, base_url, thread = _start_ingest(kws_server.base_url, aed_server.base_url, grading.url)
    try:
        assert _upload_utterance(base_url, node_id="node-before-stop")["ok"] is True
        assert _wait_until(lambda: len(grading.requests("/v1/audio")) >= 1, timeout_s=6.0)
        aed_server.stop()
        aed_service_obj.stop()
        audio_before = len(grading.requests("/v1/audio"))
        events_before = len(grading.requests("/v1/events"))
        second = _upload_utterance(base_url, node_id="node-after-stop")
        assert second["ok"] is True
        assert _wait_until(
            lambda: len(grading.requests("/v1/audio")) > audio_before,
            timeout_s=6.0,
        )
        assert _wait_until(
            lambda: len(grading.requests("/v1/events")) > events_before,
            timeout_s=6.0,
        )
        health = get_json(base_url + "/health", timeout_s=2.0)
        assert health["ready"] is True
        assert health["data"]["downstream"]["targets"]["aed"]["ok"] is False
    finally:
        _stop_ingest(app, server, thread)
        kws_server.stop()
        kws_service_obj.stop()
        grading.stop()


def test_legacy_mode_entry_points_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """legacy 模式仍走原 edge.main / edge.ingest_server；拆分入口拒绝启动。"""
    import edge.ingest_server
    import edge.main

    assert callable(edge.main.main)
    assert callable(edge.ingest_server.main)
    monkeypatch.setenv("WSCF_SERVICE_MODE", "legacy")
    split = load_split_config(None)
    assert split.legacy is True
    assert ingest_service.main([]) == 2
    assert kws_service.main([]) == 2
    assert aed_service.main([]) == 2


def test_split_config_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    """显式参数 > 环境变量 > edge.yaml services > 默认值。"""
    monkeypatch.delenv("WSCF_SERVICE_MODE", raising=False)
    monkeypatch.setenv("WSCF_KWS_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("WSCF_AED_ENABLED", "false")
    split = load_split_config(None)
    assert split.mode == "split"
    assert split.kws.url == "http://127.0.0.1:9999"
    assert split.aed.enabled is False
    explicit = load_split_config(None, kws_url="http://127.0.0.1:1234", aed_enabled=True)
    assert explicit.kws.url == "http://127.0.0.1:1234"
    assert explicit.aed.enabled is True
