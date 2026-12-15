"""语义索引编排与关键词/向量混合检索。

底层向量模块只负责存取 float32；这里负责把素材元数据整理成可嵌入文本、后台批量
建索引，以及用 Reciprocal Rank Fusion 合并关键词与语义结果。原素材内容不会被读取，
embedding 端只会收到名称、路径片段、标签、描述和备注文本。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from collections.abc import Sequence

import requests

from app import db, tasks
from app.ai import embeddings, connections
from app.config import get_cfg, _SETTINGS_LOCK
from app.core import search, semantic, folders


TASK_KIND = "semantic_index_batch"
SETUP_TASK_KIND = "semantic_setup"
INDEX_BATCH = 64
RESULT_WINDOW = 1000
SEMANTIC_RESULT_LIMIT = 300
SEMANTIC_SCORE_FLOOR = 0.35
OLLAMA_API = "http://127.0.0.1:11434"
OLLAMA_OPENAI_BASE = f"{OLLAMA_API}/v1"
RECOMMENDED_LOCAL_MODEL = "qwen3-embedding:0.6b"
_SETUP_LOCK = threading.RLock()
_SEMANTIC_VISIBILITY_LOCK = threading.RLock()
_EMBED_CONDITION = threading.Condition()
_EMBED_ACTIVE = False
_INTERACTIVE_WAITERS = 0
_INDEX_LOCK = threading.RLock()
_AUTO_WAKE = threading.Event()
_AUTO_STOP = threading.Event()
_AUTO_THREAD = None
AUTO_INDEX_INTERVAL = 15.0
AUTO_RETRY_SECONDS = 300.0
_AUTO_STOP_REASON = '自动补齐已停止：设置已关闭或模型已改变'
_REQUEST_ERRORS = (requests.RequestException, OSError, ValueError, TypeError, KeyError)
_VISIBLE_ASSET_SQL = (
    "NOT EXISTS (SELECT 1 FROM folders hf "
    f"WHERE hf.hidden=1 AND {folders.hidden_volume_sql('hf', 'a')} AND "
    "(hf.rel_path='' OR a.rel_path=hf.rel_path OR "
    "substr(a.rel_path,1,length(hf.rel_path)+1)=hf.rel_path||'/'))"
)


def _profile(cfg=None) -> dict:
    """已保存用途的非秘密配置；未分配时只允许文字搜索。"""
    try:
        fixed = connections.config_for('embedding', cfg=cfg or get_cfg())
    except ValueError:
        return embeddings.embedding_profile(base_url='', model='', provider='local')
    return embeddings.embedding_profile(fixed)


@contextmanager
def _embedding_slot(*, interactive: bool):
    """串行使用本地模型，并让用户搜索优先于后台建索引。

    Ollama 在同一模型上并行处理一个大批次和一个查询时，单次搜索会从亚秒级退化到
    十几秒。这里只让搜索等待当前批次结束，随后优先插队，再把模型还给后台任务。
    """
    global _EMBED_ACTIVE, _INTERACTIVE_WAITERS
    with _EMBED_CONDITION:
        if interactive:
            _INTERACTIVE_WAITERS += 1
        try:
            while _EMBED_ACTIVE or (not interactive and _INTERACTIVE_WAITERS):
                _EMBED_CONDITION.wait(timeout=0.5)
            _EMBED_ACTIVE = True
        finally:
            if interactive:
                _INTERACTIVE_WAITERS -= 1
    try:
        yield
    finally:
        with _EMBED_CONDITION:
            _EMBED_ACTIVE = False
            _EMBED_CONDITION.notify_all()


def _foreground_ai_running() -> bool:
    """视觉打标正在工作时，后台文字索引主动让路。

    首次索引可能有上千批，如果与视觉打标放在同一 AI 队列会把用户刚点的「打标」
    堵到整个索引完成。索引因此走 text 队列，但在共用本地 Ollama 时仍以视觉打标
    为先，避免大模型与 embedding 模型反复抢显存。
    """
    if tasks.MANAGER.ai_paused.is_set():
        return False
    try:
        return bool(db.connect().execute(
            "SELECT 1 FROM tasks WHERE queue='ai' AND kind!=? AND status='running' LIMIT 1",
            (TASK_KIND,),
        ).fetchone())
    except Exception:
        return False


def _wait_for_foreground_ai(checkpoint=None) -> None:
    while _foreground_ai_running() and not tasks.MANAGER._stop.is_set():
        if checkpoint:
            checkpoint()
        time.sleep(0.4)


def _embedder(cfg, profile: dict | None = None, *, interactive: bool = False,
              checkpoint=None):
    frozen = (
        embeddings.embedding_profile(cfg)
        if profile is None else
        embeddings.embedding_profile(
            cfg,
            base_url=profile.get("base_url"),
            model=profile.get("model"),
            provider=profile.get("provider"),
            timeout=profile.get("timeout"),
        )
    )
    # 密钥不进入闭包之外的持久状态，也不进入返回值、任务参数或异常文本。
    key = embeddings.resolve_embedding_api_key(cfg, profile=frozen)
    def _run(texts):
        while True:
            if checkpoint:
                checkpoint()
            if not interactive:
                _wait_for_foreground_ai(checkpoint)
            with _embedding_slot(interactive=interactive):
                if checkpoint:
                    checkpoint()
                # 等锁期间可能正好开始了一项视觉打标；释放槽位后再等它完成。
                if not interactive and _foreground_ai_running():
                    continue
                def local_request(url, **kwargs):
                    # embed_texts may split one task item into several requests.
                    # Re-check before each send and never follow a local redirect
                    # that could forward metadata to another endpoint.
                    checkpoint()
                    return requests.post(url, allow_redirects=False, **kwargs)
                return embeddings.embed_texts(
                    texts,
                    base_url=frozen["base_url"],
                    api_key=key,
                    model=frozen["model"],
                    provider=frozen["provider"],
                    timeout=frozen["timeout"],
                    **({'requester': local_request} if checkpoint else {}),
                )
    return _run


def configured() -> bool:
    return bool(_profile()["model"])


def _active_task(kind: str) -> dict | None:
    row = db.connect().execute(
        "SELECT task_id,status,title,done,total,failed,scope_json,params_json FROM tasks "
        "WHERE kind=? AND status IN ('pending','running','paused') "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (kind,),
    ).fetchone()
    return dict(row) if row else None


def _task_profile_matches(task: dict, profile: dict) -> bool:
    params = db.jloads(task.get("params_json"), {}) or {}
    frozen = params.get("embedding")
    if not isinstance(frozen, dict) or not isinstance(params.get('ai_snapshot'), dict):
        return False
    normalized = embeddings.embedding_profile(
        base_url=frozen.get("base_url"), model=frozen.get("model"),
        provider=frozen.get("provider"), timeout=frozen.get("timeout"),
    )
    return normalized == profile


def _visible_asset_ids(asset_ids: Sequence[str], *, conn=None) -> list[str]:
    """按输入顺序返回当前对 AI 可见的素材；云端请求前的最后一道隐私边界。"""
    wanted = list(dict.fromkeys(str(x) for x in asset_ids if str(x)))
    if not wanted:
        return []
    target = conn or db.connect()
    found: set[str] = set()
    for chunk in db.chunks(wanted):
        qs = ",".join("?" * len(chunk))
        found.update(str(row[0]) for row in target.execute(
            f"SELECT a.asset_id FROM assets a WHERE a.asset_id IN ({qs}) "
            f"AND {_VISIBLE_ASSET_SQL}",
            list(chunk),
        ).fetchall())
    return [asset_id for asset_id in wanted if asset_id in found]


def set_folder_hidden(folder_id: str, hidden: bool) -> dict:
    """隐藏与语义索引同步提交；接口返回后，隐藏素材不会再进入 embedding 请求。"""
    hidden = bool(hidden)
    with _SEMANTIC_VISIBILITY_LOCK:
        def _write(conn):
            semantic.ensure_schema(conn)
            folder = conn.execute(
                "SELECT folder_id,volume_id,rel_path FROM folders WHERE folder_id=?",
                (folder_id,),
            ).fetchone()
            if not folder:
                return None
            aliases = [dict(folder)] if hidden else folders.hidden_record_aliases(dict(folder))
            alias_ids = [f['folder_id'] for f in aliases]
            conn.execute(
                f"UPDATE folders SET hidden=?,updated_at=? WHERE folder_id IN ({','.join('?' * len(alias_ids))})",
                [1 if hidden else 0, db.now(), *alias_ids],
            )
            rel_path = str(folder["rel_path"] or "")
            volume_ids = list({f['volume_id'] for f in aliases})
            ids = [str(row[0]) for row in conn.execute(
                f"SELECT a.asset_id FROM assets a WHERE a.volume_id IN ({','.join('?' * len(volume_ids))}) AND "
                "(?='' OR a.rel_path=? OR "
                "substr(a.rel_path,1,length(?)+1)=?||'/')",
                [*volume_ids, rel_path, rel_path, rel_path, rel_path],
            ).fetchall()]
            if hidden:
                removed = semantic.delete_embeddings(ids, conn=conn)
            else:
                # 兼容旧版本留下的隐藏向量：恢复显示后强制按当前文字重新核对。
                removed = 0
                semantic.mark_dirty(ids, reason="visibility_restored", conn=conn)
            return {"asset_ids": ids, "embeddings_removed": removed}

        changed = db.write(_write)
    if changed is None:
        raise ValueError("文件夹不存在")

    cleanup = None
    if hidden:
        from app.media.saved_previews import cleanup_hidden
        cleanup = cleanup_hidden(folder_id)
    index_task = None
    cfg = get_cfg()
    if not hidden and configured() and bool(getattr(cfg, "semantic_search_enabled", False)):
        # Restoring visibility is not permission to send metadata online.
        _AUTO_WAKE.set()
    return {
        "ok": True,
        "hidden": hidden,
        "assets": len(changed["asset_ids"]),
        "embeddings_removed": int(changed["embeddings_removed"]),
        "preview_cleanup": cleanup,
        "index": index_task,
    }


def _test_profile(profile: dict, *, timeout: float = 12.0, cfg=None) -> dict:
    normalized = embeddings.embedding_profile(
        cfg, base_url=profile.get("base_url"), model=profile.get("model"),
        provider=profile.get("provider"), timeout=timeout,
    )
    # A setup probe has an explicit local profile and no credentials. A saved
    # selection supplies its fixed config; never borrow a current vision key.
    key = embeddings.resolve_embedding_api_key(cfg, profile=normalized) if cfg is not None else ''
    result = embeddings.embed_texts(
        ["安静的雨夜里，一个人走过空旷街道"],
        base_url=normalized["base_url"], api_key=key,
        model=normalized["model"], provider=normalized["provider"],
        timeout=timeout, batch_size=1,
    )
    return {
        "ok": bool(result.get("ok")),
        "error": result.get("error"),
        "model": normalized["model"],
        "base_url": normalized["base_url"],
        "provider": normalized["provider"],
        "dimension": int(result.get("dimension") or 0),
    }


def _ollama_alive() -> bool:
    try:
        response = requests.get(f"{OLLAMA_API}/api/version", timeout=2)
        return response.status_code == 200
    except _REQUEST_ERRORS:
        return False


def _ensure_ollama_running() -> bool:
    if _ollama_alive():
        return True
    binary = shutil.which("ollama")
    if not binary:
        return False
    try:
        subprocess.Popen(
            [binary, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _ollama_alive():
            return True
        time.sleep(0.4)
    return False


def _installed_ollama_embedding_model() -> str:
    if not _ollama_alive():
        return ""
    try:
        response = requests.get(f"{OLLAMA_API}/api/tags", timeout=4)
        if response.status_code != 200:
            return ""
        names = [
            str(item.get("model") or item.get("name") or "").strip()
            for item in (response.json().get("models") or [])
            if isinstance(item, dict)
        ]
        names = [name for name in names if name]
        names.sort(key=lambda name: (
            0 if name == RECOMMENDED_LOCAL_MODEL else
            1 if "embed" in name.lower() else 2,
            name,
        ))
        for name in names:
            show = requests.post(
                f"{OLLAMA_API}/api/show", json={"model": name}, timeout=5,
            )
            if show.status_code != 200:
                continue
            body = show.json()
            capabilities = {
                str(value).strip().lower()
                for value in (body.get("capabilities") or [])
            }
            if capabilities.intersection({"embedding", "embeddings", "embed"}):
                return name
            # 兼容尚未返回 capabilities 的旧 Ollama。
            if "embed" in name.lower():
                return name
    except _REQUEST_ERRORS:
        return ""
    return ""


def _local_profile(model: str) -> dict:
    return {
        "model": str(model).strip(),
        "base_url": OLLAMA_OPENAI_BASE,
        "provider": "local",
        "timeout": 60.0,
    }


def _save_profile(profile: dict) -> None:
    with _SETTINGS_LOCK:
        cfg = get_cfg()
        _profile(cfg)  # Import legacy choices once before checking explicit routes.
        if cfg.model_routes.get('embedding'):
            raise RuntimeError('准备期间含义模型设置已改变；已保留新选择，请重新确认')
        connections.register_prepared_embedding(profile['base_url'], profile['model'],
                                                provider=profile['provider'], api_key='', cfg=cfg)


def _enable_and_index(profile: dict, *, checkpoint=None) -> dict:
    def check_current():
        if checkpoint:
            checkpoint()
        if not bool(getattr(get_cfg(), 'semantic_search_enabled', False)):
            raise tasks.TaskInterrupted('含义相似搜索已关闭')
    check_current()
    checked = _test_profile(profile)
    if not checked["ok"]:
        raise RuntimeError("文本向量模型连接失败，请确认 Ollama 正常运行后重试")
    # Model testing performs I/O. Pause/cancel may have happened while it was
    # running, so check again and commit under the same lock used by task controls.
    # Keep the scheduler's lock order: index admission before task state.
    with _INDEX_LOCK, tasks.MANAGER._state_lock:
        check_current()
        _save_profile(profile)
        check_current()
        indexed = ensure_index(automatic=True)
    return {"ok": True, "state": "indexing", "profile": checked, "index": indexed}


def _pull_local_model(model: str, *, checkpoint=None) -> None:
    if not _ensure_ollama_running():
        raise RuntimeError("未找到可运行的 Ollama；请先安装或启动 Ollama")
    if checkpoint:
        checkpoint()
    response = None
    try:
        response = requests.post(
            f"{OLLAMA_API}/api/pull",
            json={"name": model, "stream": True}, stream=True,
            timeout=(10, 30),
        )
        if response.status_code != 200:
            raise RuntimeError(f"下载本地含义模型失败（HTTP {response.status_code}）")
        for line in response.iter_lines():
            if checkpoint:
                checkpoint()
            if line and json.loads(line).get('error'):
                raise RuntimeError('下载本地含义模型失败，请检查 Ollama 状态后重试')
    except _REQUEST_ERRORS as exc:
        if checkpoint:
            checkpoint()
        raise RuntimeError("下载本地含义模型失败，请检查网络后重试") from exc
    finally:
        if response is not None:
            response.close()


def _handle_setup(_task: dict, item_key: str) -> None:
    model = str(item_key or RECOMMENDED_LOCAL_MODEL).strip()
    def checkpoint():
        if not bool(getattr(get_cfg(), 'semantic_search_enabled', False)):
            if _task.get('task_id'):
                _cancel_automatic(_task)
            raise tasks.TaskInterrupted('含义相似搜索已关闭')
        if _task.get('task_id'):
            tasks.checkpoint(_task['task_id'])
    with _SETUP_LOCK:
        cfg = get_cfg()
        checkpoint()
        _profile(cfg)
        if cfg.model_routes.get('embedding'):
            raise RuntimeError('准备期间含义模型设置已改变；已保留新选择，请重新确认')
        installed = _installed_ollama_embedding_model()
        if not installed:
            _pull_local_model(model, checkpoint=checkpoint)
            installed = _installed_ollama_embedding_model() or model
        checkpoint()
        _enable_and_index(_local_profile(installed), checkpoint=checkpoint)


def enable_one_click() -> dict:
    """一次点击完成探测、配置、必要时下载模型，并开始建立索引。"""
    with _SETUP_LOCK:
        setup = _active_task(SETUP_TASK_KIND)
        if setup:
            return {"ok": True, "state": "preparing", "task_id": setup["task_id"]}

        cfg = get_cfg()
        try:
            fixed = connections.config_for('embedding', cfg=cfg)
        except ValueError as exc:
            if cfg.model_routes.get('embedding'):
                return {'ok': False, 'state': 'needs_settings', 'error': str(exc)}
            fixed = None
        cfg.save_app_settings({"semantic_search_enabled": True})
        if fixed is not None:
            current = embeddings.embedding_profile(fixed)
            if not embeddings._is_loopback_endpoint(current['base_url']):
                # Enabling automatic maintenance only authorizes this computer.
                return {'ok': True, 'state': 'configured', 'index': None,
                        'auto_index': _auto_policy(cfg, current)}
            checked = _test_profile(current, timeout=10, cfg=fixed)
            if checked["ok"]:
                if not bool(getattr(get_cfg(), 'semantic_search_enabled', False)):
                    return {'ok': True, 'state': 'off', 'index': None}
                return {
                    "ok": True, "state": "indexing",
                    "profile": checked, "index": ensure_index(automatic=True),
                }

            return {'ok': False, 'state': 'connection_failed',
                    'error': '已选含义模型测试失败，请在设置中检查连接；未更换模型', 'profile': checked}

        installed = _installed_ollama_embedding_model()
        if installed:
            return _enable_and_index(_local_profile(installed))
        if not _ensure_ollama_running():
            return {
                "ok": False, "state": "needs_ollama",
                "error": "没有找到 Ollama。安装并启动 Ollama 后，再点一次即可自动完成。",
            }
        if not bool(getattr(get_cfg(), 'semantic_search_enabled', False)):
            return {'ok': True, 'state': 'off', 'index': None}
        task_id = tasks.create_task(
            "text", SETUP_TASK_KIND, "准备含义相似搜索",
            [RECOMMENDED_LOCAL_MODEL],
            scope={"downloads_model": True},
            params={"model": RECOMMENDED_LOCAL_MODEL, "automatic": True},
        )
        return {
            "ok": True, "state": "preparing", "task_id": task_id,
            "model": RECOMMENDED_LOCAL_MODEL,
        }


def _asset_text(card: dict) -> str:
    return semantic.metadata_text(card)


def text_items(asset_ids: Sequence[str]) -> list[dict]:
    """批量水合检索文本；继承标签也纳入，避免每条素材单独爬文件夹链。"""
    ids = list(dict.fromkeys(str(x) for x in asset_ids if x))

    def _snapshot(conn):
        semantic.ensure_schema(conn)
        visible_ids = _visible_asset_ids(ids, conn=conn)
        cards = search._hydrate(visible_ids)
        captured = semantic.revisions([card["asset_id"] for card in cards], conn=conn)
        return [{"asset_id": card["asset_id"], "text": _asset_text(card),
                 "revision": captured.get(card["asset_id"], 0)} for card in cards]

    # 文本和 revision 必须在同一个短写锁快照里捕获；网络请求在锁外执行。
    return db.write(_snapshot)


def index_asset_ids(asset_ids: Sequence[str], *, profile: dict | None = None,
                    ai_snapshot: dict | None = None, checkpoint=None) -> dict:
    try:
        cfg = connections.config_for('embedding', snapshot=ai_snapshot, cfg=get_cfg())
    except ValueError as exc:
        return {'ok': False, 'degraded': True, 'indexed': 0, 'skipped': 0,
                'model': '', 'error': str(exc)}
    chosen = embeddings.embedding_profile(cfg)
    effective = chosen if profile is None else embeddings.embedding_profile(
        cfg,
        base_url=profile.get("base_url"),
        model=profile.get("model"),
        provider=profile.get("provider"),
        timeout=profile.get("timeout"),
    )
    model = str(effective["model"])
    profile_hash = embeddings.embedding_profile_id(effective)
    if profile_hash != embeddings.embedding_profile_id(chosen):
        return {'ok': False, 'degraded': True, 'indexed': 0, 'skipped': 0,
                'model': model, 'error': '索引配置与保存的模型不一致；未改用当前连接或密钥'}
    if not model:
        return {"ok": False, "degraded": True, "indexed": 0, "skipped": 0,
                "model": "", "error": "未配置 embedding 模型"}
    # 隐藏动作也使用同一把短期语义可见性锁：已经开始发送的批次先完成，随后隐藏
    # 会删除它的向量；隐藏接口返回后，后续批次一定会在这里重新过滤。
    with _SEMANTIC_VISIBILITY_LOCK:
        items = text_items(asset_ids)
        if checkpoint:
            checkpoint()
        embedder = (_embedder(cfg, effective, checkpoint=checkpoint) if checkpoint
                    else _embedder(cfg, effective))
        result = semantic.index_texts(
            items, embedder, model=model, profile_hash=profile_hash,
        )
        # semantic 的 conn 参数刻意允许任务线程复用连接；网络请求不持有全局写锁，
        # 成功写完后在这里提交这一批，失败则不会产生半批向量。
        db.connect().commit()
    result["requested"] = len(asset_ids)
    result["missing"] = max(0, len(asset_ids) - len(items))
    result["profile_id"] = profile_hash
    return result


def _handle_index_batch(_task: dict, item_key: str) -> None:
    try:
        ids = json.loads(item_key)
    except (json.JSONDecodeError, TypeError) as exc:
        raise RuntimeError("语义索引任务数据损坏") from exc
    if not isinstance(ids, list):
        raise RuntimeError("语义索引任务数据不是素材列表")
    params = db.jloads(_task.get("params_json"), {}) or {}
    frozen = params.get("embedding")
    snapshot = params.get('ai_snapshot')
    if not isinstance(frozen, dict) or not isinstance(snapshot, dict):
        # Old tasks froze public endpoint details but not the credentials; using
        # today's key could silently change which account receives the text.
        raise RuntimeError("旧语义索引任务缺少完整模型快照，已停止；请重新建立索引")
    # Report missing/corrupt snapshots as a configuration issue, before any
    # request, instead of obscuring them as a generic network failure.
    connections.config_for('embedding', snapshot=snapshot, cfg=get_cfg())
    normalized = embeddings.embedding_profile(
        base_url=frozen.get("base_url"), model=frozen.get("model"),
        provider=frozen.get("provider"), timeout=frozen.get("timeout"),
    )
    checkpoint = None
    if params.get('automatic'):
        def checkpoint():
            if not _automatic_allowed(normalized):
                _cancel_automatic(_task)
                raise tasks.TaskInterrupted(_AUTO_STOP_REASON)
            tasks.checkpoint(_task['task_id'])
        checkpoint()
    result = index_asset_ids(ids, profile=normalized, ai_snapshot=snapshot,
                             **({'checkpoint': checkpoint} if checkpoint else {}))
    if not result.get("ok"):
        # task_items.error 会持久化；第三方响应正文/异常文本不进入任务表，避免恶意或
        # 异常服务把请求凭据回显后被长期保存。详细错误仅留在本次内存返回值中。
        raise RuntimeError("embedding 调用失败；请检查地址、模型、密钥或服务状态后重试")


def register() -> None:
    tasks.register(TASK_KIND, _handle_index_batch)
    tasks.register(SETUP_TASK_KIND, _handle_setup)


def ensure_index(*, automatic: bool = False) -> dict:
    return start_index(automatic=automatic)


def start_index(asset_ids: Sequence[str] | None = None, *, automatic: bool = False) -> dict:
    # Polls, enable actions and explicit requests must not enqueue duplicates.
    with _INDEX_LOCK:
        return _start_index(asset_ids, automatic=automatic)


def _start_index(asset_ids: Sequence[str] | None = None, *, automatic: bool = False) -> dict:
    cfg = get_cfg()
    snapshot = connections.snapshot_for('embedding', cfg=cfg)
    fixed = connections.config_for('embedding', snapshot=snapshot, cfg=cfg)
    profile = embeddings.embedding_profile(fixed)
    model = str(profile["model"])
    if not model:
        raise ValueError("请先在设置里填写 embedding 模型")
    if automatic and not _automatic_allowed(profile):
        return {'ok': True, 'count': 0, 'task_id': None, 'auto_index': _auto_policy(cfg, profile)}
    active = _active_task(TASK_KIND)
    if active and asset_ids is None and _task_profile_matches(active, profile):
        scope = db.jloads(active.get("scope_json"), {}) or {}
        return {
            "ok": True, "task_id": active["task_id"], "existing": True,
            "count": int(scope.get("asset_count") or 0),
            "model": model, "profile_id": embeddings.embedding_profile_id(profile),
        }
    if asset_ids is None:
        profile_hash = embeddings.embedding_profile_id(profile)
        ids = [r[0] for r in db.connect().execute(
            "SELECT a.asset_id FROM assets a "
            "LEFT JOIN asset_embeddings e ON e.asset_id=a.asset_id "
            "AND e.model=? AND e.profile_hash=? "
            "LEFT JOIN asset_embedding_dirty d ON d.asset_id=a.asset_id AND d.model=? "
            f"WHERE ({_VISIBLE_ASSET_SQL}) "
            "AND (e.asset_id IS NULL OR d.asset_id IS NOT NULL) "
            "ORDER BY a.created_at,a.asset_id",
            (model, profile_hash, model),
        ).fetchall()]
    else:
        wanted = list(dict.fromkeys(str(x) for x in asset_ids if str(x)))
        ids = _visible_asset_ids(wanted)
    items = [json.dumps(chunk, ensure_ascii=False, separators=(",", ":"))
             for chunk in db.chunks(ids, INDEX_BATCH)]
    if automatic and not items:
        return {'ok': True, 'task_id': None, 'count': 0, 'batches': 0,
                'model': model, 'profile_id': embeddings.embedding_profile_id(profile)}
    task_id = tasks.create_task(
        "text", TASK_KIND, "自动补齐含义索引" if automatic else "建立语义索引", items,
        scope={"asset_count": len(ids)},
        params={"embedding": profile, "ai_snapshot": snapshot, "batch_size": INDEX_BATCH,
                "automatic": automatic},
    )
    return {"ok": True, "task_id": task_id, "count": len(ids),
            "batches": len(items), "model": model,
            "provider": profile["provider"], "base_url": profile["base_url"],
            "profile_id": embeddings.embedding_profile_id(profile)}


def _coverage(conn, *, model: str, profile_hash: str) -> dict:
    total = int(conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0])
    eligible = int(conn.execute(
        f"SELECT COUNT(*) FROM assets a WHERE {_VISIBLE_ASSET_SQL}"
    ).fetchone()[0])
    if not model:
        return {
            "assets_total": total,
            "eligible_total": eligible,
            "hidden_excluded": total - eligible,
            "indexed": 0,
            "dirty": 0,
            "missing": eligible,
            "coverage": 1.0 if eligible == 0 else 0.0,
            "complete": eligible == 0,
        }
    row = conn.execute(
        "SELECT "
        "COALESCE(SUM(CASE WHEN d.asset_id IS NULL THEN 1 ELSE 0 END),0) clean,"
        "COALESCE(SUM(CASE WHEN d.asset_id IS NOT NULL THEN 1 ELSE 0 END),0) dirty "
        "FROM asset_embeddings e "
        "JOIN assets a ON a.asset_id=e.asset_id "
        "LEFT JOIN asset_embedding_dirty d ON d.asset_id=e.asset_id AND d.model=e.model "
        f"WHERE e.model=? AND e.profile_hash=? AND {_VISIBLE_ASSET_SQL}",
        (model, profile_hash),
    ).fetchone()
    indexed = int(row["clean"] or 0)
    dirty = int(row["dirty"] or 0)
    missing = max(0, eligible - indexed)
    complete = indexed == eligible and dirty == 0
    return {
        "assets_total": total,
        "eligible_total": eligible,
        "hidden_excluded": total - eligible,
        "indexed": indexed,
        "dirty": dirty,
        "missing": missing,
        "coverage": 1.0 if eligible == 0 else min(1.0, indexed / eligible),
        "complete": complete,
    }


def _auto_policy(cfg, profile: dict) -> dict:
    if not bool(getattr(cfg, 'semantic_search_enabled', False)):
        return {'state': 'off', 'note': '已关闭自动补齐；已有索引保留。'}
    if not profile.get('model'):
        return {'state': 'needs_model', 'note': '等待本机含义模型准备完成。'}
    if not embeddings._is_loopback_endpoint(profile.get('base_url', '')):
        return {'state': 'remote_blocked', 'note': '当前模型位于其他设备或在线服务；自动补齐仅使用本机，未发送素材文本。'}
    return {'state': 'waiting', 'note': '会自动补齐缺失或已更新的素材文本索引。'}


def _automatic_allowed(profile: dict) -> bool:
    cfg = get_cfg()
    return (_auto_policy(cfg, profile)['state'] == 'waiting'
            and embeddings.embedding_profile_id(_profile(cfg))
            == embeddings.embedding_profile_id(profile))


def _cancel_automatic(task: dict) -> None:
    tasks.cancel_task(task['task_id'])
    db.write(lambda conn: conn.execute(
        'UPDATE tasks SET error=? WHERE task_id=?', (_AUTO_STOP_REASON, task['task_id'])))


def _stop_ineligible_auto_tasks() -> None:
    enabled = bool(getattr(get_cfg(), 'semantic_search_enabled', False))
    active = db.connect().execute(
        "SELECT * FROM tasks WHERE kind IN (?,?) AND status IN ('pending','running','paused')",
        (TASK_KIND, SETUP_TASK_KIND)).fetchall()
    for row in active:
        task = dict(row)
        params = db.jloads(task.get('params_json'), {}) or {}
        if task['kind'] == SETUP_TASK_KIND:
            if not enabled:
                _cancel_automatic(task)
        elif params.get('automatic') and not _automatic_allowed(params.get('embedding') or {}):
            _cancel_automatic(task)


def settings_changed() -> None:
    """Stop queued automatic work immediately; wake maintenance after a toggle."""
    with _INDEX_LOCK:
        _stop_ineligible_auto_tasks()
    _AUTO_WAKE.set()


def auto_index_tick() -> dict:
    """One local-only, idempotent maintenance pass; useful without a browser."""
    with _INDEX_LOCK:
        _stop_ineligible_auto_tasks()
        current = status()
        if current['auto_index']['state'] != 'waiting':
            return current['auto_index']
        result = ensure_index(automatic=True)
        return {'state': 'indexing' if result.get('task_id') else 'ready',
                'note': '正在本机补齐含义索引。' if result.get('task_id') else '含义索引已补齐。',
                **result}


def start_auto_index() -> None:
    """Start one low-priority scheduler; network work stays in the task queue."""
    global _AUTO_THREAD
    with _INDEX_LOCK:
        if _AUTO_THREAD and _AUTO_THREAD.is_alive():
            _AUTO_WAKE.set()
            return
        _AUTO_STOP.clear()
        def run():
            try:
                while not _AUTO_STOP.is_set():
                    _AUTO_WAKE.clear()
                    try:
                        auto_index_tick()
                    except Exception:
                        # Transient restore/schema locks must not kill maintenance,
                        # and provider exceptions must not leak credentials to logs.
                        pass
                    _AUTO_WAKE.wait(AUTO_INDEX_INTERVAL)
            finally:
                db.close_local()
        _AUTO_THREAD = threading.Thread(target=run, name='miying-semantic-maintenance', daemon=True)
        _AUTO_THREAD.start()


def stop_auto_index() -> None:
    _AUTO_STOP.set()
    _AUTO_WAKE.set()
    if _AUTO_THREAD and _AUTO_THREAD is not threading.current_thread():
        _AUTO_THREAD.join(timeout=2)


def status() -> dict:
    semantic.ensure_schema()
    conn = db.connect()
    rows = conn.execute(
        "SELECT e.model,e.profile_hash profile_id,COUNT(*) total,"
        "SUM(CASE WHEN d.asset_id IS NULL THEN 1 ELSE 0 END) count,"
        "SUM(CASE WHEN d.asset_id IS NOT NULL THEN 1 ELSE 0 END) dirty,"
        "MAX(e.updated_at) updated_at,MAX(e.dimension) dimension "
        "FROM asset_embeddings e LEFT JOIN asset_embedding_dirty d "
        "ON d.asset_id=e.asset_id AND d.model=e.model "
        "GROUP BY e.model,e.profile_hash ORDER BY updated_at DESC"
    ).fetchall()
    cfg = get_cfg()
    profile = _profile(cfg)
    model = str(profile["model"])
    profile_hash = embeddings.embedding_profile_id(profile)
    models = [dict(row) for row in rows]
    coverage = _coverage(conn, model=model, profile_hash=profile_hash)
    setup_task = _active_task(SETUP_TASK_KIND)
    active_index_task = _active_task(TASK_KIND)
    index_task = (
        active_index_task
        if active_index_task and _task_profile_matches(active_index_task, profile)
        else None
    )
    stale_index_task = active_index_task if active_index_task and not index_task else None
    last_setup = db.connect().execute(
        "SELECT task_id,status,error,updated_at FROM tasks WHERE kind=? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (SETUP_TASK_KIND,),
    ).fetchone()
    last_setup = dict(last_setup) if last_setup else None
    last_index = db.connect().execute(
        "SELECT task_id,status,error,done,total,failed,updated_at,params_json "
        "FROM tasks WHERE kind=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (TASK_KIND,),
    ).fetchone()
    last_index = dict(last_index) if last_index else None
    last_index_matches = bool(
        last_index and _task_profile_matches(last_index, profile)
    )
    enabled = bool(getattr(cfg, "semantic_search_enabled", False))
    auto_index = _auto_policy(cfg, profile)
    if auto_index['state'] == 'waiting':
        if index_task:
            paused = index_task.get('status') == 'paused'
            auto_index = {'state': 'paused' if paused else 'indexing',
                          'note': '索引任务已暂停，可在任务中继续。' if paused else '正在本机补齐含义索引。'}
        elif coverage['complete']:
            auto_index = {'state': 'ready', 'note': '含义索引已补齐；新增或修改后会自动更新。'}
        elif last_index_matches and last_index.get('status') in {'failed', 'partial'} and (
                time.time() - float(last_index.get('updated_at') or 0) < AUTO_RETRY_SECONDS):
            auto_index = {'state': 'retry_wait', 'note': '本机模型暂未完成索引，稍后自动重试；文字搜索仍可使用。'}
        elif last_index_matches and last_index.get('status') in {'cancelled', 'dismissed'} and (
                last_index.get('error') != _AUTO_STOP_REASON):
            auto_index = {'state': 'paused', 'note': '索引任务已停止，可在任务中继续，或重新开启含义相似搜索。'}
    if setup_task:
        state = "preparing"
    elif index_task:
        state = "indexing"
    elif enabled and model and coverage["complete"]:
        state = "ready"
    elif enabled and model and (coverage["indexed"] or coverage["dirty"]):
        state = "partial"
    elif (
        (last_setup and last_setup.get("status") in {"failed", "partial"})
        or (
            last_index_matches
            and last_index.get("status") in {"failed", "partial"}
        )
    ):
        state = "error"
    elif model:
        state = "configured"
    else:
        state = "off"
    return {
        "configured": bool(model),
        "enabled": enabled,
        "auto_index": auto_index,
        "state": state,
        "model": model,
        "base_url": profile["base_url"],
        "provider": profile["provider"],
        "profile_id": profile_hash,
        **coverage,
        "models": models,
        "setup_task": setup_task,
        "index_task": index_task,
        "stale_index_task": stale_index_task,
        "last_setup": last_setup,
        "last_index": last_index,
        "failed": int((index_task or last_index or {}).get("failed") or 0),
        "sends": ["素材名称", "相对路径", "标签", "AI 描述", "人工备注"],
        "sends_images": False,
    }


def hybrid_search(query: str, *, facets: dict | None = None, scope: dict | None = None,
                  limit: int = 120, offset: int = 0, sort: str = "default",
                  with_facets: bool = True, include_ids: bool = False) -> dict:
    """关键词与语义结果用 RRF 融合；任一语义故障都显式退回原关键词搜索。"""
    query = str(query or "").strip()
    facets = facets or {}
    limit = max(1, min(int(limit or 120), 500))
    offset = max(0, int(offset or 0))
    def keyword_result():
        out = search.search(query=query, facets=facets, scope=scope, limit=limit,
                            offset=offset, sort=sort, with_facets=with_facets)
        if include_ids:
            ids = search.ordered_ids(query, facets, scope)
            out["asset_ids"] = search._order(ids, sort) if sort not in ("", "default", "relevance") else ids
        return out

    if not query:
        return keyword_result()
    if search.has_exact_filename(query):
        out = keyword_result()
        out.update({"semantic_used": False, "semantic_degraded": False,
                    "semantic_reason": "文件名精确匹配，保留文字结果，不扩展相似素材"})
        return out
    cfg = get_cfg()
    try:
        fixed = connections.config_for('embedding', cfg=cfg)
    except ValueError as exc:
        out = keyword_result()
        out.update({'semantic_used': False, 'semantic_degraded': True, 'semantic_reason': str(exc)})
        return out
    profile = embeddings.embedding_profile(fixed)
    model = str(profile["model"])
    profile_hash = embeddings.embedding_profile_id(profile)
    if not model:
        out = keyword_result()
        out.update({"semantic_used": False, "semantic_degraded": True,
                    "semantic_reason": "未配置 embedding 模型"})
        return out
    semantic.ensure_schema()
    coverage = _coverage(db.connect(), model=model, profile_hash=profile_hash)
    if not coverage["indexed"] or coverage["eligible_total"] == 0:
        out = keyword_result()
        if coverage["eligible_total"] == 0:
            reason = "当前没有可建立含义索引的可见素材"
        else:
            reason = (
                f"当前 embedding 模型 {model} 尚无可用的含义索引，"
                "暂用标签与文字搜索："
                f"{coverage['indexed']}/{coverage['eligible_total']}"
            )
        out.update({
            "semantic_used": False,
            "semantic_degraded": True,
            "semantic_reason": reason,
            "semantic_coverage": coverage,
        })
        return out

    # 关键词结果完整保留，只有前 RESULT_WINDOW 条参与 RRF；这样第 1001 条以后仍可
    # 正确分页，语义相似度也不会把关键词真实 total 截成固定的 1000。
    lexical_all = search.ordered_ids(query, facets, scope)
    lexical = lexical_all[:RESULT_WINDOW]
    # Establish the same semantic candidate set for this query and folder scope
    # before applying facets. Searching a new color-only vector pool used to fill
    # the top-300 window with unrelated rows (16 gold results became 300).
    # Hidden folders are excluded by semantic.query_by_vector in either case.
    allowed = search.ordered_ids("", {}, scope) if scope else None
    result = semantic.semantic_search(
        query, _embedder(fixed, profile, interactive=True),
        model=model, profile_hash=profile_hash,
        limit=RESULT_WINDOW, asset_ids=allowed,
    )
    if not result.get("ok"):
        out = keyword_result()
        out.update({"semantic_used": False, "semantic_degraded": True,
                    "semantic_reason": result.get("error") or "语义服务不可用",
                    "semantic_privacy": result.get("privacy")})
        return out

    matches = result.get("matches") or []
    if matches:
        best = float(matches[0].get("score") or 0.0)
        cutoff = max(SEMANTIC_SCORE_FLOOR, best - 0.15)
        matches = [
            item for item in matches
            if float(item.get("score") or 0.0) >= cutoff
        ][:SEMANTIC_RESULT_LIMIT]
    if facets:
        narrowed = set(search.ordered_ids("", facets, scope))
        matches = [item for item in matches if str(item['asset_id']) in narrowed]
    fused: dict[str, float] = {}
    lexical_weight = 1.5 if lexical else 1.0
    semantic_weight = 0.85 if lexical else 1.0
    for rank, aid in enumerate(lexical, 1):
        fused[aid] = fused.get(aid, 0.0) + lexical_weight / (60 + rank)
    semantic_scores: dict[str, float] = {}
    for rank, item in enumerate(matches, 1):
        aid = str(item["asset_id"])
        semantic_scores[aid] = float(item.get("score") or 0.0)
        fused[aid] = fused.get(aid, 0.0) + semantic_weight / (60 + rank) + max(0.0, semantic_scores[aid]) * 1e-5
    ranked_head = sorted(fused, key=lambda aid: (-fused[aid], aid))
    seen = set(ranked_head)
    ranked = ranked_head + [aid for aid in lexical_all if aid not in seen]
    if sort not in ("", "default", "relevance"):
        ranked = search._order(ranked, sort)
    page_ids = ranked[offset:offset + limit]
    cards = search._hydrate(page_ids)
    for card in cards:
        if card["asset_id"] in semantic_scores:
            card["semantic_score"] = round(semantic_scores[card["asset_id"]], 4)
    out = {
        "total": len(ranked), "assets": cards, "limit": limit, "offset": offset,
        "sort": sort, "semantic_used": True, "semantic_degraded": False,
        "semantic_partial": not coverage["complete"],
        "semantic_coverage": coverage,
        "semantic_reason": (
            f"含义索引已覆盖 {coverage['indexed']}/{coverage['eligible_total']}；其余素材仍可按文字查找"
            if not coverage["complete"] else ""
        ),
        "semantic_model": result.get("model") or model,
        "semantic_response_model": result.get("response_model") or result.get("model") or model,
        "semantic_privacy": result.get("privacy"),
        "hybrid_window": RESULT_WINDOW,
    }
    if include_ids:
        out["asset_ids"] = ranked
    if with_facets:
        out["facets"] = search.facet_counts(ranked)
    return out
