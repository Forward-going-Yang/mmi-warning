"""离线单测：边缘 GET /v1/clips/<clip_ref>（加密缓存片段回听）。

运行（开发机需 numpy；有 cryptography 时额外覆盖真实 AES-GCM Cache）：
    .venv-portal/bin/python scripts/test_edge_clip_api.py
或：
    python3 -m unittest scripts.test_edge_clip_api -v
    python3 scripts/test_edge_clip_api.py -v

覆盖：
1. 200：返回真实 PCM16 单声道 WAV（Content-Type / inline 文件名 / 时长 / Cache-Control）；
2. 200：clip_ref 里的 "/" 被 %2F 编码时仍能命中（URL 解码）；
3. 404：不存在的 clip_ref、空 ref、非 .wav 后缀；
4. 404：绝对路径、".."、%2e%2e%2f 等越界 ref（路径穿越不读盘、不泄露路径）；
5. 403：配置 WSCF_EDGE_CLIP_TOKEN 后缺 token / token 不匹配；匹配时 200；
6. 403：未配置 token 时仍受 allow_cidrs 白名单约束（本机 127.0.0.1 放行）；
7. 410：文件还在磁盘但 mtime 超过 retain_days（滚动清理删除前的窗口）；
8. 500：密文损坏（wave 解码失败）-> E_CLIP_ERROR；
9. INFO 日志包含 clip_ref / bytes / 客户端 IP / elapsed_ms；
10. 未知路径提示包含 /v1/clips/<clip_ref>。

关于测试替身：本机 .venv-portal 只有 numpy、没有 cryptography，真实 Cache 的
AES-GCM 初始化会失败；因此默认用 _PlaintextCache（继承 Cache，只把 _encrypt/_decrypt
换成明文），save_clip / load_clip / _clip_path / _encode_wav 仍全部是生产代码，
所以路径越界、损坏、过期等分支得到真实覆盖。装有 cryptography 时，RealCacheClipApiTest
会自动用真实加密 Cache 再跑一遍同一组用例。
"""
from __future__ import annotations

import http.client
import io
import itertools
import json
import os
import posixpath
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
import wave
from pathlib import Path
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

from edge import ingest_server  # noqa: E402
from edge.cache import Cache  # noqa: E402

try:  # 只有装了 cryptography 才能构造真实 Cache（见模块 docstring）
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401

    HAS_CRYPTOGRAPHY = True
except Exception:  # pragma: no cover - 由本机环境决定
    HAS_CRYPTOGRAPHY = False

SAMPLE_RATE = 16000
TEST_KEY_HEX = "ab" * 32  # 仅测试用密钥，不是生产密钥
_MISSING = object()


