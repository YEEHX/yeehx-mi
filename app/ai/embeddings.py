"""OpenAI-compatible embeddings 客户端。

失败约定：网络、HTTP、响应结构和向量维度错误都不会向上抛；统一返回
``ok=False, degraded=True``，调用方应立即退回现有关键词搜索。云端 endpoint 会收到
传入的文本；本模块不会发送素材图片，也不会在错误或 repr 中暴露 API key。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import ipaddress
import json
import math
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

import numpy as np
import requests

from app.ai.provenance import privacy_disclosure


DEFAULT_BATCH_SIZE = 64
DEFAULT_TIMEOUT = 30.0
_REQUEST_ERRORS = (requests.RequestException, OSError, ValueError, TypeError, KeyError,
                   AttributeError, OverflowError)


def _endpoint(value: Any) -> str:
    return str(value or "").strip().rstrip("/")


def _is_loopback_endpoint(value: str) -> bool:
    try:
        host = (urlparse(value).hostname or "").lower()
    except (TypeError, ValueError):
        return False
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _safe_error(value: Any, secret: str = "") -> str:
    message = str(value or "")
    if secret:
        message = message.replace(secret, "<redacted>")
    return message


def embedding_profile(cfg=None, *, base_url: str | None = None,
                      model: str | None = None, provider: str | None = None,
                      timeout: float | None = None) -> dict[str, Any]:
    """解析可安全持久化到任务表的 embedding 配置（刻意不含任何密钥）。"""
    follow_vision = bool(getattr(cfg, "embedding_follow_vision", False))
    endpoint = _endpoint(
        base_url if base_url is not None else
        (getattr(cfg, "base_url", "") if follow_vision else
         (getattr(cfg, "embedding_base_url", None) or getattr(cfg, "base_url", "")))
    )
    chosen_model = str(
        model if model is not None else getattr(cfg, "embedding_model", "") or ""
    ).strip()
    raw_provider = str(
        provider if provider is not None else
        (getattr(cfg, "provider", "auto") if follow_vision
         else getattr(cfg, "embedding_provider", "auto")) or "auto"
    ).strip().lower()
    if raw_provider not in {"local", "api"}:
        local_url = _endpoint(getattr(cfg, "local_base_url", ""))
        api_url = _endpoint(getattr(cfg, "api_base_url", ""))
        if endpoint and local_url and endpoint == local_url:
            chosen_provider = "local"
        elif endpoint and api_url and endpoint == api_url:
            chosen_provider = "api"
        else:
            chosen_provider = "local" if _is_loopback_endpoint(endpoint) else "api"
    else:
        chosen_provider = raw_provider
    chosen_timeout = (timeout if timeout is not None
                      else getattr(cfg, "embedding_timeout", DEFAULT_TIMEOUT))
    try:
        chosen_timeout = float(chosen_timeout)
    except (TypeError, ValueError, OverflowError):
        chosen_timeout = DEFAULT_TIMEOUT
    return {
        "model": chosen_model,
        "base_url": endpoint,
        "provider": chosen_provider,
        "timeout": chosen_timeout,
    }


def embedding_profile_id(profile: dict[str, Any]) -> str:
    """标识会改变向量空间的非秘密配置；timeout 与密钥轮换不应触发重建。"""
    payload = json.dumps({
        "model": str(profile.get("model") or ""),
        "base_url": _endpoint(profile.get("base_url")),
        "provider": str(profile.get("provider") or "").strip().lower(),
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def resolve_embedding_api_key(cfg=None, *, profile: dict[str, Any] | None = None) -> str:
    """按 embedding 自身配置选择密钥；不会因视觉模型当前是本地而误用本地 key。"""
    if bool(getattr(cfg, "embedding_follow_vision", False)):
        return str(getattr(cfg, "api_key", "") or "")
    independent = str(getattr(cfg, "embedding_api_key", "") or "")
    if independent:
        return independent
    effective = profile or embedding_profile(cfg)
    if str(effective.get("provider") or "") == "local":
        return str(getattr(cfg, "local_api_key", None)
                   if getattr(cfg, "local_api_key", None) is not None
                   else getattr(cfg, "api_key", "") or "")
    remote = getattr(cfg, "remote_api_key", None)
    if remote is None:
        remote = getattr(cfg, "api_key", "")
    return str(remote or "")


def _failure(error: str, *, model: str, provider: str, privacy: dict,
             failed_batch: int = 0, completed: int = 0) -> dict[str, Any]:
    return {
        "ok": False,
        "degraded": True,
        "vectors": [],
        "model": model,
        "provider": provider,
        "usage": {},
        "error": str(error)[:500],
        "failed_batch": failed_batch,
        "completed": completed,
        "privacy": privacy,
    }


def _merge_usage(total: dict[str, int], value: Any) -> None:
    if not isinstance(value, dict):
        return
    for key in ("prompt_tokens", "total_tokens", "input_tokens"):
        try:
            total[key] = total.get(key, 0) + max(0, int(value.get(key, 0) or 0))
        except (TypeError, ValueError):
            continue


def _parse_vectors(body: dict, expected: int) -> tuple[list[np.ndarray], str]:
    data = body.get("data")
    if not isinstance(data, list) or len(data) != expected:
        raise ValueError(f"embeddings 返回数量异常：期望 {expected}，实际 {len(data) if isinstance(data, list) else 0}")
    ordered: list[np.ndarray | None] = [None] * expected
    for fallback_index, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError("embeddings data 项不是对象")
        try:
            index = int(item.get("index", fallback_index))
        except (TypeError, ValueError):
            raise ValueError("embeddings index 非整数") from None
        if index < 0 or index >= expected or ordered[index] is not None:
            raise ValueError("embeddings index 缺失、重复或越界")
        vector = np.asarray(item.get("embedding"), dtype=np.float32)
        if vector.ndim != 1 or vector.size == 0 or not np.isfinite(vector).all():
            raise ValueError("embeddings 向量为空、非一维或含非有限值")
        ordered[index] = np.ascontiguousarray(vector, dtype=np.float32)
    vectors = [v for v in ordered if v is not None]
    if len(vectors) != expected:
        raise ValueError("embeddings 响应缺少向量")
    return vectors, str(body.get("model") or "")


def embed_texts(texts: Sequence[str], cfg=None, *, base_url: str | None = None,
                api_key: str | None = None, model: str | None = None,
                provider: str | None = None, timeout: float | None = None,
                batch_size: int = DEFAULT_BATCH_SIZE, dimensions: int | None = None,
                requester: Callable[..., Any] | None = None) -> dict[str, Any]:
    """批量取得 float32 向量；任何一批失败则整次显式降级，避免半索引状态。"""
    items = [str(text or "") for text in texts]
    profile = embedding_profile(
        cfg, base_url=base_url, model=model, provider=provider, timeout=timeout,
    )
    endpoint = str(profile["base_url"])
    chosen_model = str(profile["model"])
    chosen_provider = str(profile["provider"])
    key = str(api_key if api_key is not None
              else resolve_embedding_api_key(cfg, profile=profile))
    privacy = privacy_disclosure(provider=chosen_provider, base_url=endpoint, sends=("embedding_text",))
    if not items:
        return {"ok": True, "degraded": False, "vectors": [], "model": chosen_model,
                "provider": chosen_provider, "usage": {}, "error": None,
                "batches": 0, "privacy": privacy}
    if not endpoint:
        return _failure("未配置 embeddings base_url", model=chosen_model,
                        provider=chosen_provider, privacy=privacy)
    if not chosen_model:
        return _failure("未配置 embedding_model（不要默认复用视觉模型）", model="",
                        provider=chosen_provider, privacy=privacy)
    try:
        wait = max(0.1, float(profile["timeout"]))
        chosen_dimensions = None if dimensions is None else max(1, int(dimensions))
        if not math.isfinite(wait):
            raise ValueError("timeout 必须是有限数字")
    except (TypeError, ValueError, OverflowError) as exc:
        return _failure(f"embeddings 参数无效: {exc}", model=chosen_model,
                        provider=chosen_provider, privacy=privacy)
    try:
        size = max(1, min(int(batch_size or DEFAULT_BATCH_SIZE), 2048))
    except (TypeError, ValueError):
        size = DEFAULT_BATCH_SIZE
    post = requester or requests.post
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    vectors: list[np.ndarray] = []
    usage: dict[str, int] = {}
    actual_model = chosen_model
    response_model_seen: str | None = None
    expected_dim: int | None = None
    batches = 0
    for offset in range(0, len(items), size):
        batch = items[offset:offset + size]
        payload: dict[str, Any] = {"model": chosen_model, "input": batch, "encoding_format": "float"}
        if chosen_dimensions is not None:
            payload["dimensions"] = chosen_dimensions
        try:
            response = post(f"{endpoint}/embeddings", json=payload, headers=headers, timeout=wait)
            if int(response.status_code) != 200:
                # 第三方正文可能回显请求头；错误结果只带状态码，绝不转发服务端原文。
                return _failure(f"embeddings HTTP {response.status_code}", model=actual_model,
                                provider=chosen_provider, privacy=privacy,
                                failed_batch=batches, completed=len(vectors))
            body = response.json()
            parsed, response_model = _parse_vectors(body, len(batch))
            if response_model:
                if response_model_seen is not None and response_model_seen != response_model:
                    raise ValueError(
                        f"embeddings 分批返回了不同模型：{response_model_seen} / {response_model}"
                    )
                response_model_seen = response_model
                actual_model = response_model
            for vector in parsed:
                if expected_dim is None:
                    expected_dim = int(vector.size)
                elif vector.size != expected_dim:
                    raise ValueError(f"embeddings 维度不一致：{vector.size} != {expected_dim}")
            vectors.extend(parsed)
            _merge_usage(usage, body.get("usage"))
            batches += 1
        except _REQUEST_ERRORS as exc:
            return _failure(f"embeddings 调用失败: {_safe_error(exc, key)}", model=actual_model,
                            provider=chosen_provider, privacy=privacy,
                            failed_batch=batches, completed=len(vectors))
    return {
        "ok": True,
        "degraded": False,
        "vectors": vectors,
        "model": actual_model,
        "provider": chosen_provider,
        "usage": usage,
        "error": None,
        "batches": batches,
        "dimension": expected_dim or 0,
        "privacy": privacy,
    }


@dataclass(repr=False)
class OpenAIEmbeddingsClient:
    base_url: str
    api_key: str
    model: str
    provider: str = "api"
    timeout: float = DEFAULT_TIMEOUT
    batch_size: int = DEFAULT_BATCH_SIZE
    dimensions: int | None = None
    requester: Callable[..., Any] | None = None

    def __repr__(self) -> str:
        return (f"OpenAIEmbeddingsClient(base_url={self.base_url!r}, model={self.model!r}, "
                f"provider={self.provider!r}, api_key='<redacted>')")

    def embed(self, texts: Sequence[str]) -> dict[str, Any]:
        return embed_texts(
            texts,
            base_url=self.base_url,
            api_key=self.api_key,
            model=self.model,
            provider=self.provider,
            timeout=self.timeout,
            batch_size=self.batch_size,
            dimensions=self.dimensions,
            requester=self.requester,
        )
