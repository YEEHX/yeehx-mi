"""搜索多词 AND 语义回归（修复：整句和标签名双向包含导致「黄鹤楼 航拍」把所有航拍并进来）。
语义：每个词各自求命中集（FTS 文本 ∪ 标签/别名），词与词之间取交集。"""
import cv2
from app.media.frames import imwrite_u
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import search as search_mod


@pytest.fixture(scope="module")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def two_assets(client, tmp_path_factory):
    d = tmp_path_factory.mktemp("搜索AND盘")
    for name in ("鹤A.jpg", "武B.jpg"):
        img = np.full((240, 320, 3), 90, np.uint8)
        cv2.putText(img, name[:1], (40, 120), cv2.FONT_HERSHEY_SIMPLEX, 2, (255, 255, 255), 3)
        assert imwrite_u(str(d / name), img)
    assets = client.get("/api/fs", params={"dir": str(d)}).json()["assets"]
    assert len(assets) == 2
    a = next(x["asset_id"] for x in assets if x["name"].startswith("鹤"))
    b = next(x["asset_id"] for x in assets if x["name"].startswith("武"))
    r = client.post(f"/api/asset/{a}/tags", json={"names": "青鹤阁,航拍"})
    assert r.status_code == 200
    r = client.post(f"/api/asset/{b}/tags", json={"names": "紫霄峰,航拍"})
    assert r.status_code == 200
    return a, b


def _hit_ids(client, q):
    res = client.post("/api/search", json={"q": q, "limit": 500, "with_facets": False}).json()
    return {x["asset_id"] for x in res["assets"]}


def test_and_across_terms(client, two_assets):
    a, b = two_assets
    ids = _hit_ids(client, "青鹤阁 航拍")
    assert a in ids and b not in ids, "多词必须同时命中：另一词的素材不该混进「青鹤阁 航拍」"
    ids = _hit_ids(client, "紫霄峰 航拍")
    assert b in ids and a not in ids
    ids = _hit_ids(client, "航拍")
    assert {a, b} <= ids, "单词仍是宽命中"


def test_term_union_within_fields(client, two_assets):
    """词内跨字段并集：B 的文本里有青鹤阁（备注/文件名层），标签里有航拍 → 「黄鹤楼 航拍」应命中 B。"""
    a, b = two_assets
    conn = db.connect()
    db.fts_set(conn, b, "武B 画面很像青鹤阁的角度")
    conn.commit()
    ids = _hit_ids(client, "青鹤阁 航拍")
    assert {a, b} <= ids


def test_complete_query_does_not_expand_to_a_short_tag(client, two_assets):
    """“紫霄峰”不能因为库里存在单字标签“峰”，就把所有“峰”素材并进来。"""
    a, b = two_assets
    r = client.post(f"/api/asset/{a}/tags", json={"names": "青鹤阁,航拍,峰"})
    assert r.status_code == 200
    ids = _hit_ids(client, "紫霄峰")
    assert b in ids
    assert a not in ids


def test_exact_tag_ranks_before_an_index_text_hit(client, two_assets):
    """同样命中时，完整标签应排在一般索引文本之前，并把原因返回给界面。"""
    a, b = two_assets
    res = client.post(
        "/api/search",
        json={"q": "青鹤阁", "limit": 500, "with_facets": False},
    ).json()
    relevant = [x for x in res["assets"] if x["asset_id"] in {a, b}]
    assert relevant[0]["asset_id"] == a
    assert relevant[0]["match_reason"] == "标签：青鹤阁"
    assert relevant[0]["relevance"] > relevant[1]["relevance"]


def test_no_token_query_returns_empty(client, two_assets):
    ids = _hit_ids(client, "！！？")
    assert ids == set()


def test_search_and_ai_search_share_the_image_video_filter(client, two_assets, monkeypatch):
    a, b = two_assets
    conn = db.connect()
    old = {
        row["asset_id"]: row["kind"]
        for row in conn.execute(
            "SELECT asset_id,kind FROM assets WHERE asset_id IN (?,?)", (a, b)
        ).fetchall()
    }
    conn.execute("UPDATE assets SET kind='photo' WHERE asset_id=?", (a,))
    conn.execute("UPDATE assets SET kind='video' WHERE asset_id=?", (b,))
    conn.commit()
    monkeypatch.setattr(
        "app.ai.vision.parse_command",
        lambda *_args, **_kwargs: {
            "ok": True,
            "json": {"tags": [], "keywords": "航拍", "note": ""},
            "model": "mock-search",
        },
    )
    try:
        images = client.post(
            "/api/search",
            json={"q": "航拍", "media": "image", "limit": 500, "with_facets": False},
        )
        videos = client.post(
            "/api/search",
            json={"q": "航拍", "media": "video", "limit": 500, "with_facets": False},
        )
        ai_videos = client.post(
            "/api/ai_search",
            json={"q": "带航拍的片段", "media": "video", "limit": 500},
        )
        assert {x["asset_id"] for x in images.json()["assets"]} >= {a}
        assert b not in {x["asset_id"] for x in images.json()["assets"]}
        assert {x["asset_id"] for x in videos.json()["assets"]} >= {b}
        assert a not in {x["asset_id"] for x in videos.json()["assets"]}
        assert b in {x["asset_id"] for x in ai_videos.json()["assets"]}
        assert a not in {x["asset_id"] for x in ai_videos.json()["assets"]}
        assert client.post("/api/search", json={"media": "audio"}).status_code == 400
    finally:
        conn = db.connect()
        for aid, kind in old.items():
            conn.execute("UPDATE assets SET kind=? WHERE asset_id=?", (kind, aid))
        conn.commit()


def test_filtered_search_plan_starts_from_query_hits(client, two_assets):
    """FTS 已缩小范围后不能再从整张 assets 扫起，大库会因此卡几十秒。"""
    conn, from_sql, where_sql, args, _ = search_mod._candidate_query("航拍", {}, None)
    plan = " | ".join(
        str(row["detail"])
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) " + from_sql + where_sql, args
        ).fetchall()
    )
    assert "SCAN qi" in plan
    assert "SEARCH a USING INDEX" in plan
    assert "idx_folders_hidden_path" in plan


def test_hidden_parent_is_a_search_and_agent_visibility_boundary(client, tmp_path):
    parent = tmp_path / "不让智能体看到"
    child = parent / "下级素材"
    child.mkdir(parents=True)
    path = child / "隐藏边界唯一素材.jpg"
    assert imwrite_u(str(path), np.full((120, 180, 3), 128, np.uint8))

    listed = client.get("/api/fs", params={"dir": str(child)}).json()["assets"]
    aid = next(x["asset_id"] for x in listed if x["name"] == path.name)
    assert aid in _hit_ids(client, "隐藏边界唯一素材")

    hidden = client.post("/api/path/hide", json={"path": str(parent)})
    assert hidden.status_code == 200
    assert aid not in _hit_ids(client, "隐藏边界唯一素材")
    assert client.get(f"/api/asset/{aid}").json()["hidden"] is True
    blocked = client.get("/api/fs", params={"dir": str(parent)})
    assert blocked.status_code == 404
    assert "已在觅影中隐藏" in blocked.json()["detail"]

    restored = client.post(f"/api/hidden/{hidden.json()['folder_id']}/restore")
    assert restored.status_code == 200
    assert aid in _hit_ids(client, "隐藏边界唯一素材")