def _sine_wave(seconds: float, freq: float = 440.0, rate: int = SAMPLE_RATE) -> np.ndarray:
    """生成一段 float32 单声道正弦波（测试音频，无外部素材依赖）。"""
    count = max(1, int(round(seconds * rate)))
    t = np.arange(count, dtype=np.float32) / float(rate)
    return (0.35 * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


class _PlaintextCache(Cache):
    """测试替身：把 AES-GCM 换成明文，其余全部复用真实 Cache 实现。

    显式绕过 cryptography 依赖，但 save_clip / load_clip / _clip_path /
    _encode_wav / _atomic_write 都是生产代码，因此本用例验证的路径校验、
    WAV 编解码、损坏文件处理与线上行为一致（仅少了加密那一层）。
    """

    def __init__(self, directory: str, retain_days: int = 7) -> None:
        """只初始化 Cache 的文件布局，不加载密钥/加密库。"""
        self.root = Path(directory).resolve()
        self.retain_days = int(retain_days)
        self.key_env = "WSCF_CACHE_KEY"
        self.max_outbox = 8
        self.clips_dir = self.root / "clips"
        self.outbox_dir = self.root / "outbox"
        for path in (self.root, self.clips_dir, self.outbox_dir):
            path.mkdir(parents=True, exist_ok=True)

    def _encrypt(self, plaintext: bytes, aad: bytes) -> bytes:
        """测试替身：不加密，直接落盘 WAV 明文。"""
        return plaintext

    def _decrypt(self, blob: bytes, aad: bytes, source: str) -> bytes:
        """测试替身：不解密，直接返回文件内容（损坏文件仍会在 wave 解码处报错）。"""
        return blob


class _ClipApiTestMixin:
    """公共用例/夹具（mixin，不直接继承 TestCase，避免基类被重复收集跑两遍）。"""

    cache_cls = _PlaintextCache
    retain_days = 7

    @classmethod
    def setUpClass(cls) -> None:
        """建临时缓存目录、最小 IngestApp、真实 HTTP 服务（不加载 KWS/AED 模型）。"""
        cls._tmpdir = tempfile.mkdtemp(prefix="wscf-edge-clip-")
        cls.addClassCleanup(shutil.rmtree, cls._tmpdir, True)
        cls.cache = cls.cache_cls(cls._tmpdir, retain_days=cls.retain_days)
        # 隔离宿主机环境变量，避免外部 token 影响断言
        cls._saved_token = os.environ.pop(ingest_server.CLIP_TOKEN_ENV, _MISSING)
        cls.addClassCleanup(cls._restore_class_env)
        # 用 object.__new__ 跳过 IngestApp.__init__（那会构建整套识别链路）：
        # handle_clip/is_allowed 只需要 service.cache 与 allow_networks 两个属性。
        cls.app = object.__new__(ingest_server.IngestApp)
        cls.app.service = types.SimpleNamespace(cache=cls.cache)
        cls.app.allow_networks = ingest_server._parse_cidrs(["127.0.0.1/32"])
        cls.server = ingest_server._IngestHTTPServer(("127.0.0.1", 0), cls.app)
        cls.port = int(cls.server.server_address[1])
        cls.thread = threading.Thread(
            target=cls.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="clips-test-server",
            daemon=True,
        )
        cls.thread.start()
        cls.addClassCleanup(cls._stop_server)

    @classmethod
    def _restore_class_env(cls) -> None:
        """还原宿主机原有的 WSCF_EDGE_CLIP_TOKEN。"""
        if cls._saved_token is _MISSING:
            os.environ.pop(ingest_server.CLIP_TOKEN_ENV, None)
        else:
            os.environ[ingest_server.CLIP_TOKEN_ENV] = str(cls._saved_token)

    @classmethod
    def _stop_server(cls) -> None:
        """关闭测试 HTTP 服务并等监听线程退出。"""
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5.0)

    def setUp(self) -> None:
        """每个用例清掉 token、分配唯一 box_id，避免用例之间互相干扰。"""
        self._prev_token = os.environ.pop(ingest_server.CLIP_TOKEN_ENV, _MISSING)
        self.addCleanup(self._restore_token)
        self._seq = itertools.count()
        self._box = "BOX" + uuid.uuid4().hex[:8].upper()

    def _restore_token(self) -> None:
        """还原本用例开始前的 token 环境变量。"""
        if self._prev_token is _MISSING:
            os.environ.pop(ingest_server.CLIP_TOKEN_ENV, None)
        else:
            os.environ[ingest_server.CLIP_TOKEN_ENV] = str(self._prev_token)

    def _set_token(self, value) -> None:
        """在当前用例内设置（None = 清空）WSCF_EDGE_CLIP_TOKEN。"""
        if value is None:
            os.environ.pop(ingest_server.CLIP_TOKEN_ENV, None)
        else:
            os.environ[ingest_server.CLIP_TOKEN_ENV] = str(value)

    # ---------- HTTP / 缓存辅助 ----------

    def _get(self, path: str, headers=None, timeout: float = 5.0):
        """发一个 GET，返回 (状态码, 小写响应头 dict, 响应体 bytes)。"""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("GET", path, headers=dict(headers or {}))
            response = conn.getresponse()
            body = response.read()
            return (
                int(response.status),
                {str(k).lower(): str(v) for k, v in response.getheaders()},
                body,
            )
        finally:
            conn.close()

    def _get_clip(self, clip_ref: str, token=None):
        """按正常客户端方式请求片段（保留 "/"，仅编码其他字符）。"""
        path = ingest_server.CLIP_PATH_PREFIX + quote(str(clip_ref), safe="/")
        headers = {}
        if token is not None:
            headers[ingest_server.CLIP_TOKEN_HEADER] = str(token)
        return self._get(path, headers)

    def _save_clip(self, seconds: float = 1.0, freq: float = 440.0):
        """往临时缓存里写一个真实片段，返回 ClipResult。"""
        ts_ms = int(time.time() * 1000) + next(self._seq)
        samples = _sine_wave(seconds, freq)
        return self.cache.save_clip(samples, SAMPLE_RATE, self._box, ts_ms)

    @staticmethod
    def _json_body(body: bytes):
        """解析 JSON 响应体。"""
        return json.loads(body.decode("utf-8"))

    # ---------- 用例 ----------

    def test_200_returns_playable_wav(self) -> None:
        """200：audio/wav + inline 文件名 + PCM16 单声道 + 正确时长。"""
        clip = self._save_clip(seconds=1.0)
        status, headers, body = self._get_clip(clip.clip_ref)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "audio/wav")
        basename = posixpath.basename(clip.clip_ref)
        self.assertEqual(
            headers.get("content-disposition"), 'inline; filename="%s"' % basename
        )
        self.assertEqual(headers.get("cache-control"), "private, no-store")
        self.assertEqual(headers.get("content-length"), str(len(body)))
        with wave.open(io.BytesIO(body), "rb") as handle:
            self.assertEqual(handle.getnchannels(), 1)
            self.assertEqual(handle.getsampwidth(), 2)
            self.assertEqual(handle.getframerate(), SAMPLE_RATE)
            self.assertEqual(handle.getnframes(), int(round(SAMPLE_RATE * 1.0)))
        self.assertTrue(body.startswith(b"RIFF"))

    def test_200_accepts_percent_encoded_slash(self) -> None:
        """200：clip_ref 内的 "/" 被 %2F 编码时仍要能命中（服务端 URL 解码）。"""
        clip = self._save_clip(seconds=0.5)
        encoded = quote(clip.clip_ref, safe="")
        self.assertIn("%2F", encoded)
        status, headers, body = self._get(
            ingest_server.CLIP_PATH_PREFIX + encoded
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "audio/wav")
        with wave.open(io.BytesIO(body), "rb") as handle:
            self.assertEqual(handle.getnframes(), int(round(SAMPLE_RATE * 0.5)))

    def test_404_unknown_clip(self) -> None:
        """404：缓存里没有的 clip_ref。"""
        status, headers, body = self._get_clip("BOX01/20261206/000000_001.wav")
        self.assertEqual(status, 404)
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(self._json_body(body), {"error": {"code": "E_CLIP_NOT_FOUND"}})

    def test_404_empty_ref(self) -> None:
        """404：/v1/clips 与 /v1/clips/ 都没有 clip_ref。"""
        for path in ("/v1/clips", ingest_server.CLIP_PATH_PREFIX):
            status, _, body = self._get(path)
            self.assertEqual(status, 404, path)
            self.assertEqual(
                self._json_body(body), {"error": {"code": "E_CLIP_NOT_FOUND"}}, path
            )

    def test_404_invalid_and_traversal_refs(self) -> None:
        """404：非 .wav、绝对路径、".."、%2e%2e%2f 路径穿越一律拒绝。"""
        clip = self._save_clip()
        non_wav = clip.clip_ref[:-4] + ".bin"
        # (说明, 实际请求路径)：一部分用端到端编码，一部分保留编码形态直接打服务端
        cases = [
            ("non_wav", self._clip_path(non_wav)),
            ("absolute", ingest_server.CLIP_PATH_PREFIX + "/etc/passwd"),
            ("dotdot_wav", self._clip_path("../etc/passwd.wav")),
            ("nested_dotdot", self._clip_path("BOX01/../../etc/passwd.wav")),
            ("encoded_dotdot", ingest_server.CLIP_PATH_PREFIX
             + "BOX01/%2e%2e/%2e%2e/etc/passwd.wav"),
            ("encoded_slash_dotdot", ingest_server.CLIP_PATH_PREFIX
             + "..%2F..%2Fetc%2Fpasswd.wav"),
            # NUL 字节：pathlib 直接拒绝（ValueError），也必须落 404 而不是 500
            ("null_byte", ingest_server.CLIP_PATH_PREFIX + "BOX01/%00.wav"),
            # 超长文件名：stat 报 ENAMETOOLONG，同样按不存在处理
            ("overlong", ingest_server.CLIP_PATH_PREFIX + "A" * 300 + ".wav"),
        ]
        for name, request_path in cases:
            status, _, body = self._get(request_path)
            self.assertEqual(status, 404, name)
            self.assertEqual(
                self._json_body(body),
                {"error": {"code": "E_CLIP_NOT_FOUND"}},
                name,
            )

    def _clip_path(self, clip_ref: str) -> str:
        """按普通客户端方式拼 clips URL（保留 "/"，编码空格等特殊字符）。"""
        return ingest_server.CLIP_PATH_PREFIX + quote(str(clip_ref), safe="/")

    def test_clip_filename_is_header_safe(self) -> None:
        """Content-Disposition 文件名只保留白名单字符，防头注入。"""
        name = ingest_server._clip_filename('BOX01/x"y\r\nSet-Cookie: z.wav')
        self.assertNotIn('"', name)
        self.assertNotIn("\r", name)
        self.assertNotIn("\n", name)
        self.assertTrue(name.endswith(".wav"))
        self.assertEqual(
            ingest_server._clip_filename("BOX01/20261206/134512_001.wav"),
            "134512_001.wav",
        )

    def test_404_when_cache_has_no_path_resolver(self) -> None:
        """没有 _clip_path 的缓存替身：load_clip 的 CacheError 仍按 404 处理。"""
        from edge.cache import CacheError

        class _NoResolverCache:
            retain_days = 7

            def load_clip(self, clip_ref):
                raise CacheError("片段不存在: %s" % clip_ref)

        status, body, headers = ingest_server.serve_clip(
            _NoResolverCache(), "BOX01/20261206/000000_001.wav", "127.0.0.1", None
        )
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body.decode("utf-8")), {"error": {"code": "E_CLIP_NOT_FOUND"}})

    def test_403_when_token_configured_and_missing(self) -> None:
        """403：配置 token 后不带 X-Edge-Token。"""
        clip = self._save_clip()
        self._set_token("s3cret-edge-token")
        status, headers, body = self._get_clip(clip.clip_ref)
        self.assertEqual(status, 403)
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(self._json_body(body), {"error": {"code": "E_FORBIDDEN"}})

    def test_403_when_token_mismatch(self) -> None:
        """403：token 不匹配（完全匹配语义，不允许前缀/忽略大小写）。"""
        clip = self._save_clip()
        self._set_token("s3cret-edge-token")
        for wrong in ("wrong-token", "S3CRET-EDGE-TOKEN", "s3cret-edge-token "):
            status, _, body = self._get_clip(clip.clip_ref, token=wrong)
            self.assertEqual(status, 403, wrong)
            self.assertEqual(
                self._json_body(body), {"error": {"code": "E_FORBIDDEN"}}, wrong
            )

    def test_200_when_token_matches(self) -> None:
        """200：X-Edge-Token 与环境变量完全一致时放行。"""
        self._set_token("s3cret-edge-token")
        clip = self._save_clip(seconds=0.5)
        status, headers, body = self._get_clip(
            clip.clip_ref, token="s3cret-edge-token"
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "audio/wav")
        self.assertTrue(body.startswith(b"RIFF"))

    def test_200_when_token_unset_depends_on_cidrs(self) -> None:
        """200：未配置 token 时不做请求头鉴权，仅受 allow_cidrs（127.0.0.1）约束。"""
        self._set_token(None)
        clip = self._save_clip(seconds=0.5)
        status, _, _ = self._get_clip(clip.clip_ref)
        self.assertEqual(status, 200)
        status, _, _ = self._get_clip(clip.clip_ref, token="anything")
        self.assertEqual(status, 200)

    def test_403_by_allow_cidrs_when_token_unset(self) -> None:
        """403：未配置 token 时，来源 IP 不在 allow_cidrs 仍被现有白名单拒绝。"""
        self._set_token(None)
        original = self.app.allow_networks
        self.app.allow_networks = ingest_server._parse_cidrs(["10.0.0.0/8"])
        try:
            status, _, body = self._get(
                ingest_server.CLIP_PATH_PREFIX + "BOX01/20261206/000000_001.wav"
            )
        finally:
            self.app.allow_networks = original
        self.assertEqual(status, 403)
        self.assertEqual(self._json_body(body)["error"]["code"], "E_FORBIDDEN")

    def test_410_expired_clip(self) -> None:
        """410：文件还在磁盘上但 mtime 超过 retain_days -> E_CLIP_EXPIRED。"""
        clip = self._save_clip()
        path = self.cache._clip_path(clip.clip_ref)
        old = time.time() - (self.retain_days + 1) * 86400.0
        os.utime(path, (old, old))
        status, _, body = self._get_clip(clip.clip_ref)
        self.assertEqual(status, 410)
        self.assertEqual(self._json_body(body), {"error": {"code": "E_CLIP_EXPIRED"}})

    def test_500_corrupt_clip(self) -> None:
        """500：文件损坏（解不出 WAV）-> E_CLIP_ERROR，不把内部细节回给调用方。"""
        clip = self._save_clip()
        path = self.cache._clip_path(clip.clip_ref)
        path.write_bytes(b"WSCF1" + b"\x00" * 64)
        status, headers, body = self._get_clip(clip.clip_ref)
        self.assertEqual(status, 500)
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(self._json_body(body), {"error": {"code": "E_CLIP_ERROR"}})

    def test_info_log_contains_ref_bytes_ip_elapsed(self) -> None:
        """INFO 日志：clip_ref / bytes / 客户端 IP / elapsed_ms 四要素齐全。"""
        clip = self._save_clip(seconds=0.5)
        with self.assertLogs("edge.ingest_server", level="INFO") as captured:
            status, _, body = self._get_clip(clip.clip_ref)
        self.assertEqual(status, 200)
        joined = "\n".join(captured.output)
        self.assertIn("CLIP", joined)
        self.assertIn("clip_ref=%s" % clip.clip_ref, joined)
        self.assertIn("bytes=%d" % len(body), joined)
        self.assertIn("ip=127.0.0.1", joined)
        self.assertIn("elapsed_ms=", joined)

    def test_unknown_path_hint_lists_clip_route(self) -> None:
        """未知路径提示里要列出 /v1/clips/<clip_ref>，方便现场排查。"""
        status, _, body = self._get("/no-such-route")
        self.assertEqual(status, 404)
        payload = self._json_body(body)
        self.assertEqual(payload["error"]["code"], "E_NOT_FOUND")
        self.assertIn("/v1/clips/<clip_ref>", payload["error"]["message"])


