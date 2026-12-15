"""创作项目篮核心：虚拟引用、CRUD、排序和备注。"""
from __future__ import annotations

import hashlib

import pytest

from app import db
from app.core import assets, projects


@pytest.fixture()
def project_db(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "projects.sqlite"))
    db.init_db()
    projects.ensure_schema()
    projects.ensure_schema()  # migration 必须幂等
    yield
    db.close_local()


def _assets() -> tuple[str, str, str]:
    ids = []
    for i in range(3):
        ids.append(assets.upsert(
            "vol-test", "folder-test", f"素材/clip-{i}.mov", f"clip-{i}.mov",
            "video", 100 + i, 1000 + i, facts={"duration": 10 + i},
        ))
    return tuple(ids)


def test_project_crud_and_unique_name(project_db):
    made = projects.create_project("  长江   的颜色  ", "第一版")
    assert made["name"] == "长江 的颜色"
    assert made["note"] == "第一版"
    assert made["item_count"] == 0

    with pytest.raises(projects.InvalidProject):
        projects.create_project("长江 的颜色")

    changed = projects.update_project(made["project_id"], name="长江夜色", note="第二版")
    assert changed["name"] == "长江夜色"
    assert changed["note"] == "第二版"
    assert projects.list_projects()[0]["project_id"] == made["project_id"]

    assert projects.delete_project(made["project_id"]) is True
    assert projects.get_project(made["project_id"]) is None
    assert projects.delete_project(made["project_id"]) is False


def test_project_items_add_note_reorder_and_remove(project_db):
    a1, a2, a3 = _assets()
    pid = projects.create("选片")["project_id"]

    result = projects.add_items(pid, [a1, a2, a1, "missing"], notes={a2: "适合片头"})
    assert result["added"] == [a1, a2]
    assert result["missing"] == ["missing"]
    assert result["item_count"] == 2
    assert "items" not in result
    current = projects.list_items(pid)
    assert [x["asset_id"] for x in current] == [a1, a2]
    assert current[1]["project_note"] == "适合片头"

    again = projects.add_items(pid, [a2, a3])
    assert again["existing"] == [a2]
    assert again["added"] == [a3]

    item = projects.update_item(pid, a1, note="只考虑 12–18 秒")
    assert item["project_note"] == "只考虑 12–18 秒"
    reordered = projects.reorder_items(pid, [a3, a1, a2])
    assert reordered == {"ok": True, "count": 3}
    reordered_items = projects.list_items(pid)
    assert [x["asset_id"] for x in reordered_items] == [a3, a1, a2]
    assert [x["ord"] for x in reordered_items] == [0, 1, 2]
    assert [x["asset_id"] for x in projects.list_items(pid, limit=1, offset=1)] == [a1]

    with pytest.raises(projects.InvalidProject):
        projects.reorder(pid, [a1, a2])

    assert projects.remove_items(pid, [a1, "missing"]) == 1
    remaining = projects.list_items(pid)
    assert [x["asset_id"] for x in remaining] == [a3, a2]
    assert [x["ord"] for x in remaining] == [0, 1]


def test_project_writes_do_not_hydrate_the_whole_basket(project_db, monkeypatch):
    a1, a2, a3 = _assets()
    pid = projects.create("大项目写响应")['project_id']
    first = projects.add_items(pid, [a1, a2])
    assert first["item_count"] == 2 and "items" not in first

    def full_read_forbidden(*_args, **_kwargs):
        raise AssertionError("写接口不应读取并返回完整项目篮")

    monkeypatch.setattr(projects, "list_items", full_read_forbidden)
    added = projects.add_items(pid, [a3])
    assert added == {"added": [a3], "existing": [], "missing": [], "item_count": 3}
    updated = projects.update_item(pid, a1, note="单条返回")
    assert updated["asset_id"] == a1 and updated["project_note"] == "单条返回"
    assert projects.reorder(pid, [a3, a2, a1]) == {"ok": True, "count": 3}


