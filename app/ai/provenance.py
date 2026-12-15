"""AI 结果来源记录与隐私说明。

本模块只保存“这次 AI 处理是怎么产生的”，不保存图片或 prompt 正文。记录默认落到
``assets.facts_json.ai_provenance``，因此旧数据库无需迁移即可读取；未来若改成独立表，
``AIProvenance.to_dict()`` 仍可作为稳定的交换格式。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import ipaddress
import math
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse


PROVENANCE_KEY = "ai_provenance"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def prompt_fingerprint(prompt: str, *, family: str = "vision") -> str:
    """给 prompt 一个不泄露正文、内容变化时自动变化的版本号。"""
    digest = hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()[:12]
    return f"{family}:sha256-{digest}"


def _frame_times(values: Sequence[float] | None) -> tuple[float, ...]:
    out: list[float] = []
    for value in values or ():
        try:
            raw = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(raw):
            continue
        ts = max(0.0, raw)
        rounded = round(ts, 3)
        if rounded not in out:
            out.append(rounded)
    return tuple(out)


def _token_usage(value: Any) -> dict[str, int]:
    if isinstance(value, Mapping):
        out: dict[str, int] = {}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens"):
            try:
                number = int(value.get(key, 0) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if number >= 0:
                out[key] = number
        return out
    try:
        number = int(value)
    except (TypeError, ValueError):
        return {}
    return {"total_tokens": max(0, number)}


@dataclass(frozen=True)
class AIProvenance:
    prompt_version: str
    provider: str
    model: str
    frame_ts: tuple[float, ...] = ()
    confidence: float | None = None
    token: dict[str, int] | None = None
    cost: float | None = None
    tagged_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_version": self.prompt_version,
            "provider": self.provider,
            "model": self.model,
            "frame_ts": list(self.frame_ts),
            "confidence": self.confidence,
            "token": dict(self.token or {}),
            "cost": self.cost,
            "tagged_at": self.tagged_at or utc_now(),
        }


def build_provenance(*, prompt_version: str, provider: str, model: str,
                     frame_ts: Sequence[float] | None = None,
                     confidence: float | None = None, token: Any = None,
                     cost: float | None = None, tagged_at: str | None = None) -> AIProvenance:
    try:
        raw_conf = None if confidence is None else float(confidence)
        conf = None if raw_conf is None or not math.isfinite(raw_conf) else max(0.0, min(1.0, raw_conf))
    except (TypeError, ValueError, OverflowError):
        conf = None
    try:
        raw_price = None if cost is None else float(cost)
        price = None if raw_price is None or not math.isfinite(raw_price) else max(0.0, raw_price)
    except (TypeError, ValueError, OverflowError):
        price = None
    return AIProvenance(
        prompt_version=str(prompt_version or "unknown"),
        provider=str(provider or "unknown"),
        model=str(model or "unknown"),
        frame_ts=_frame_times(frame_ts),
        confidence=conf,
        token=_token_usage(token),
        cost=price,
        tagged_at=str(tagged_at or utc_now()),
    )


def infer_confidence(obj: Mapping[str, Any] | None) -> float | None:
    """从视觉结果提取一次打标的代表置信度；没有可信数字就返回 None。"""
    if not isinstance(obj, Mapping):
        return None
    values: list[float] = []
    candidates: list[Any] = [obj.get("confidence")]
    candidates.extend(obj.get("existing_tags") or [])
    candidates.extend(obj.get("new_candidates") or [])
    if isinstance(obj.get("place_guess"), Mapping):
        candidates.append(obj["place_guess"])
    for item in candidates:
        value = item.get("confidence") if isinstance(item, Mapping) else item
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if 0.0 <= number <= 1.0:
            values.append(number)
    return round(sum(values) / len(values), 4) if values else None


def _local_endpoint(base_url: str) -> bool:
    host = (urlparse(base_url or "").hostname or "").lower()
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def privacy_disclosure(*, provider: str, base_url: str, sends: Sequence[str]) -> dict[str, Any]:
    """返回可直接给 UI/日志使用的隐私边界，不包含 key、路径或素材内容。"""
    host = urlparse(base_url or "").hostname or ""
    # 实际 endpoint 决定数据是否离开本机；避免把“provider=local 但 URL 指向远端”的误配
    # 错报成私有。尚未配置 endpoint 时沿用 provider，仅用于展示失败前的预期模式。
    local = _local_endpoint(base_url) or (not host and str(provider or "").lower() == "local")
    fields = list(dict.fromkeys(str(x) for x in sends if x))
    return {
        "mode": "local" if local else "cloud",
        "provider": str(provider or "unknown"),
        "endpoint": "local" if local else (host or "remote"),
        "leaves_device": not local,
        "sends": fields,
    }


def record_asset_provenance(asset_id: str, value: AIProvenance | Mapping[str, Any] | None) -> dict | None:
    """把最新一次成功打标来源写入素材 facts；空值不写，旧数据库无迁移成本。"""
    if value is None:
        return None
    data = value.to_dict() if isinstance(value, AIProvenance) else dict(value)
    required = {"prompt_version", "provider", "model", "frame_ts", "confidence", "token", "cost", "tagged_at"}
    if not required.issubset(data):
        raise ValueError(f"provenance 缺字段: {', '.join(sorted(required - set(data)))}")
    from app.core import assets as assets_mod
    assets_mod.merge_facts(asset_id, {PROVENANCE_KEY: data})
    return data