class PlaintextCacheClipApiTest(_ClipApiTestMixin, unittest.TestCase):
    """默认用例：无需 cryptography（明文替身跑真实 Cache 逻辑）。"""


@unittest.skipUnless(
    HAS_CRYPTOGRAPHY, "本机缺少 cryptography，跳过真实 AES-GCM Cache 用例"
)
class RealCacheClipApiTest(_ClipApiTestMixin, unittest.TestCase):
    """真实 AES-GCM Cache：验证加密落盘/解密回放链路（有 cryptography 时启用）。"""

    cache_cls = Cache

    @classmethod
    def setUpClass(cls) -> None:
        """临时设置测试密钥（64 位十六进制），用例结束后还原。"""
        cls._prev_key = os.environ.get("WSCF_CACHE_KEY")
        os.environ["WSCF_CACHE_KEY"] = TEST_KEY_HEX
        cls.addClassCleanup(cls._restore_key)
        super().setUpClass()

    @classmethod
    def _restore_key(cls) -> None:
        """还原宿主机原有的 WSCF_CACHE_KEY。"""
        if cls._prev_key is None:
            os.environ.pop("WSCF_CACHE_KEY", None)
        else:
            os.environ["WSCF_CACHE_KEY"] = str(cls._prev_key)


def main() -> int:
    """脚本入口：直接运行本文件时执行 unittest。"""
    unittest.main(module=__name__, verbosity=2, exit=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
