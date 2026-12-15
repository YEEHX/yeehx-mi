"""觅影 MCP server —— 给外部 Agent（Hermes 等）用的标准 MCP 接口（stdio）。

挂法：Hermes 的 ~/.hermes/config.yaml 里把 command 指到 app/mcp_run.sh
（Windows：app/mcp_run.bat），详见 app/Hermes接入觅影.md。

设计原则：
- 薄壳：所有数据操作都打觅影自己的 HTTP API（127.0.0.1:8788），单一数据源，
  不绕过任何业务规则（标签继承、离线卷、导出白名单等都由觅影本体说了算）。
- 自动拉起：每次工具调用前探活，觅影没开就用当前 venv 起 uvicorn（日志照旧
  进 app/out/app.log），起来后接着干活。Hermes 不需要懂任何启动逻辑。
- 只读 + 拷贝：能力清单 = 搜索 / 预览帧 / 取原片 / 导出复制 / 看状态。
  对原始素材零写入：取原片只给路径或转码出新文件，导出底层是 shutil.copy2。
- 大文件：仅用户明确要求代理时才转 1080p H.264，纳入临时存储管理；原片永不动。

stdout 是 MCP 协议通道——本文件里任何调试输出必须走 stderr。
"""
from __future__ import annotations

import os
import base64
import re
import shutil
import subprocess
import sys
import time
import json
import hashlib
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

import requests

# 必须在 import fastmcp 之前设：fastmcp 启动横幅会连 PyPI 查新版本，
# 在离线/挂系统代理（Clash 等 SOCKS）的环境下可能直接把 stdio server 炸死。
os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
os.environ.setdefault("FASTMCP_SHOW_CLI_BANNER", "false")

try:
    from fastmcp import FastMCP            # fastmcp 2.x
except ImportError:                         # 兜底：官方 SDK 自带的 FastMCP
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        sys.stderr.write("[觅影MCP] 缺依赖：pip install fastmcp（装进 app/.venv）\n")
        raise

# ── 常量 ────────────────────────────────────────────────────────────────
APP_DIR = Path(__file__).resolve().parent          # app/
ROOT = APP_DIR.parent                              # 仓库根
PORT = int(os.environ.get("YEEHX_PORT") or os.environ.get("YEEHX_MI_PORT", "8788"))
BASE = f"http://127.0.0.1:{PORT}"
LIMIT_MB = float(os.environ.get("MIYING_WECHAT_LIMIT_MB", "950"))  # 微信安全上限
MCP_OUT = Path(os.environ.get("YEEHX_OUT") or APP_DIR / "out") / "mcp"
PREVIEW_DIR = MCP_OUT / "preview"
PROXY_DIR = MCP_OUT / "proxy"
_PROXY_LOCKS: dict[str, threading.Lock] = {}
_PROXY_LOCKS_GUARD = threading.Lock()


def _ensure_cache_dirs():
    for directory in (PREVIEW_DIR, PROXY_DIR):
        directory.mkdir(parents=True, exist_ok=True)

KIND_CN = {"video": "视频", "photo": "照片", "image": "照片", "audio": "音频"}

mcp = FastMCP("觅影素材库")


# ── 基础设施 ─────────────────────────────────────────────────────────────
def _alive() -> dict | None:
    try:
        r = requests.get(f"{BASE}/api/health", timeout=2)
        if r.ok:
            return r.json()
    except requests.RequestException:
        pass
    return None


def _bind_host() -> str:
    """与启动脚本同一套规则：设置里开了局域网访问就绑 0.0.0.0（手机可连）。"""
    try:
        import json as _json
        s = _json.loads((APP_DIR / "out" / "app_settings.json").read_text(encoding="utf-8"))
        if s.get("lan_access"):
            return "0.0.0.0"
    except (OSError, ValueError):
        pass
    return "127.0.0.1"


