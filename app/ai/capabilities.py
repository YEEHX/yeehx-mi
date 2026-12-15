"""Explicit model capability checks using synthetic images, never library media."""
from __future__ import annotations

import base64
import io
import time

import requests
from PIL import Image

from app.ai import prompt, vision


def permanent_model_error(message: str) -> bool:
    text = str(message or "").lower()
    return any(marker in text for marker in (
        "http 401", "http 403", "http 404", "insufficient_quota",
        "invalid_api_key", "model not found", "model_not_found", "text-only",
        "does not support image", "doesn't support image", "不支持图片", "不支持图像",
    ))


def _image(left: str, right: str) -> str:
    image = Image.new("RGB", (128, 96), left)
    image.paste(right, (64, 0, 128, 96))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def test(cfg, *, multi_image: bool = True) -> dict:
    """Called only by an explicit user action; automatic health stays cheap."""
    if vision._is_mock(False):
        return {"ok": True, "mock": True, "model": cfg.model,
                "single_image": True, "multi_image": bool(multi_image),
                "structured_output": True, "sends_library_media": False}
    if not str(cfg.model or "").strip():
        return {"ok": False, "error": "请先填写要验证的模型名", "sends_library_media": False}
    started = time.monotonic()
    checks = {}
    stages = [("single_image", [("red", "blue")])]
    if multi_image:
        stages.append(("multi_image", [("red", "blue"), ("green", "yellow")]))
    for stage, colors in stages:
        content = [{"type": "text", "text": (
            'Read the solid colors in each image, left then right. Reply only with JSON '
            '{"colors":[["left color","right color"], ...]}. '
            'Use English color names; one pair for each image in order.'
        )}]
        content.extend({"type": "image_url", "image_url": {"url": _image(*pair)}} for pair in colors)
        payload = {"model": cfg.model, "messages": [{"role": "user", "content": content}],
                   "temperature": 0, "stream": False, "max_tokens": 160,
                   "response_format": {"type": "json_object"}}
        try:
            response = requests.post(
                f"{cfg.base_url}/chat/completions", json=payload,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                timeout=min(max(float(cfg.timeout), 10), 60),
            )
            if vision._should_retry_without_response_format(response):
                payload.pop("response_format")
                response = requests.post(
                    f"{cfg.base_url}/chat/completions", json=payload,
                    headers={"Authorization": f"Bearer {cfg.api_key}"},
                    timeout=min(max(float(cfg.timeout), 10), 60),
                )
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}: {response.text[:180]}")
            raw = response.json()["choices"][0]["message"]["content"]
            parsed = prompt.safe_parse(raw)
            actual = parsed.get("colors") if isinstance(parsed, dict) else None
            checks[stage] = actual == [list(pair) for pair in colors]
            if not checks[stage]:
                raise ValueError("模型未正确识别测试色块或未返回约定 JSON；请检查视觉能力")
        except (requests.RequestException, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            message = str(exc)
            # Service errors can echo request headers. Never return an API key.
            if cfg.api_key:
                message = message.replace(str(cfg.api_key), "[已隐藏]")
            return {"ok": False, "model": cfg.model, **checks, stage: False,
                    "error": message, "sends_library_media": False,
                    "duration_seconds": round(time.monotonic() - started, 2)}
    return {"ok": True, "model": cfg.model, **checks, "structured_output": True,
            "sends_library_media": False,
            "duration_seconds": round(time.monotonic() - started, 2)}


def test_purpose(cfg, purpose: str) -> dict:
    """Probe the actual selected modality with synthetic content, never user media."""
    from app.ai import media_tools
    from app.ai.connections import PURPOSES
    if purpose not in PURPOSES:
        raise ValueError('请选择要测试的实际能力')
    if purpose in {'tagging', 'reference'}:
        return {**test(cfg, multi_image=purpose == 'tagging'), 'purpose': purpose}
    if vision._is_mock(False):
        return {'ok': True, 'mock': True, 'purpose': purpose, 'model': cfg.model,
                'sends_library_media': False, 'note': '模拟测试，不代表真实模型能力'}
    started = time.monotonic()
    try:
        if purpose == 'ocr':
            from PIL import ImageDraw, ImageFont
            sample = Image.new('RGB', (480, 160), 'white')
            font = ImageFont.load_default(size=46)
            ImageDraw.Draw(sample).text((30, 45), 'YEEHX 5729', fill='black', font=font)
            buffer = io.BytesIO(); sample.save(buffer, 'JPEG')
            result = media_tools.read_image_text(buffer.getvalue(), cfg)
            if '5729' not in result['text'] or 'YEEHX' not in result['text'].upper():
                raise ValueError('未正确读出测试图片中的文字')
        elif purpose == 'search':
            response = requests.post(f'{cfg.base_url}/chat/completions',
                headers={'Authorization': f'Bearer {cfg.api_key}'}, timeout=min(cfg.timeout, 60),
                json={'model': cfg.model, 'stream': False, 'temperature': 0, 'messages': [
                    {'role': 'user', 'content': 'Reply with exactly YEEHX5729 and no other text.'}]})
            response.raise_for_status()
            if 'YEEHX5729' not in response.json()['choices'][0]['message']['content']:
                raise ValueError('文字模型未返回可验证的测试结果')
        else:
            import subprocess
            import tempfile
            from pathlib import Path
            from app.media.frames import ffmpeg_exe
            with tempfile.TemporaryDirectory(prefix='miying-capability-', dir=cfg.out_dir) as directory:
                aiff, wav = Path(directory) / 'test.aiff', Path(directory) / 'test.wav'
                subprocess.run(['say', '-o', str(aiff), 'Hello. This is a voice test.'],
                               check=True, capture_output=True, timeout=30)
                subprocess.run([ffmpeg_exe(), '-v', 'error', '-i', str(aiff), '-ac', '1',
                                '-ar', '16000', str(wav)], check=True, capture_output=True, timeout=30)
                result = media_tools.transcribe_audio(wav, cfg, model=cfg.model, start=0, end=10)
                if not any(word in result['text'].lower() for word in ['hello', 'voice', 'test']):
                    raise ValueError('转写接口返回了文字，但未正确识别测试语音')
        return {'ok': True, 'purpose': purpose, 'model': cfg.model,
                'sends_library_media': False, 'duration_seconds': round(time.monotonic()-started, 2)}
    except Exception as exc:
        message = str(exc)
        if cfg.api_key:
            message = message.replace(cfg.api_key, '[已隐藏]')
        return {'ok': False, 'purpose': purpose, 'model': cfg.model, 'error': message[:400],
                'sends_library_media': False, 'duration_seconds': round(time.monotonic()-started, 2)}
