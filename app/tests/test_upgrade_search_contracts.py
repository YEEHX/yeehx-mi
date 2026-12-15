"""Literal scopes, full-result selection, and explicit vision capability probes."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from starlette.requests import Request

from app import db
from app.ai import capabilities
from app.core import assets, folders, inheritance, search, semantic


@pytest.fixture
def library(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "library.sqlite"))
    db.init_db()
    yield
    db.close_local()


def _asset(rel, index=0):
    fid = folders.ensure("vol", rel)
    aid = assets.upsert("vol", fid, f"{rel}/clip{index}.mov", f"clip{index}.mov", "video", 10, 1)
    inheritance.recompute(aid)
    return aid


def test_literal_folder_scope_is_shared_by_search_and_bulk_operations(library):
    from app.main import _asset_ids_under_folder
    wanted = _asset("A_B%/inner")
    other = _asset("AXBextra/inner")
    scope = {"volume_id": "vol", "rel_path": "A_B%"}
    assert search.ordered_ids("", {}, scope) == [wanted]
    assert _asset_ids_under_folder(scope) == [wanted]
    assert folders.descendants_ids("vol", "A_B%") == [assets.get(wanted)["folder_id"]]
    folders.set_meta(assets.get(wanted)["folder_id"], hidden=1)
    assert search.ordered_ids() == [other]
    semantic.upsert_embeddings([
        {"asset_id": wanted, "vector": np.array([1, 0])},
        {"asset_id": other, "vector": np.array([1, 0])},
    ], model="test")
    assert [row["asset_id"] for row in semantic.query_by_vector([1, 0], model="test")] == [other]


def test_all_results_selection_is_not_limited_to_loaded_page(library):
    from app.main import api_search_selection
    ids = [_asset("clips", index) for index in range(131)]
    assert len(search.search(scope={"volume_id": "vol"}, limit=120)["assets"]) == 120
    selected = api_search_selection({"q": "", "scope": {"volume_id": "vol"}, "media": "video"})
    assert selected["total"] == 131
    assert set(selected["asset_ids"]) == set(ids)
    assert api_search_selection({"q": "", "media": "image"})["total"] == 0


def test_small_vector_scope_does_not_fetch_unrelated_blobs(library):
    first, second = _asset("first"), _asset("second")
    semantic.upsert_embeddings([
        {"asset_id": first, "vector": [1, 0]},
        {"asset_id": second, "vector": [0, 1]},
    ], model="test")
    sql = []
    db.connect().set_trace_callback(sql.append)
    try:
        assert semantic.query_by_vector([1, 0], model="test", asset_ids=[]) == []
        result = semantic.query_by_vector([1, 0], model="test", asset_ids=[first])
    finally:
        db.connect().set_trace_callback(None)
    assert [row["asset_id"] for row in result] == [first]
    selects = [query for query in sql if "SELECT e.asset_id,e.dimension,e.vector" in query]
    assert len(selects) == 1 and "e.asset_id IN (" in selects[0]


def test_health_exposes_client_specific_capabilities(monkeypatch):
    from app import main
    cfg = main.get_cfg()
    monkeypatch.setattr(cfg, "lan_write_access", False)
    request = Request({"type": "http", "client": ("192.168.1.9", 50), "headers": []})
    assert main.health(request)["capabilities"] == {
        "local": False, "can_write": False, "can_rate": False,
        "can_settings": False, "can_export": False,
    }
    monkeypatch.setattr(cfg, "lan_write_access", True)
    assert main.health(request)["capabilities"]["can_rate"] is True
    assert main.health()["capabilities"]["can_settings"] is True


def test_capability_probe_checks_images_and_json_without_library_media(monkeypatch):
    monkeypatch.delenv("YEEHX_MOCK", raising=False)
    calls = []
    def post(_url, *, json, **_kwargs):
        calls.append(json)
        count = len(json["messages"][0]["content"]) - 1
        raw = '{"colors":[["red","blue"]' + (',["green","yellow"]' if count == 2 else '') + ']}'
        return SimpleNamespace(status_code=200, json=lambda: {
            "choices": [{"message": {"content": raw}}]}, text=raw)
    monkeypatch.setattr(capabilities.requests, "post", post)
    cfg = SimpleNamespace(model="vision", base_url="https://example.invalid", api_key="secret", timeout=20)
    result = capabilities.test(cfg)
    assert result["ok"] and result["single_image"] and result["multi_image"]
    assert result["sends_library_media"] is False and len(calls) == 2
    assert all(item["image_url"]["url"].startswith("data:image/png;base64,")
               for call in calls for item in call["messages"][0]["content"][1:])


def test_model_capability_auth_failure_is_not_retried_or_echoed(monkeypatch):
    monkeypatch.delenv("YEEHX_MOCK", raising=False)
    calls = []
    def post(*_args, **_kwargs):
        calls.append(1)
        return SimpleNamespace(status_code=401, text="invalid_api_key secret-value")
    monkeypatch.setattr(capabilities.requests, "post", post)
    cfg = SimpleNamespace(model="vision", base_url="https://example.invalid", api_key="secret-value", timeout=20)
    result = capabilities.test(cfg)
    assert not result["ok"] and len(calls) == 1
    assert "secret-value" not in result["error"]
    assert capabilities.permanent_model_error(result["error"])
