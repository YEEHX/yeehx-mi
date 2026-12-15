"""AI 基础层回归：embeddings、语义 BLOB、多帧、溯源和重打对账。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app import db
from app.ai import embeddings, provenance, vision
from app.core import assets, projects, search, semantic, tags
from app.scan import tagging


class _Response:
    def __init__(self, status_code: int, body: dict, text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        return self._body


@pytest.fixture()
def ai_db(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "ai.sqlite"))
    tags.invalidate_term_cache()
    db.init_db()
    tags.seed_if_empty()
    yield
    db.close_local()
    tags.invalidate_term_cache()


def test_embeddings_batch_order_float32_and_explicit_degrade():
    calls: list[list[str]] = []

    def requester(url, *, json, headers, timeout):
        batch = list(json["input"])
        calls.append(batch)
        data = [
            {"index": i, "embedding": [float(len(text)), float(ord(text[0]))]}
            for i, text in enumerate(batch)
        ]
        return _Response(200, {"model": "embed-v1", "data": list(reversed(data)),
                               "usage": {"prompt_tokens": len(batch)}})

    result = embeddings.embed_texts(
        ["a", "bb", "ccc", "dddd", "eeeee"], base_url="https://example.test/v1",
        api_key="secret", model="embed-v1", batch_size=2, requester=requester,
    )
    assert result["ok"] and not result["degraded"] and result["batches"] == 3
    assert calls == [["a", "bb"], ["ccc", "dddd"], ["eeeee"]]
    assert all(vector.dtype == np.float32 for vector in result["vectors"])
    assert [float(vector[0]) for vector in result["vectors"]] == [1, 2, 3, 4, 5]
    assert result["privacy"]["mode"] == "cloud"

    count = {"value": 0}

    def fails_second(url, *, json, headers, timeout):
        count["value"] += 1
        if count["value"] == 2:
            return _Response(503, {}, "busy")
        return _Response(200, {"data": [{"index": i, "embedding": [1, i + 1]}
                                          for i, _ in enumerate(json["input"])]})

    failed = embeddings.embed_texts(
        ["a", "b", "c"], base_url="http://127.0.0.1:11434/v1",
        model="local-embed", batch_size=2, requester=fails_second,
    )
    assert not failed["ok"] and failed["degraded"]
    assert failed["vectors"] == [] and failed["completed"] == 2
    assert failed["privacy"]["mode"] == "local"

    echoed = embeddings.embed_texts(
        ["a"], base_url="https://example.test/v1", api_key="must-not-leak",
        model="embed-v1", requester=lambda *args, **kwargs: _Response(
            401, {}, "Authorization: Bearer must-not-leak",
        ),
    )
    assert "must-not-leak" not in echoed["error"]


def test_remote_embedding_does_not_reuse_local_vision_key():
    seen: list[str] = []

    def requester(url, *, json, headers, timeout):
        seen.append(headers.get("Authorization", ""))
        return _Response(200, {"data": [{"index": 0, "embedding": [1, 2]}]})

    cfg = SimpleNamespace(
        provider="local", base_url="http://127.0.0.1:11434/v1", api_key="local-active",
        local_base_url="http://127.0.0.1:11434/v1", local_api_key="local-secret",
        api_base_url="https://api.example.test/v1", remote_api_key="remote-secret",
        embedding_base_url="https://embed.example.test/v1", embedding_provider="auto",
        embedding_api_key="", embedding_model="embed-v1", embedding_timeout=30,
    )
    result = embeddings.embed_texts(["城市夜景"], cfg, requester=requester)
    assert result["ok"] and result["provider"] == "api"
    assert seen == ["Bearer remote-secret"]

    cfg.embedding_api_key = "independent-embedding-secret"
    embeddings.embed_texts(["城市夜景"], cfg, requester=requester)
    assert seen[-1] == "Bearer independent-embedding-secret"

    cfg.embedding_base_url = "http://127.0.0.2:11434/v1"
    cfg.embedding_api_key = ""
    profile = embeddings.embedding_profile(cfg)
    assert profile["provider"] == "local"
    assert embeddings.resolve_embedding_api_key(cfg, profile=profile) == "local-secret"


def test_embedding_can_explicitly_follow_the_active_tagging_connection():
    cfg = SimpleNamespace(
        provider="api",
        base_url="https://tagging.example.test/v1",
        api_key="active-tagging-secret",
        local_base_url="http://127.0.0.1:11434/v1",
        api_base_url="https://tagging.example.test/v1",
        embedding_base_url="https://independent.example.test/v1",
        embedding_provider="local",
        embedding_api_key="independent-secret",
        embedding_model="embed-v1",
        embedding_timeout=30,
        embedding_follow_vision=True,
    )

    profile = embeddings.embedding_profile(cfg)

    assert profile["base_url"] == "https://tagging.example.test/v1"
    assert profile["provider"] == "api"
    assert profile["model"] == "embed-v1"
    assert embeddings.resolve_embedding_api_key(cfg, profile=profile) == "active-tagging-secret"


def test_semantic_float32_blob_cosine_and_incremental_index():
    conn = sqlite3.connect(":memory:")
    semantic.ensure_schema(conn)
    semantic.upsert_embeddings(
        [("a", [1, 0], "ha"), ("b", [0.8, 0.2], "hb"), ("c", [-1, 0], "hc")],
        model="embed-v1", conn=conn,
    )
    raw, dim = conn.execute(
        "SELECT vector,dimension FROM asset_embeddings WHERE asset_id='a'"
    ).fetchone()
    vector = semantic.blob_to_vector(raw, dim)
    assert vector.dtype == np.dtype("float32") and np.allclose(vector, [1, 0])
    assert semantic.cosine_similarity([1, 0], [0, 1]) == pytest.approx(0.0)
    matches = semantic.query_by_vector([1, 0], model="embed-v1", limit=2, conn=conn)
    assert [item["asset_id"] for item in matches] == ["a", "b"]

    calls = {"value": 0}

    def embedder(texts):
        calls["value"] += 1
        return {"ok": True, "degraded": False, "model": "embed-v1", "vectors": [
            np.asarray([len(text), 1], dtype=np.float32) for text in texts
        ]}

    first = semantic.index_texts([{"asset_id": "new", "text": "hello"}], embedder,
                                 model="embed-v1", conn=conn)
    second = semantic.index_texts([{"asset_id": "new", "text": "hello"}], embedder,
                                  model="embed-v1", conn=conn)
    assert first["indexed"] == 1 and second["skipped"] == 1 and calls["value"] == 1


def test_semantic_model_alias_uses_stable_configured_index_name():
    conn = sqlite3.connect(":memory:")
    semantic.ensure_schema(conn)
    calls = {"value": 0}

    def embedder(texts):
        calls["value"] += 1
        return {"ok": True, "degraded": False, "model": "embed-v1-20260719",
                "vectors": [np.asarray([1, len(text)], dtype=np.float32) for text in texts]}

    item = [{"asset_id": "a", "text": "武汉夜景"}]
    first = semantic.index_texts(item, embedder, model="embed-v1", conn=conn)
    second = semantic.index_texts(item, embedder, model="embed-v1", conn=conn)
    assert first["model"] == "embed-v1"
    assert first["response_model"] == "embed-v1-20260719"
    assert second["skipped"] == 1 and calls["value"] == 1
    found = semantic.semantic_search("夜景", embedder, model="embed-v1", conn=conn)
    assert found["matches"][0]["asset_id"] == "a"


def test_dirty_semantic_vectors_are_excluded_until_targeted_reindex():
    conn = sqlite3.connect(":memory:")
    semantic.ensure_schema(conn)
    old_text = "AI 描述：旧描述"
    new_text = "AI 描述：新描述"
    semantic.upsert_embeddings(
        [("a", [1, 0], semantic.text_hash(old_text))], model="embed-v1", conn=conn,
    )
    changed = semantic.mark_dirty_if_text_changed(
        [{"asset_id": "a", "text": new_text}], conn=conn,
    )
    assert changed == 1
    assert semantic.query_by_vector([1, 0], model="embed-v1", conn=conn) == []

    calls = {"value": 0}

    def embedder(texts):
        calls["value"] += 1
        return {"ok": True, "model": "embed-v1", "vectors": [
            np.asarray([1, 0], dtype=np.float32) for _ in texts
        ]}

    rebuilt = semantic.index_texts(
        [{"asset_id": "a", "text": new_text}], embedder, model="embed-v1", conn=conn,
    )
    assert rebuilt["indexed"] == 1 and calls["value"] == 1
    assert semantic.query_by_vector([1, 0], model="embed-v1", conn=conn)[0]["asset_id"] == "a"
    assert conn.execute("SELECT COUNT(*) FROM asset_embedding_dirty").fetchone()[0] == 0


def test_index_response_is_discarded_when_metadata_revision_changes_in_flight():
    conn = sqlite3.connect(":memory:")
    semantic.ensure_schema(conn)
    captured = semantic.revisions(["new"], conn=conn)["new"]

    def embedder(texts):
        # 首次索引尚无向量时也必须留下 revision，阻止旧文本响应变成 clean。
        semantic.mark_dirty(["new"], reason="edited_during_request", conn=conn)
        return {"ok": True, "model": "embed-v1",
                "vectors": [np.asarray([1, 0], dtype=np.float32)]}

    result = semantic.index_texts(
        [{"asset_id": "new", "text": "旧描述", "revision": captured}],
        embedder, model="embed-v1", conn=conn,
    )
    assert result["ok"] is False and "发生变化" in result["error"]
    assert conn.execute("SELECT COUNT(*) FROM asset_embeddings").fetchone()[0] == 0


@pytest.mark.parametrize('status,facts,cached,expected', [
    ('tagged', {}, 'pending', 'tagged'),
    ('failed', {}, 'tagged', 'failed'),
    # "done" belongs to tasks; it is not evidence of successful asset tagging.
    ('done', {}, 'tagged', 'pending'),
    ('tagged', {'tagging_stale': True}, 'tagged', 'stale'),
])
def test_hybrid_facet_status_reads_assets_not_stale_effective_cache(ai_db, status, facts, cached, expected):
    aid = assets.upsert("vol-status", "folder", "clip.mov", "clip.mov", "video", 1, 1)
    assets.set_fields(aid, status=status)
    assets.set_facts(aid, facts)
    db.write(lambda conn: conn.execute(
        "INSERT OR REPLACE INTO asset_effective(asset_id,field,value) VALUES (?,?,?)",
        (aid, "status", cached),
    ))
    facets = search.facet_counts([aid])
    assert facets["status"] == [{"value": expected, "name": expected, "count": 1}]


def test_adaptive_frames_reuse_and_injected_generation(tmp_path):
    assert len(tagging.adaptive_frame_times(20)) == 1
    assert len(tagging.adaptive_frame_times(120)) == 3
    assert len(tagging.adaptive_frame_times(600)) == 4
    assert len(tagging.adaptive_frame_times(4000)) == 5

    src = tmp_path / "clip.mov"
    thumb = tmp_path / "thumb.jpg"
    src.write_bytes(b"video")
    thumb.write_bytes(b"thumb")
    requested: list[float] = []

    def extractor(source: Path, timestamps: list[float], out_dir: Path, asset: dict):
        assert source == src
        requested.extend(timestamps)
        out = []
        for index, ts in enumerate(timestamps):
            path = out_dir / f"frame-{index}.jpg"
            path.write_bytes(b"frame")
            out.append({"path": path, "ts": ts})
        return out

    asset = {"kind": "video", "facts": {"duration": 600, "rep_ts": 300}, "thumb_path": "x.jpg"}
    full = tagging.prepare_ai_frames(asset, src, tmp_path / "generated",
                                     extractor=extractor, thumbnail=thumb)
    assert len(full.samples) == 4 and len(full.frame_ts) == 4 and len(requested) == 3
    assert sum(sample.reused for sample in full.samples) == 1 and not full.degraded

    fallback = tagging.prepare_ai_frames(asset, src, tmp_path / "unused",
                                         extractor=None, thumbnail=thumb)
    assert len(fallback.samples) == 1 and fallback.degraded
    assert "未配置" in (fallback.error or "")


def test_provenance_shape_privacy_and_vision_mock():
    trace = provenance.build_provenance(
        prompt_version="vision:v2", provider="api", model="vision-v1",
        frame_ts=[1, 2, 2], confidence=1.4,
        token={"prompt_tokens": 3, "completion_tokens": 2}, cost=0.01,
    ).to_dict()
    required = {"prompt_version", "provider", "model", "frame_ts", "confidence",
                "token", "cost", "tagged_at"}
    assert required == set(trace) and trace["frame_ts"] == [1.0, 2.0]
    assert trace["confidence"] == 1.0
    assert provenance.privacy_disclosure(
        provider="local", base_url="http://localhost:11434/v1", sends=["frames"]
    )["mode"] == "local"
    assert provenance.privacy_disclosure(
        provider="api", base_url="https://api.example.test/v1", sends=["frames"]
    )["sends"] == ["frames"]

    cfg = SimpleNamespace(model="vision-v1", provider="api", base_url="https://api.example.test/v1")
    result = vision.tag_images([Path("placeholder.jpg")], None, None, cfg, mock=True,
                               frame_ts=[1.25, 8.5])
    assert result["ok"] and result["privacy"]["mode"] == "mock"
    assert required == set(result["provenance"])
    assert result["provenance"]["frame_ts"] == [1.25, 8.5]


def test_vision_openai_response_includes_usage_privacy_and_provenance(tmp_path, monkeypatch):
    monkeypatch.delenv("YEEHX_MOCK", raising=False)
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"jpeg")
    response_body = {
        "model": "vision-actual",
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        "choices": [{"message": {"content": json.dumps({
            "主体": ["建筑"], "描述": "城市建筑", "confidence": 0.8,
        }, ensure_ascii=False)}}],
    }

    def post(url, *, json, headers, timeout):
        assert url == "https://api.example.test/v1/chat/completions"
        assert len(json["messages"][1]["content"]) == 2
        return _Response(200, response_body, text="ok")

    monkeypatch.setattr(vision.requests, "post", post)
    cfg = SimpleNamespace(model="vision-requested", provider="api",
                          base_url="https://api.example.test/v1", api_key="secret",
                          temperature=0.1, timeout=30)
    result = vision.tag_images([image], None, None, cfg, frame_ts=[3.25])
    assert result["ok"] and result["model"] == "vision-actual"
    assert result["usage"]["total_tokens"] == 18
    assert result["privacy"]["mode"] == "cloud" and result["privacy"]["leaves_device"]
    assert result["provenance"]["frame_ts"] == [3.25]
    assert result["provenance"]["model"] == "vision-actual"


def test_retag_reconciles_ai_but_preserves_manual_and_exclusions(ai_db):
    aid = assets.upsert("vol-ai", "folder-ai", "clip.mov", "clip.mov", "video", 1, 1)
    building = tags.get_by_name("建筑")["id"]
    person = tags.get_by_name("人物")["id"]
    sky = tags.get_by_name("天空")["id"]
    aerial = tags.get_by_name("航拍")["id"]
    mountain = tags.get_by_name("山")["id"]

    assets.add_own(aid, building, source="ai")
    assets.add_own(aid, building, source="manual")  # 人工确认必须升级来源
    assets.add_own(aid, person, source="ai")         # 下一轮不再命中，应删除
    assets.add_own(aid, aerial, source="ai")         # 下一轮来源升级为 ai_hit
    assets.exclude(aid, sky)
    assets.add_own(aid, sky, source="ai")             # 自动流程不得撤销排除

    result = tagging._reconcile_ai_tags(aid, {building: "ai_hit", aerial: "ai_hit", sky: "ai"})
    rows = {row["tag_id"]: row["source"] for row in db.connect().execute(
        "SELECT tag_id,source FROM asset_tags WHERE asset_id=?", (aid,)
    ).fetchall()}
    assert rows[building] == "manual"
    assert person not in rows and rows[aerial] == "ai_hit" and sky not in rows
    assert sky in assets.excluded_tag_ids(aid)
    assert result["removed"] == 1 and result["updated"] == 1
    assert result["preserved_manual"] == 1 and result["skipped_excluded"] == 1

    trace = provenance.build_provenance(
        prompt_version="vision:test", provider="local", model="mock-model", frame_ts=[2]
    ).to_dict()
    tagging._apply_ai_result(assets.get(aid), {"主体": ["山"], "_provenance": trace}, {})
    rows = {row["tag_id"]: row["source"] for row in db.connect().execute(
        "SELECT tag_id,source FROM asset_tags WHERE asset_id=?", (aid,)
    ).fetchall()}
    assert rows[building] == "manual" and rows[mountain] == "ai"
    assert aerial not in rows and sky not in rows
    assert assets.get(aid)["facts"]["ai_provenance"]["model"] == "mock-model"


def test_rehome_migrates_optional_project_and_embedding_references(ai_db):
    projects.ensure_schema()
    semantic.ensure_schema()
    old = assets.upsert("vol-move", "folder-old", "old/clip.mov", "clip.mov", "video", 1, 1)
    pid = projects.create("迁移引用")["project_id"]
    projects.add_items(pid, [old])
    semantic.upsert_embeddings([(old, [1, 2], "hash")], model="embed-v1")

    new = assets.rehome(old, volume_id="vol-move", folder_id="folder-new",
                        rel_path="new/clip.mov", name="clip.mov")
    conn = db.connect()
    assert new != old and assets.get(new) is not None and assets.get(old) is None
    assert conn.execute("SELECT asset_id FROM project_items WHERE project_id=?", (pid,)).fetchone()[0] == new
    assert conn.execute("SELECT asset_id FROM asset_embeddings WHERE model='embed-v1'").fetchone()[0] == new
    assert conn.execute(
        "SELECT asset_id FROM asset_embedding_dirty WHERE model='embed-v1'"
    ).fetchone()[0] == new

    assets.delete(new)
    assert conn.execute("SELECT COUNT(*) FROM asset_embeddings WHERE asset_id=?", (new,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM asset_embedding_dirty WHERE asset_id=?", (new,)).fetchone()[0] == 0
    # 项目失效引用是产品语义，删除素材记录后仍应保留。
    assert conn.execute("SELECT asset_id FROM project_items WHERE project_id=?", (pid,)).fetchone()[0] == new