def test_project_is_virtual_reference_and_delete_keeps_source(project_db, tmp_path):
    source = tmp_path / "不能动的原素材.mov"
    source.write_bytes(b"original-media-content")
    before = (hashlib.sha256(source.read_bytes()).hexdigest(), source.stat().st_mtime_ns)
    aid = assets.upsert(
        "vol-source", "folder-source", source.name, source.name,
        "video", source.stat().st_size, source.stat().st_mtime,
    )
    pid = projects.create("不复制项目")["project_id"]

    projects.add_items(pid, [aid])
    projects.update_item(pid, aid, note="只存数据库引用")
    projects.delete(pid)

    after = (hashlib.sha256(source.read_bytes()).hexdigest(), source.stat().st_mtime_ns)
    assert after == before
    assert assets.get(aid) is not None


def test_export_context_preserves_order_notes_and_reports_stale(project_db):
    a1, a2, _ = _assets()
    pid = projects.create("Final Cut 选片", "只导入素材池")["project_id"]
    projects.add_items(pid, [a1, a2], notes={a1: "开场"})
    projects.reorder(pid, [a2, a1])
    assets.delete(a2)  # 原记录消失时，项目篮应显式报告失效引用而不是偷偷丢失。

    context = projects.export_context(pid, favorite_5star=True)
    assert context["project_name"] == "Final Cut 选片"
    assert context["project_note"] == "只导入素材池"
    assert context["asset_ids"] == [a1]
    assert context["stale_asset_ids"] == [a2]
    assert context["project_item_notes"] == {a1: "开场"}
    assert context["favorite_5star"] is True


def test_project_home_uses_existing_valid_preview_without_original_reads(project_db, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PIL import Image
    from app.core import clips, volumes, folders
    from app.media import saved_previews, frames
    a1, a2, a3 = _assets()
    thumbs = tmp_path / 'saved'; thumbs.mkdir()
    (thumbs / 'bad.jpg').write_bytes(b'broken JPEG')
    Image.new('RGB', (48, 32), 'gold').save(thumbs / 'whole.jpg')
    Image.new('RGB', (48, 32), 'navy').save(thumbs / 'clip.jpg')
    monkeypatch.setattr(saved_previews, 'get_cfg', lambda: SimpleNamespace(thumbs_dir=thumbs))
    def source_forbidden(*args, **kwargs):
        pytest.fail('Project preview must never inspect/decode the original')
    monkeypatch.setattr(volumes, 'abspath', source_forbidden)
    monkeypatch.setattr(frames, 'video_info', source_forbidden)
    db.write(lambda conn: conn.executemany('UPDATE assets SET thumb_path=? WHERE asset_id=?',
        [('bad.jpg', a1), ('whole.jpg', a2), ('clip.jpg', a3)]))
    whole = projects.create('整素材项目')['project_id']
    clip = projects.create('仅片段项目')['project_id']
    empty = projects.create('空项目')['project_id']
    projects.add_items(whole, [a1, a2])
    clips.save(a3, title='一段', start=1, end=3, project_id=clip)
    before = {p.name: p.read_bytes() for p in thumbs.iterdir()}
    statements = []
    db.connect().set_trace_callback(statements.append)
    try:
        rows = {p['project_id']: p for p in projects.list_projects()}
    finally:
        db.connect().set_trace_callback(None)
    assert rows[whole]['preview_asset_id'] == a2
    assert rows[whole]['saved_preview_url'].startswith('/thumbs/whole.jpg?v=')
    assert rows[clip]['preview_asset_id'] == a3
    assert rows[clip]['saved_preview_url'].startswith('/thumbs/clip.jpg?v=')
    assert rows[empty]['saved_preview_url'] == ''
    assert rows[empty]['preview_state'] == 'missing'
    assert len([q for q in statements if q.lstrip().upper().startswith(('SELECT', 'WITH'))]) == 2
    assert {p.name: p.read_bytes() for p in thumbs.iterdir()} == before
    # Hidden sources cannot lend a surviving image to the project homepage.
    fid = folders.ensure('vol-test', '素材')
    db.write(lambda conn: conn.execute('UPDATE folders SET hidden=1 WHERE folder_id=?', (fid,)))
    assert all(not p['saved_preview_url'] for p in projects.list_projects())