def ensure_app() -> dict:
    """觅影没开就拉起来（detach 进程，日志进 app/out/app.log），最多等 90 秒。
    3-5：抢 launch.lock 防并发双起——两个工具同时调用时只有一个去 spawn，
    另一个等健康检查；锁超过 120 秒视为残留（spawn 方崩了），可抢占。"""
    _ensure_cache_dirs()
    h = _alive()
    if h:
        return h
    lock = MCP_OUT / "launch.lock"
    got = False
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        got = True
    except FileExistsError:
        try:
            if time.time() - lock.stat().st_mtime > 120:
                lock.unlink(missing_ok=True)
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                got = True
        except (OSError, FileExistsError):
            pass
    try:
        if got:
            log = APP_DIR / "out" / "app.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "ab") as lf:
                lf.write(b"\n[mcp] auto-start uvicorn\n")
                from app.core import osplat
                proc = subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", "app.main:app",
                     "--host", _bind_host(), "--port", str(PORT)],
                    cwd=str(ROOT), stdout=lf, stderr=subprocess.STDOUT,
                    **osplat.detached_popen_kwargs(),
                )
            try:   # 写 server.pid，停止脚本（.command/.bat）按它精确停
                (APP_DIR / "out" / "server.pid").write_text(str(proc.pid), encoding="utf-8")
            except OSError:
                pass
        for _ in range(90):
            time.sleep(1)
            h = _alive()
            if h:
                return h
        raise RuntimeError("觅影启动失败：90 秒内服务没起来，请看 app/out/app.log")
    finally:
        if got:
            lock.unlink(missing_ok=True)


def _get(path: str, timeout: float = 60, **kw):
    r = requests.get(BASE + path, timeout=timeout, **kw)
    _raise_api(r, path)
    return r


def _post(path: str, payload: dict, timeout: float = 60) -> dict:
    r = requests.post(BASE + path, json=payload, timeout=timeout)
    _raise_api(r, path)
    return r.json()


def _raise_api(r: requests.Response, path: str):
    if r.status_code < 400:
        return
    try:
        j = r.json()
        msg = j.get("detail") or j.get("error") or r.text
    except ValueError:
        msg = r.text[:200]
    raise RuntimeError(f"觅影接口 {path} 报错（{r.status_code}）：{msg}")


def _ids(s: str) -> list[str]:
    return [x for x in re.split(r"[,\s，、;；]+", (s or "").strip()) if x]


def _agent_asset(asset_id: str) -> dict:
    """Resolve one asset for an AI tool and enforce Miying's hidden-folder boundary."""
    aid = (asset_id or "").strip()
    a = _get(f"/api/asset/{aid}", timeout=30).json()
    if a.get("hidden"):
        raise RuntimeError("这条素材位于觅影已隐藏的文件夹，智能体不可查找或读取")
    return a


def _mb(n: int | float | None) -> str:
    n = float(n or 0)
    return f"{n / 1024 / 1024 / 1024:.2f}GB" if n >= 1024 ** 3 else f"{n / 1024 / 1024:.1f}MB"


def _ffmpeg() -> str:
    p = shutil.which("ffmpeg")
    if p:
        return p
    import imageio_ffmpeg                   # 觅影必装依赖，自带二进制
    return imageio_ffmpeg.get_ffmpeg_exe()


def _enforce_cache_cap(keep: Path | None = None):
    """3-4：preview/proxy 只写不清会无限涨（1080p 代理一个几百 MB）。
    每次写入后按 LRU（mtime 最旧先删）压回上限；keep 指定刚产出的文件不动。
    上限默认 20GB，env MIYING_MCP_CACHE_GB 可调。"""
    try:
        cap = float(os.environ.get("MIYING_MCP_CACHE_GB", "20")) * 1024 ** 3
    except ValueError:
        cap = 20 * 1024 ** 3
    files = []
    for d in (PREVIEW_DIR, PROXY_DIR):
        for p in d.glob("*"):
            if p.name.startswith(".") or p.suffix == ".json":
                continue  # Never evict a live staging file or advisory lock.
            if p.is_file() and (keep is None or p != keep):
                try:
                    st = p.stat()
                    files.append((st.st_mtime, st.st_size, p))
                except OSError:
                    pass
    total = sum(s for _, s, _ in files)
    if keep is not None:
        try:
            total += keep.stat().st_size
        except OSError:
            pass
    files.sort()                            # mtime 最旧在前
    for _, size, p in files:
        if total <= cap:
            break
        try:
            p.unlink()
            p.with_suffix(p.suffix + ".json").unlink(missing_ok=True)
            total -= size
            sys.stderr.write(f"[觅影MCP] 缓存超限，按 LRU 清理：{p.name}\n")
        except OSError:
            pass


