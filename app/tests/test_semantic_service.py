"""混合检索编排：文本索引、RRF 结果与关键词降级。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pytest

from app import db
from app.core import assets, folders, inheritance, search, semantic, semantic_service, tags


class _OneClickConfig(SimpleNamespace):
    def __init__(self, **kwargs):
        defaults = dict(connections=[], model_routes={}, model='', local_model='', api_model='',
                        transcription_model='', local_base_url='', local_api_key='',
                        api_base_url='', remote_api_key='', provider='local',
                        timeout=240, temperature=0.1, embedding_timeout=30,
                        embedding_api_key='', embedding_follow_vision=False)
        defaults.update(kwargs)
        super().__init__(**defaults)

    def save_model_settings(self, values):
        for key, value in values.items():
            if key == "clear_embedding_api_key":
                if value:
                    self.embedding_api_key = ""
                continue
            setattr(self, key, value)

    def save_app_settings(self, values):
        for key, value in values.items():
            setattr(self, key, value)



def _select_embedding(cfg, *, model=None, base_url=None):
    semantic_service.connections.public_settings(cfg)
    route = cfg.model_routes['embedding']
    row = next(c for c in cfg.connections if c['id'] == route['connection_id'])
    if model:
        row['models'] = list(dict.fromkeys([*row['models'], model]))
        route['model'] = model
    if base_url:
        row['base_url'] = base_url


def _one_click_cfg(tmp_path):
    return _OneClickConfig(
        embedding_model="", embedding_base_url="", embedding_provider="auto",
        embedding_api_key="", embedding_follow_vision=False, embedding_timeout=30,
        provider="local", base_url="http://127.0.0.1:11434/v1", api_key="",
        model="", local_base_url="http://127.0.0.1:11434/v1", local_api_key="",
        api_base_url="https://api.example.test/v1", remote_api_key="",
        semantic_search_enabled=False, out_dir=tmp_path,
    )


def test_one_click_semantic_uses_installed_local_model_and_starts_index(tmp_path, monkeypatch):
    cfg = _one_click_cfg(tmp_path)
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    monkeypatch.setattr(semantic_service, "_active_task", lambda _kind: None)
    monkeypatch.setattr(
        semantic_service, "_installed_ollama_embedding_model",
        lambda: "qwen3-embedding:0.6b",
    )
    monkeypatch.setattr(
        semantic_service, "_test_profile",
        lambda profile, **_kwargs: {"ok": True, "model": profile["model"], "dimension": 1024},
    )
    monkeypatch.setattr(
        semantic_service, "ensure_index",
        lambda **kwargs: {"ok": True, "task_id": "task-index", "count": 12},
    )

    result = semantic_service.enable_one_click()

    assert result["ok"] is True and result["state"] == "indexing"
    assert cfg.semantic_search_enabled is True
    fixed = semantic_service.connections.config_for('embedding', cfg=cfg)
    assert fixed.embedding_model == "qwen3-embedding:0.6b"
    assert fixed.embedding_base_url == "http://127.0.0.1:11434/v1"
    assert fixed.embedding_follow_vision is False


def test_one_click_semantic_queues_model_download_when_ollama_has_no_embedding(
        tmp_path, monkeypatch):
    cfg = _one_click_cfg(tmp_path)
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    monkeypatch.setattr(semantic_service, "_active_task", lambda _kind: None)
    monkeypatch.setattr(semantic_service, "_installed_ollama_embedding_model", lambda: "")
    monkeypatch.setattr(semantic_service, "_ensure_ollama_running", lambda: True)
    created = {}

    def fake_create(queue, kind, title, items, **kwargs):
        created.update(queue=queue, kind=kind, title=title, items=items, kwargs=kwargs)
        return "task-setup"

    monkeypatch.setattr(semantic_service.tasks, "create_task", fake_create)
    result = semantic_service.enable_one_click()

    assert result == {
        "ok": True, "state": "preparing", "task_id": "task-setup",
        "model": "qwen3-embedding:0.6b",
    }
    assert created["queue"] == "text"
    assert created["kind"] == semantic_service.SETUP_TASK_KIND
    assert cfg.semantic_search_enabled is True


def test_enabled_semantic_is_ready_in_an_empty_library(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-empty.sqlite"))
    db.init_db()
    cfg = _one_click_cfg(tmp_path)
    cfg.embedding_model = "qwen3-embedding:0.6b"
    cfg.embedding_base_url = "http://127.0.0.1:11434/v1"
    cfg.embedding_provider = "local"
    cfg.semantic_search_enabled = True
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)

    current = semantic_service.status()

    assert current["assets_total"] == 0
    assert current["enabled"] is True
    assert current["state"] == "ready"
    db.close_local()


def test_semantic_vector_results_exclude_hidden_folder_ancestors(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-hidden.sqlite"))
    db.init_db()
    visible_folder = folders.ensure("vol", "visible")
    hidden_root = folders.ensure("vol", "private")
    hidden_child = folders.ensure("vol", "private/child")
    folders.set_meta(hidden_root, hidden=1)
    visible = assets.upsert(
        "vol", visible_folder, "visible/clip.mov", "visible.mov", "video", 1, 1,
    )
    hidden = assets.upsert(
        "vol", hidden_child, "private/child/clip.mov", "hidden.mov", "video", 1, 1,
    )
    semantic.upsert_embeddings(
        [
            {"asset_id": visible, "vector": np.asarray([1, 0], dtype=np.float32)},
            {"asset_id": hidden, "vector": np.asarray([1, 0], dtype=np.float32)},
        ],
        model="embed-test",
    )

    found = semantic.query_by_vector([1, 0], model="embed-test", limit=20)

    assert [item["asset_id"] for item in found] == [visible]
    db.close_local()


def test_hiding_folder_removes_vectors_and_blocks_future_embedding_requests(
        tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-hide-boundary.sqlite"))
    db.init_db()
    cfg = _one_click_cfg(tmp_path)
    cfg.embedding_model = "embed-test"
    cfg.embedding_base_url = "http://127.0.0.1:11434/v1"
    cfg.embedding_provider = "local"
    cfg.semantic_search_enabled = True
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)

    visible_folder = folders.ensure("vol", "public")
    hidden_root = folders.ensure("vol", "private")
    hidden_child = folders.ensure("vol", "private/child")
    visible = assets.upsert(
        "vol", visible_folder, "public/visible.mov", "VISIBLE.mov", "video", 1, 1,
    )
    hidden = assets.upsert(
        "vol", hidden_child, "private/child/secret.mov", "TOP-SECRET.mov",
        "video", 1, 1,
    )
    profile = semantic_service._profile(cfg)
    profile_id = semantic_service.embeddings.embedding_profile_id(profile)
    semantic.upsert_embeddings(
        [
            {"asset_id": visible, "vector": np.asarray([1, 0], dtype=np.float32)},
            {"asset_id": hidden, "vector": np.asarray([0, 1], dtype=np.float32)},
        ],
        model=profile["model"],
        profile_hash=profile_id,
    )

    hidden_result = semantic_service.set_folder_hidden(hidden_root, True)

    assert hidden_result["assets"] == 1
    assert hidden_result["embeddings_removed"] == 1
    remaining = {
        str(row[0]) for row in db.connect().execute(
            "SELECT asset_id FROM asset_embeddings"
        ).fetchall()
    }
    assert remaining == {visible}

    sent_texts = []

    def fake_embedder(texts):
        sent_texts.extend(texts)
        return {
            "ok": True, "degraded": False, "model": "embed-test",
            "vectors": [np.asarray([1, 0], dtype=np.float32) for _ in texts],
        }

    monkeypatch.setattr(
        semantic_service, "_embedder",
        lambda _cfg, _profile=None, **_kwargs: fake_embedder,
    )
    indexed = semantic_service.index_asset_ids([visible, hidden])

    assert indexed["requested"] == 2
    assert indexed["missing"] == 1
    assert all("TOP-SECRET" not in text for text in sent_texts)
    current = semantic_service.status()
    assert current["assets_total"] == 2
    assert current["eligible_total"] == 1
    assert current["hidden_excluded"] == 1
    db.close_local()


def test_semantic_service_indexes_metadata_and_finds_nonliteral_match(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-service.sqlite"))
    db.init_db()
    tags.seed_if_empty()
    cfg = _OneClickConfig(
        embedding_model="embed-test", embedding_base_url="http://127.0.0.1:1/v1",
        embedding_timeout=3, provider="local", base_url="http://127.0.0.1:1/v1",
        api_key="", out_dir=tmp_path,
    )
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)

    def fake_embedder(texts):
        vectors = []
        for text in texts:
            city = any(word in text for word in ("城市", "霓虹", "都市", "夜生活"))
            vectors.append(np.asarray([1.0, 0.0] if city else [0.0, 1.0], dtype=np.float32))
        return {"ok": True, "degraded": False, "model": "embed-test", "vectors": vectors,
                "usage": {}, "privacy": {"mode": "local", "leaves_device": False}}

    monkeypatch.setattr(
        semantic_service, "_embedder",
        lambda _cfg, _profile=None, **_kwargs: fake_embedder,
    )
    city = assets.upsert("vol", "folder", "city.mov", "city.mov", "video", 1, 1)
    woods = assets.upsert("vol", "folder", "woods.mov", "woods.mov", "video", 1, 1)
    assets.set_description(city, desc_ai="城市霓虹与街头人群")
    assets.set_description(woods, desc_ai="森林溪流与晨雾")
    inheritance.recompute_many([city, woods])

    indexed = semantic_service.index_asset_ids([city, woods])
    assert indexed["ok"] and indexed["indexed"] == 2
    result = semantic_service.hybrid_search("都市夜生活", limit=20)
    assert result["semantic_used"] is True
    assert result["assets"][0]["asset_id"] == city
    assert result["assets"][0]["semantic_score"] > 0.9

    assets.set_description(city, desc_ai="城市天际线")
    assert db.connect().execute(
        "SELECT COUNT(*) FROM asset_embedding_dirty WHERE asset_id=? AND model='embed-test'",
        (city,),
    ).fetchone()[0] == 1
    assert all(item["asset_id"] != city for item in semantic.query_by_vector(
        [1, 0], model="embed-test", limit=20,
    ))
    rebuilt = semantic_service.index_asset_ids([city])
    assert rebuilt["indexed"] == 1
    assert db.connect().execute(
        "SELECT COUNT(*) FROM asset_embedding_dirty WHERE asset_id=?", (city,),
    ).fetchone()[0] == 0

    _select_embedding(cfg, base_url="http://127.0.0.1:2/v1")
    endpoint_changed = semantic_service.hybrid_search("都市夜生活", limit=20)
    assert endpoint_changed["semantic_used"] is False
    assert endpoint_changed["semantic_degraded"] is True
    # 模型名相同但 endpoint 不同也是另一向量空间，必须整批重嵌入，不能按旧 hash 跳过。
    endpoint_rebuild = semantic_service.index_asset_ids([city, woods])
    assert endpoint_rebuild["indexed"] == 2 and endpoint_rebuild["skipped"] == 0
    assert semantic_service.hybrid_search("都市夜生活", limit=20)["semantic_used"] is True

    _select_embedding(cfg, model="embed-new")
    changed = semantic_service.hybrid_search("都市夜生活", limit=20)
    assert changed["semantic_used"] is False and changed["semantic_degraded"] is True
    assert "embed-new" in changed["semantic_reason"]

    cfg.model_routes['embedding'] = None
    degraded = semantic_service.hybrid_search("都市夜生活", limit=20)
    assert degraded["semantic_degraded"] is True
    assert "未配置" in degraded["semantic_reason"]
    db.close_local()


def test_inherited_tag_change_marks_entire_recomputed_subtree_dirty(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-subtree.sqlite"))
    db.init_db()
    tags.seed_if_empty()
    cfg = _OneClickConfig(
        embedding_model="embed-test", embedding_base_url="http://127.0.0.1:1/v1",
        embedding_provider="local", embedding_api_key="", embedding_timeout=3,
        provider="local", base_url="http://127.0.0.1:1/v1", api_key="",
        local_base_url="http://127.0.0.1:1/v1", local_api_key="",
        api_base_url="https://api.example.test/v1", remote_api_key="", out_dir=tmp_path,
    )
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    monkeypatch.setattr(
        semantic_service, "_embedder",
        lambda _cfg, _profile=None, **_kwargs: lambda texts: {
            "ok": True, "degraded": False, "model": "embed-test",
            "vectors": [np.asarray([1, len(text)], dtype=np.float32) for text in texts],
        },
    )
    root = folders.ensure("vol", "root")
    child = folders.ensure("vol", "root/child")
    aid = assets.upsert("vol", child, "root/child/clip.mov", "clip.mov", "video", 1, 1)
    inheritance.recompute(aid)
    assert semantic_service.index_asset_ids([aid])["indexed"] == 1

    building_id = tags.get_by_name("建筑")["id"]
    folders.add_tags(root, [building_id])
    assert inheritance.recompute_subtree("vol", "root") == 1
    assert db.connect().execute(
        "SELECT COUNT(*) FROM asset_embedding_dirty WHERE asset_id=? AND model='embed-test'",
        (aid,),
    ).fetchone()[0] == 1
    assert semantic_service.index_asset_ids([aid])["indexed"] == 1

    tags.delete(building_id)
    assert db.connect().execute(
        "SELECT COUNT(*) FROM asset_embedding_dirty WHERE asset_id=? AND model='embed-test'",
        (aid,),
    ).fetchone()[0] == 1
    assert db.connect().execute(
        "SELECT COUNT(*) FROM asset_effective WHERE asset_id=? AND field='tag' AND value=?",
        (aid, building_id),
    ).fetchone()[0] == 0
    assert aid not in search.ordered_ids("建筑")
    db.close_local()


def test_index_task_freezes_nonsecret_profile_and_keeps_snapshot_after_config_switch(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-task.sqlite"))
    db.init_db()
    cfg = _OneClickConfig(
        embedding_model="embed-v1", embedding_base_url="https://embed.example.test/v1",
        embedding_provider="api", embedding_api_key="never-persist-this-secret",
        embedding_timeout=17, provider="local", base_url="http://127.0.0.1:11434/v1",
        api_key="local-active", local_base_url="http://127.0.0.1:11434/v1",
        local_api_key="local-secret", api_base_url="https://api.example.test/v1",
        remote_api_key="remote-secret", out_dir=tmp_path,
    )
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    created = semantic_service.start_index([])
    task = dict(db.connect().execute(
        "SELECT * FROM tasks WHERE task_id=?", (created["task_id"],),
    ).fetchone())
    assert task["queue"] == "text"
    params = json.loads(task["params_json"])
    assert params["embedding"] == {
        "model": "embed-v1", "base_url": "https://embed.example.test/v1",
        "provider": "api", "timeout": 17.0,
    }
    assert "never-persist-this-secret" not in task["params_json"]
    assert "remote-secret" not in task["params_json"]

    original_index = semantic_service.index_asset_ids
    monkeypatch.setattr(semantic_service, "index_asset_ids", lambda ids, profile=None, **_kwargs: {
        "ok": False, "error": "server echoed never-persist-this-secret",
    })
    with pytest.raises(RuntimeError) as failed:
        semantic_service._handle_index_batch(task, "[]")
    assert "never-persist-this-secret" not in str(failed.value)
    monkeypatch.setattr(semantic_service, "index_asset_ids", original_index)

    _select_embedding(cfg, model="embed-v2")
    semantic_service._handle_index_batch(task, "[]")
    fixed = semantic_service.connections.config_for('embedding', snapshot=params['ai_snapshot'], cfg=cfg)
    assert fixed.embedding_model == 'embed-v1'
    assert fixed.embedding_api_key == 'never-persist-this-secret'
    db.close_local()


def test_full_index_resume_only_queues_missing_or_dirty_assets(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-resume.sqlite"))
    db.init_db()
    cfg = _OneClickConfig(
        embedding_model="embed-v1", embedding_base_url="http://127.0.0.1:11434/v1",
        embedding_provider="local", embedding_api_key="", embedding_timeout=30,
        embedding_follow_vision=False, provider="local",
        base_url="http://127.0.0.1:11434/v1", api_key="",
        local_base_url="http://127.0.0.1:11434/v1", local_api_key="",
        api_base_url="https://api.example.test/v1", remote_api_key="", out_dir=tmp_path,
    )
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    indexed = assets.upsert("vol", "folder", "indexed.mov", "indexed.mov", "video", 1, 1)
    missing = assets.upsert("vol", "folder", "missing.mov", "missing.mov", "video", 1, 1)
    profile = semantic_service._profile(cfg)
    semantic.upsert_embeddings(
        [{"asset_id": indexed, "vector": np.asarray([1, 0], dtype=np.float32)}],
        model=profile["model"],
        profile_hash=semantic_service.embeddings.embedding_profile_id(profile),
    )

    created = semantic_service.start_index()
    assert created["count"] == 1
    item = db.connect().execute(
        "SELECT item_key FROM task_items WHERE task_id=?", (created["task_id"],),
    ).fetchone()[0]
    assert json.loads(item) == [missing]

    semantic.mark_dirty([indexed], reason="metadata")
    db.connect().execute("UPDATE tasks SET status='done' WHERE task_id=?", (created["task_id"],))
    db.connect().commit()
    resumed = semantic_service.start_index()
    assert resumed["count"] == 2
    db.close_local()


def test_partial_index_remains_searchable_with_explicit_coverage(
        tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-partial.sqlite"))
    db.init_db()
    cfg = _one_click_cfg(tmp_path)
    cfg.embedding_model = "embed-v1"
    cfg.embedding_base_url = "http://127.0.0.1:11434/v1"
    cfg.embedding_provider = "local"
    cfg.semantic_search_enabled = True
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    first = assets.upsert("vol", "folder", "first.mov", "first.mov", "video", 1, 1)
    assets.upsert("vol", "folder", "second.mov", "second.mov", "video", 1, 1)
    profile = semantic_service._profile(cfg)
    semantic.upsert_embeddings(
        [{"asset_id": first, "vector": np.asarray([1, 0], dtype=np.float32)}],
        model=profile["model"],
        profile_hash=semantic_service.embeddings.embedding_profile_id(profile),
    )
    monkeypatch.setattr(
        semantic_service,
        "_embedder",
        lambda *_args, **_kwargs: lambda texts: {
            "ok": True, "model": "embed-v1", "vectors": [[1, 0] for _ in texts],
        },
    )

    current = semantic_service.status()
    result = semantic_service.hybrid_search("孤独感", limit=20)

    assert current["state"] == "partial"
    assert current["indexed"] == 1
    assert current["eligible_total"] == 2
    assert current["missing"] == 1
    assert current["coverage"] == 0.5
    assert result["semantic_used"] is True
    assert result["semantic_degraded"] is False
    assert result["semantic_partial"] is True
    assert result["assets"][0]["asset_id"] == first
    assert "1/2" in result["semantic_reason"]
    db.close_local()


def test_ensure_index_new_profile_preserves_previously_queued_task(
        tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "semantic-stale-task.sqlite"))
    db.init_db()
    cfg = _one_click_cfg(tmp_path)
    cfg.embedding_model = "embed-v1"
    cfg.embedding_base_url = "http://127.0.0.1:11434/v1"
    cfg.embedding_provider = "local"
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    assets.upsert("vol", "folder", "clip.mov", "clip.mov", "video", 1, 1)
    old = semantic_service.start_index()
    assert old["count"] == 1

    _select_embedding(cfg, model="embed-v2")
    replacement = semantic_service.ensure_index()

    assert replacement["task_id"] != old["task_id"]
    old_status = db.connect().execute(
        "SELECT status FROM tasks WHERE task_id=?", (old["task_id"],),
    ).fetchone()[0]
    new_params = json.loads(db.connect().execute(
        "SELECT params_json FROM tasks WHERE task_id=?", (replacement["task_id"],),
    ).fetchone()[0])
    assert old_status == "pending"
    assert new_params["embedding"]["model"] == "embed-v2"
    db.close_local()


def test_hybrid_keeps_keyword_total_and_pages_after_rerank_window(monkeypatch):
    cfg = _OneClickConfig(
        embedding_model="embed-test", embedding_base_url="http://127.0.0.1:1/v1",
        embedding_provider="local", embedding_api_key="", embedding_timeout=3,
        provider="local", base_url="http://127.0.0.1:1/v1", api_key="",
        local_base_url="http://127.0.0.1:1/v1", local_api_key="",
        api_base_url="https://api.example.test/v1", remote_api_key="",
    )
    lexical = [f"asset-{index:04d}" for index in range(1505)]
    monkeypatch.setattr(search, "has_exact_filename", lambda _: False)
    monkeypatch.setattr(semantic_service, "get_cfg", lambda: cfg)
    monkeypatch.setattr(semantic, "ensure_schema", lambda: None)
    monkeypatch.setattr(semantic_service, "_coverage", lambda *_args, **_kwargs: {
        "assets_total": 1505, "eligible_total": 1505, "hidden_excluded": 0,
        "indexed": 1505, "dirty": 0, "missing": 0, "coverage": 1.0,
        "complete": True,
    })
    monkeypatch.setattr(semantic, "semantic_search", lambda *args, **kwargs: {
        "ok": True, "matches": [{"asset_id": "semantic-only", "score": 0.99}],
        "model": "embed-test", "privacy": {"mode": "local"},
    })
    monkeypatch.setattr(search, "ordered_ids", lambda query, facets, scope: list(lexical))
    monkeypatch.setattr(search, "_hydrate", lambda ids: [
        {"asset_id": aid} for aid in ids
    ])

    page = semantic_service.hybrid_search(
        "共同关键词", limit=100, offset=1400, with_facets=False,
    )
    assert page["semantic_used"] is True
    assert page["total"] == 1506
    assert len(page["assets"]) == 100
    assert page["assets"][0]["asset_id"] == "asset-1399"
    assert page["assets"][-1]["asset_id"] == "asset-1498"


@pytest.fixture
def facet_library(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'facet-library.sqlite'))
    db.init_db()
    cfg = _one_click_cfg(tmp_path)
    cfg.embedding_model = 'embed-facets'; cfg.embedding_provider = 'local'
    cfg.embedding_base_url = 'http://127.0.0.1:1/v1'
    monkeypatch.setattr(semantic_service, 'get_cfg', lambda: cfg)
    profile_hash = semantic_service.embeddings.embedding_profile_id(semantic_service._profile(cfg))
    names = ('20230221_WR7027.MP4', 'gold-near.MP4', 'gold-outside-window.MP4', 'gold-other-folder.MP4')
    ids = []
    for i, name in enumerate(names):
        rel = 'elsewhere' if i == 3 else 'chosen'
        fid = folders.ensure('facet-vol', rel)
        aid = assets.upsert('facet-vol', fid, f'{rel}/{name}', name, 'video', 1, 1)
        assets.set_facts(aid, {'color': ['青蓝' if i == 0 else '金黄']})
        inheritance.recompute(aid); ids.append(aid)
    semantic.upsert_embeddings([{'asset_id': aid, 'vector': np.array([1, i / 10], dtype=np.float32)}
                                for i, aid in enumerate(ids)], model=cfg.embedding_model, profile_hash=profile_hash)
    sent = []
    def embed(texts):
        sent.extend(texts)
        return {'ok': True, 'model': cfg.embedding_model, 'vectors': [[1, 0] for _ in texts]}
    monkeypatch.setattr(semantic_service, '_embedder', lambda *_a, **_kw: embed)
    monkeypatch.setattr(semantic_service, 'SEMANTIC_RESULT_LIMIT', 2)
    yield ids, sent
    db.close_local()


@pytest.mark.parametrize('query', ['20230221_WR7027', '20230221_WR7027.MP4', '20230221_wr7027.mp4'])
def test_exact_filename_never_expands_or_resurrects_after_facets(facet_library, query):
    from app.main import api_search, api_search_selection
    ids, sent = facet_library
    payload = {'q': query, 'hybrid': True, 'limit': 1}
    result = api_search(payload)
    assert result['total'] == 1 and result['assets'][0]['asset_id'] == ids[0]
    assert result['semantic_used'] is False and result['semantic_degraded'] is False
    assert api_search_selection(payload)['asset_ids'] == [ids[0]]
    assert api_search({**payload, 'offset': 1})['assets'] == []
    wrong_color = {**payload, 'facets': {'color': ['金黄']}}
    assert api_search(wrong_color)['total'] == 0
    assert api_search_selection(wrong_color)['asset_ids'] == []
    assert api_search({**wrong_color, 'facets_only': True})['total'] == 0
    assert api_search({**payload, 'scope': {'volume_id': 'facet-vol', 'rel_path': 'elsewhere'}})['total'] == 0
    assert sent == []


def test_semantic_facets_only_narrow_same_candidates_and_counts_pages_selection_agree(facet_library):
    from app.main import api_search, api_search_selection
    ids, sent = facet_library
    payload = {'q': '孤独的氛围', 'hybrid': True, 'limit': 1,
               'scope': {'volume_id': 'facet-vol', 'rel_path': 'chosen'}}
    first = api_search(payload)
    assert first['semantic_used'] is True and first['total'] == 2
    assert api_search_selection(payload)['asset_ids'] == ids[:2]
    assert api_search({**payload, 'offset': 1})['assets'][0]['asset_id'] == ids[1]
    gold_count = next(x['count'] for x in first['facets']['color'] if x['value'] == '金黄')
    filtered = {**payload, 'facets': {'color': ['金黄']}, 'media': 'video'}
    result = api_search(filtered)
    assert result['total'] == gold_count == 1
    assert [a['asset_id'] for a in result['assets']] == [ids[1]]
    assert api_search_selection(filtered)['asset_ids'] == [ids[1]]
    assert api_search({**filtered, 'offset': 1})['assets'] == []
    facets_only = api_search({**filtered, 'facets_only': True})
    assert facets_only['total'] == 1
    assert next(x['count'] for x in facets_only['facets']['color'] if x['value'] == '金黄') == 1
    assert api_search({**payload, 'facets': {'color': ['金黄']}, 'media': 'image'})['total'] == 0
    assert sent and set(sent) == {'孤独的氛围'}
