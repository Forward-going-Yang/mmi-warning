"""LLM 适配器：串行调用本机 vLLM 的 OpenAI 兼容接口，并约束 JSON 输出。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """LLM 调用失败。"""


class LLMNotReady(LLMError):
    """LLM 服务不可达或尚未完成加载。"""


# 进程级串行锁：8GB 显存下并发固定为 1（ADR-0001 / tech-stack §5.1）

_FENCE = chr(96) * 3
_JSON_FENCE = re.compile(_FENCE + r"(?:json)?\s*(.*?)" + _FENCE, re.S | re.I)


def extract_json(text: str) -> Dict[str, Any]:
    """从模型输出中提取第一个合法 JSON 对象，容忍代码围栏与前后闲话。"""
    if not isinstance(text, str) or not text.strip():
        raise LLMError("空响应，无法解析 JSON")
    candidate = text.strip()
    fenced = _JSON_FENCE.search(candidate)
    if fenced:
        candidate = fenced.group(1).strip()
    decoder = json.JSONDecoder()
    starts = [i for i, ch in enumerate(candidate) if ch == "{"][:8]
    for start in starts:
        try:
            value, _ = decoder.raw_decode(candidate[start:])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise LLMError("响应中未找到合法 JSON 对象: %s" % candidate[:200])


class LLMClient:
    """vLLM OpenAI 兼容客户端；上下文上限 2048、并发 1，请求全部串行。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000/v1",
        model: str = "qwen2.5-7b-instruct-awq",
        max_tokens: int = 1024,
        context_limit: int = 2048,
        timeout_s: float = 60.0,
        temperature: float = 0.2,
        max_retries: int = 2,
        max_concurrency: int = 3,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.max_tokens = max(16, int(max_tokens))
        self.context_limit = max(512, int(context_limit))
        self.timeout_s = float(timeout_s)
        self.temperature = float(temperature)
        self.max_retries = max(0, int(max_retries))
        # 额外请求体（按端点能力）：例如 Qwen3 系列需传 chat_template_kwargs.enable_thinking=false
        self.extra_body: Dict[str, Any] = dict(extra_body or {})
        # 有界并发：三员投票需要 3 路并发才能真正用上 vLLM 的批处理。
        # 注意：必须同时把 vLLM 的 --max-num-seqs 调到 >= 该值，否则请求在服务端排队。
        concurrency = max(1, int(max_concurrency or 1))
        self._sem = threading.BoundedSemaphore(concurrency)
        self._lock = threading.Lock()  # 仅用于非请求类共享状态（保留兼容）

    # ---------- 底层 HTTP ----------

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        url = path if path.startswith("http") else self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout_s) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise LLMError("HTTP %s: %s" % (exc.code, detail)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMNotReady("LLM 服务不可达 (%s): %s" % (url, exc)) from exc
        try:
            return json.loads(body)
        except ValueError as exc:
            raise LLMError("响应不是 JSON: %s" % body[:200]) from exc

    def is_ready(self, timeout: float = 2.0) -> bool:
        """探测 /models，用于健康检查（不会加载模型）。"""
        try:
            data = self._request("GET", "/models", timeout=timeout)
            return bool(data.get("data"))
        except LLMError:
            return False

    # ---------- 上下文裁剪 ----------

    def _prompt_budget_chars(self) -> int:
        # 保守按 1 字符约等于 1 token 计，为 2048 上下文里的生成预留 max_tokens
        return max(256, self.context_limit - self.max_tokens - 32)

    def _fit_messages(self, messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """把消息压进上下文预算：保留 system，只保留最后一条非 system 消息。"""
        budget = self._prompt_budget_chars()
        system_msgs = [dict(m) for m in messages if m.get("role") == "system"]
        others = [dict(m) for m in messages if m.get("role") != "system"]
        system_chars = sum(len(m.get("content", "")) for m in system_msgs)
        if system_chars > budget:
            system_msgs = system_msgs[-1:]
            system_msgs[0]["content"] = self._clip(system_msgs[0].get("content", ""), budget)
            system_chars = len(system_msgs[0]["content"])
        remaining = max(128, budget - system_chars)
        if others:
            keep = others[-1]
            keep["content"] = self._clip(keep.get("content", ""), remaining)
            others = [keep]
        return system_msgs + others

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        head = max(1, limit * 2 // 3)
        tail = max(1, limit - head - 8)
        return text[:head] + "\n...\n" + text[-tail:]

    # ---------- 对话 ----------

    def chat(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        json_mode: bool = False,
        timeout_s: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> str:
        """单轮对话；内部串行并重试，返回文本内容。"""
        fitted = self._fit_messages(messages)
        limit = self.max_tokens if max_tokens is None else max(16, int(max_tokens))
        limit = min(limit, self.context_limit - 64)
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": fitted,
            "max_tokens": limit,
            "temperature": self.temperature if temperature is None else float(temperature),
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.extra_body:
            for key, value in self.extra_body.items():
                payload.setdefault(key, value)

        last_error: Optional[Exception] = None
        with self._sem:
            max_attempts = self.max_retries if retries is None else max(0, int(retries))
            for attempt in range(max_attempts + 1):
                try:
                    try:
                        data = self._request(
                            "POST", "/chat/completions", payload, timeout=timeout_s
                        )
                    except LLMError as exc:
                        # vLLM 不支持 response_format 时退化为提示词约束
                        if json_mode and "response_format" in payload and "400" in str(exc):
                            payload.pop("response_format", None)
                            data = self._request(
                                "POST", "/chat/completions", payload, timeout=timeout_s
                            )
                        else:
                            raise
                    choices = data.get("choices") or []
                    if not choices:
                        raise LLMError("响应缺少 choices: %s" % str(data)[:200])
                    content = (choices[0].get("message") or {}).get("content")
                    if not isinstance(content, str) or not content.strip():
                        raise LLMError("响应内容为空")
                    return content.strip()
                except LLMNotReady:
                    raise
                except LLMError as exc:
                    last_error = exc
                    if attempt >= self.max_retries:
                        break
                    time.sleep(0.5 * (2 ** attempt))
        raise LLMError("LLM 调用失败: %s" % last_error)

    def chat_json(
        self,
        messages: List[Dict[str, str]],
        schema_hint: Optional[str] = None,
        attempts: int = 2,
        max_tokens: Optional[int] = None,
        timeout_s: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """要求模型只输出 JSON，并做本地解析与一次修复重试。

        timeout_s / retries / max_tokens 为可选覆盖：对话级批注（R8）需要 20s 超时、
        单次调用，避免慢请求占用判级用的模型并发槽。
        """
        system = (
            "你是结构化输出模块。只输出一个 JSON 对象，不要 Markdown 代码围栏，"
            "不要解释。字段必须严格使用给定键名。"
        )
        if schema_hint:
            system += "\nJSON 结构：" + schema_hint
        base = [{"role": "system", "content": system}] + [
            dict(m) for m in messages if m.get("role") != "system"
        ]
        last_error: Optional[Exception] = None
        for _ in range(max(1, attempts)):
            raw = self.chat(
                base,
                json_mode=True,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
                retries=retries,
            )
            try:
                return extract_json(raw)
            except LLMError as exc:
                last_error = exc
                # 保留原证据提示，把修复要求追加到最后一条 user 消息
                corrected = [dict(item) for item in base]
                corrected[-1]["content"] = corrected[-1].get("content", "") + (
                    "\n\n上一条输出无法解析为 JSON（%s）。请只重新输出合法 JSON。" % exc
                )
                base = corrected
        raise LLMError("JSON 解析失败: %s" % last_error)

    def chat_text(self, system: str, user: str, max_tokens: Optional[int] = None) -> str:
        """便捷接口：一段 system + 一段 user。"""
        return self.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=max_tokens,
        )


_CLIENTS: Dict[str, LLMClient] = {}
_CLIENTS_LOCK = threading.Lock()


def get_llm(config: Any) -> LLMClient:
    """按配置返回进程内单例客户端。"""
    key = "%s|%s|%s|%s" % (
        config.llm.base_url,
        config.llm.model,
        config.llm.max_tokens,
        config.llm.context_limit,
    )
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = LLMClient(
                base_url=config.llm.base_url,
                model=config.llm.model,
                max_tokens=config.llm.max_tokens,
                context_limit=config.llm.context_limit,
                timeout_s=config.llm.timeout_s,
                temperature=config.llm.temperature,
                max_retries=config.llm.max_retries,
                max_concurrency=getattr(config.llm, "max_concurrency", 3),
            )
            _CLIENTS[key] = client
        return client