def _fmt_asset(i: int, a: dict) -> str:
    kind = KIND_CN.get(a.get("kind") or "", a.get("kind") or "?")
    loc = "/".join(x for x in [a.get("volume") or "", a.get("rel_path") or ""] if x)
    lines = [f"{i}. {a.get('name')}（{kind}）  id={a.get('asset_id')}", f"   位置：{loc or '?'}"]
    tags = a.get("tags") or []
    if tags:
        lines.append("   标签：" + "、".join(map(str, tags[:10])))
    desc = (a.get("desc") or a.get("desc_ai") or "").strip()
    if desc:
        lines.append("   描述：" + desc[:80])
    return "\n".join(lines)


def _signature(path: Path) -> dict:
    info = path.stat()
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "ino": info.st_ino, "dev": info.st_dev}


@contextmanager
def _proxy_lock(key: str):
    """Deduplicate both concurrent calls and separate stdio MCP processes."""
    with _PROXY_LOCKS_GUARD:
        local_lock = _PROXY_LOCKS.setdefault(key, threading.Lock())
    with local_lock:
        with (PROXY_DIR / f".{key}.lock").open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"0"); handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _validate_proxy(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        checked = subprocess.run(
            [_ffmpeg(), "-v", "error", "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, timeout=60,
        )
        return checked.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _get_proxy(aid: str, source: Path) -> Path:
    _ensure_cache_dirs()
    source_state = {"path": str(source.resolve()), **_signature(source)}
    recipe = "1080:h264:crf23:aac128:v1"
    key = hashlib.sha256(json.dumps([aid, source_state, recipe], sort_keys=True).encode()).hexdigest()[:32]
    proxy = PROXY_DIR / f"{key}_1080.mp4"
    receipt = proxy.with_suffix(".mp4.json")
    with _proxy_lock(key):
        try:
            saved = json.loads(receipt.read_text(encoding="utf-8"))
            if (saved.get("source") == source_state and saved.get("recipe") == recipe
                    and not proxy.is_symlink() and saved.get("output") == _signature(proxy)):
                return proxy
        except (OSError, ValueError):
            pass
        fd, name = tempfile.mkstemp(prefix=f".{key}-", suffix=".part.mp4", dir=PROXY_DIR)
        os.close(fd)
        staging = Path(name)
        receipt_tmp = staging.with_suffix(".json")
        try:
            subprocess.run(
                [_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(source),
                 "-vf", "scale=-2:min(1080\\,ih)", "-c:v", "libx264", "-crf", "23", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(staging)],
                check=True, capture_output=True, timeout=3600,
            )
            if not _validate_proxy(staging):
                raise RuntimeError("代理片校验失败，未提供不完整文件")
            if {"path": str(source.resolve()), **_signature(source)} != source_state:
                raise RuntimeError("转码期间原素材已变化，请重新获取")
            with staging.open('r+b') as handle:
                os.fsync(handle.fileno())
            os.replace(staging, proxy)
            receipt_tmp.write_text(json.dumps({"source": source_state, "recipe": recipe,
                                                "output": _signature(proxy)}), encoding="utf-8")
            os.replace(receipt_tmp, receipt)
            return proxy
        finally:
            staging.unlink(missing_ok=True)
            receipt_tmp.unlink(missing_ok=True)


# ── 工具 ────────────────────────────────────────────────────────────────
@mcp.tool()
def miying_search(query: str, limit: int = 8) -> str:
    """用自然语言在觅影素材库找素材。query 例：「雨中鹦鹉洲长江大桥的航拍视频」。
    返回命中列表（文件名 / id / 位置 / 标签）。拿到 id 后：发预览图用 miying_preview，
    取原片发给用户用 miying_get_original，批量拷到文件夹用 miying_export。"""
    ensure_app()
    limit = max(1, min(int(limit), 30))
    parsed_note = ""
    try:
        out = _post("/api/ai_search", {"q": query, "limit": limit}, timeout=300)
        p = out.get("parsed") or {}
        bits = []
        if p.get("tags"):
            bits.append("标签=" + "、".join(str(x) for x in p["tags"] if x))
        if p.get("keywords"):
            bits.append("关键词=" + p["keywords"])
        if p.get("scope") and p["scope"].get("label"):
            bits.append("范围=" + p["scope"]["label"])
        if bits:
            parsed_note = "AI 解析：" + "；".join(bits) + "\n"
        if p.get("note"):
            parsed_note += "（" + str(p["note"]) + "）\n"
    except RuntimeError as e:
        # 本地模型不可用等 → 退回纯关键词检索（FTS）
        out = _post("/api/search", {"q": query, "limit": limit})
        parsed_note = f"（AI 解析不可用，已用关键词匹配。原因：{e}）\n"

    assets = out.get("assets") or []
    total = out.get("total", len(assets))
    if not assets:
        return (parsed_note + "没有命中素材。建议：换近义词（如 大桥/桥梁）、去掉限定词再试，"
                "或用 miying_status 看看素材是否还在打标中。")
    body = "\n".join(_fmt_asset(i + 1, a) for i, a in enumerate(assets))
    return (f"{parsed_note}共命中 {total} 条，显示前 {len(assets)} 条：\n{body}\n\n"
            "→ 发预览图：miying_preview(asset_ids=\"id1,id2\")；"
            "取原片：miying_get_original(asset_id)；"
            "拷贝到文件夹：miying_export(target_dir, asset_ids=...)")


@mcp.tool()
def miying_preview(asset_ids: str, timestamps: str = "", max_px: int = 640):
    """Return visible MCP image blocks, followed by exact original location and time.

    asset_ids: comma-separated IDs (maximum 9). timestamps: optional comma-separated
    seconds to compare several moments in candidate videos (maximum 12 images per
    call). These are small original-file previews, never 4K exports or proxies.
    Use miying_export_frame with the selected asset ID and timestamp for delivery.
    """
    from mcp.types import ImageContent, TextContent
    ensure_app()
    ids = _ids(asset_ids)[:9]
    if not ids:
        return [TextContent(type="text", text="请先搜索并提供素材 ID")]
    try:
        import math
        times = [float(x) for x in _ids(timestamps)] if timestamps.strip() else [None]
        if len(times) > 12 or any(t is not None and (not math.isfinite(t) or t < 0) for t in times):
            raise ValueError()
    except ValueError:
        return [TextContent(type="text", text="时间点必须是非负有限秒数，一次最多比较 12 张画面")]
    output, count = [], 0
    session_id = f"mcp-{uuid.uuid4().hex}"
    for aid in ids:
        try:
            asset = _agent_asset(aid)
            requested = times if asset.get("kind") in ("video", "film", "red") else [None]
            for ts in requested:
                if count >= 12:
                    break
                params = {"px": max(160, min(int(max_px), 960)), "session_id": session_id, "apply_lut": "false"}
                if ts is not None:
                    params["ts"] = ts
                response = _get(f"/api/asset/{aid}/preview", timeout=120, params=params)
                if "image/jpeg" not in response.headers.get("content-type", ""):
                    raise RuntimeError("预览接口未返回图片")
                actual_ts = response.headers.get("X-Frame-Time", "")
                caption = {"asset_id": aid, "name": asset.get("name"),
                           "source_path": asset.get("abspath"),
                           "rel_path": asset.get("rel_path"),
                           "ts": float(actual_ts) if actual_ts else None,
                           "width": response.headers.get("X-Preview-Width"),
                           "height": response.headers.get("X-Preview-Height"),
                           "purpose": "候选比较小图；正式导出请明确素材 ID 和时间点"}
                output.append(TextContent(type="text", text=json.dumps(caption, ensure_ascii=False)))
                output.append(ImageContent(type="image", data=base64.b64encode(response.content).decode("ascii"), mimeType="image/jpeg"))
                count += 1
        except (RuntimeError, ValueError) as exc:
            output.append(TextContent(type="text", text=f"{aid}: {exc}"))
    try:
        _post("/api/previews/release", {"session_id": session_id, "purge": True})
    except RuntimeError:
        pass
    return output


@mcp.tool()
def miying_export_frame(asset_id: str, timestamp: float, target_dir: str = "") -> str:
    """Export the explicitly selected original-file frame as a <=3840px JPEG.

    asset_id and timestamp come from miying_preview. target_dir is the requested
    absolute delivery folder (empty uses Desktop). Existing files are not replaced.
    Returns asset ID, exact selected time, original path, final file and dimensions.
    """
    ensure_app()
    _agent_asset(asset_id)
    result = _post(f"/api/asset/{asset_id}/export_frame",
                   {"ts": timestamp, "target_dir": target_dir, "apply_lut": False}, timeout=180)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def miying_get_original(asset_id: str, create_proxy: bool = False) -> str:
    """取原素材路径用于发送。默认不转码；只有明确 create_proxy=true 且超限时
    才生成 1080p H.264 压缩副本（可能需要几分钟）。
    返回里「发送文件：<路径>」即要发送的文件。原素材永远不会被修改。"""
    ensure_app()
    aid = asset_id.strip()
    a = _agent_asset(aid)
    name, kind = a.get("name"), a.get("kind")
    src = a.get("abspath")
    loc = "/".join(x for x in [a.get("volume") or "", a.get("rel_path") or ""] if x)
    if not src or not Path(src).exists():
        return (f"「{name}」的原文件现在拿不到：所在卷离线（硬盘没挂载）或文件已删除。\n"
                f"记录位置：{loc}\n请告知用户文件名和位置，回头挂上硬盘再取。")
    size = Path(src).stat().st_size
    limit_bytes = LIMIT_MB * 1024 * 1024
    head = f"「{name}」（{KIND_CN.get(kind, kind)}，{_mb(size)}）\n原片路径：{src}\n"
    if size <= limit_bytes:
        return head + f"未超上限，直接发原片。\n发送文件：{src}"
    if kind not in ("video", "film"):
        return (head + f"超过微信上限（{LIMIT_MB:.0f}MB）且不是视频，没法转码压缩。"
                "建议用 miying_export 拷到文件夹，或告知用户回家取。")

    if not create_proxy:
        return (head + f"发送文件：{src}\n原片超过 {LIMIT_MB:.0f}MB；未生成代理。"
                "如用户明确需要压缩副本，可设置 create_proxy=true。")
    try:
        proxy = _get_proxy(aid, Path(src))
    except subprocess.TimeoutExpired:
        return head + "转码超时（>1小时），未提供不完整代理。建议告知用户原片路径。"
    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"")[-300:].decode("utf-8", "ignore")
        return head + f"转码失败：{err}\n建议告知用户原片路径。"
    except (OSError, RuntimeError) as exc:
        return head + f"代理片未生成：{exc}\n建议告知用户原片路径。"
    _enforce_cache_cap(keep=proxy)          # 新代理片保住，旧的按 LRU 让位
    psize = proxy.stat().st_size
    if psize > limit_bytes:
        return (head + f"原片超限，转出的 1080p 代理仍有 {_mb(psize)}，还是发不出。\n"
                "建议 miying_export 拷到文件夹，或告知用户回家取原片。")
    return (head + f"原片超过 {LIMIT_MB:.0f}MB 上限，已转 1080p 代理片（{_mb(psize)}）。\n"
            f"发送文件：{proxy}\n发送时请注明这是代理片，原片在上面的路径里。")


@mcp.tool()
def miying_export(target_dir: str, asset_ids: str = "", query: str = "") -> str:
    """把素材原片复制到用户指定的文件夹（只复制，绝不动原文件）。
    target_dir：绝对路径，例 mac /Users/xxx/Desktop/周五拍摄用、Windows D:\\周五拍摄用。
    asset_ids：逗号分隔的 id，只导出用户已经搜索并确认的明确素材；
    query：仅为旧版兼容参数，不会直接触发批量导出。"""
    ensure_app()
    target = os.path.expanduser((target_dir or "").strip())
    if not target or not os.path.isabs(target):
        return "target_dir 必须是绝对路径（mac 例 /Users/xxx/Desktop/素材包；Windows 例 D:\\素材包）。"
    ids = _ids(asset_ids)
    if ids:
        # Search already excludes hidden folders. Explicit ids must obey the same
        # boundary so a stale id from another conversation cannot bypass hiding.
        for aid in ids:
            _agent_asset(aid)
        res = _post("/api/export", {"type": "original", "asset_ids": ids, "target": target})
    elif query.strip():
        return (
            "为避免自然语言中的数量或范围被错误理解，觅影不会直接导出整组搜索结果。"
            "请先调用 miying_search(query) 获取并确认素材 ID，再调用 "
            'miying_export(target_dir, asset_ids="id1,id2,...")。'
        )
    else:
        return "请提供明确的 asset_ids；可先调用 miying_search 获取并确认素材 ID。"

    tid, count = res.get("task_id"), res.get("count", "?")
    if not res.get("ok") or not tid:
        return f"导出未创建：{res.get('error') or '接口没有返回任务 ID'}"
    last = None
    for _ in range(40):                      # 最多等 2 分钟
        try:
            row = _get(f"/api/task/{tid}", timeout=15).json()
        except (RuntimeError, requests.RequestException, ValueError) as exc:
            return f"导出已提交，但尚未确认结果：{exc}。任务 {tid}，目标 {target}；请查询任务，不要重复提交。"
        if not isinstance(row, dict) or row.get("task_id") != tid:
            return f"暂时无法确认导出结果。任务 {tid}，目标 {target}；请查询任务，不要重复提交。"
        status = row.get("status")
        done, failed = int(row.get("done") or 0), int(row.get("failed") or 0)
        if status in ("done", "partial", "failed", "cancelled", "dismissed"):
            label = {"done": "导出完成", "partial": "导出部分成功", "failed": "导出失败",
                     "cancelled": "导出已取消", "dismissed": "导出异常已关闭"}[status]
            errors = row.get("errors") or []
            first = errors[0] if errors else row.get("error")
            reason = first.get("error") if isinstance(first, dict) else first
            detail = f"。原因：{str(reason)[:200]}" if reason else ""
            return f"{label}：成功 {done}/{count}，失败 {failed} → {target}（任务 {tid}）{detail}"
        last = row
        time.sleep(3)
    d, t = (last or {}).get("done", "?"), (last or {}).get("total", count)
    return (f"导出尚未完成（{d}/{t}，{(last or {}).get('status', '未知')}），目标 {target}，任务 {tid}。"
            "稍后用 miying_status 看进度，不用重复提交。")


@mcp.tool()
def miying_status() -> str:
    """觅影服务状态：版本、任务队列（打标/导出进度）、待确认候选词数量。
    服务没开会自动拉起，也可专门用这个工具来预热。"""
    h = ensure_app()
    snap = _get("/api/tasks", timeout=15).json()
    rows = snap.get("tasks") or []
    lines = [f"觅影 v{h.get('version', '?')} 运行中（端口 {PORT}）"]
    if rows:
        lines.append(f"进行中的任务 {len(rows)} 个：")
        for t in rows[:8]:
            lines.append(f"- {t.get('title')}：{t.get('done')}/{t.get('total')}"
                         + (f"（失败{t.get('failed')}）" if t.get("failed") else "")
                         + f" [{t.get('status')}]")
    else:
        lines.append("任务队列空闲。")
    for result in (snap.get("recent") or [])[:3] + (snap.get("completed") or [])[:3]:
        lines.append(f"最近结果：{result.get('title')} [{result.get('status')}] "
                     f"成功 {result.get('done')}/{result.get('total')}，失败 {result.get('failed')}")
    pc = snap.get("pending_candidates")
    if pc:
        lines.append(f"候选区待确认词：{pc} 个（回觅影界面处理）")
    return "\n".join(lines)


@mcp.tool()
def miying_reveal(asset_id: str) -> str:
    """在文件管理器（mac 访达 / Windows 资源管理器）中弹出并选中素材原文件——
    人在电脑前时用这个最快，不转码、不复制。远程（微信）场景请用 miying_get_original。"""
    ensure_app()
    aid = asset_id.strip()
    a = _agent_asset(aid)
    name = a.get("name")
    loc = "/".join(x for x in [a.get("volume") or "", a.get("rel_path") or ""] if x)
    src = a.get("abspath")
    if not src or not Path(src).exists():
        return (f"「{name}」的原文件现在拿不到：所在卷离线（硬盘没挂载）或文件已删除。\n"
                f"记录位置：{loc}")
    _post(f"/api/asset/{aid}/reveal", {}, timeout=15)
    return f"已在文件管理器中弹出选中：{name}\n完整路径：{src}"


if __name__ == "__main__":
    mcp.run()
