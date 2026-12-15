"""Final Cut 素材池导出：路径引用、关键词、备注与星级元数据。"""
from __future__ import annotations

import xml.etree.ElementTree as ET

from app.export import exporter
from app.routers.projects import _export_options


def _row(path: str, *, score: int = 5) -> dict:
    return {
        "asset_id": "asset-001",
        "name": '长江 & "日落".mov',
        "path": path,
        "duration": 12.5,
        "tags": ["武汉", "航拍", "暖色"],
        "by_category": {"地点": ["武汉"], "拍法": ["航拍"], "氛围": ["暖色 & 金色"]},
        "desc": "夕阳下的长江航拍 & 货轮经过。",
        "note": "人工确认：可用 <开场>",
        "project_note": "只考虑 12–18 秒",
        "score": score,
    }


def test_export_package_exposes_project_entrypoint():
    """项目路由通过 ``from app import export`` 调用，包入口漏导出会在真机直接 500。"""
    from app import export as export_package

    assert export_package.start_project_export is exporter.start_project_export


def test_project_export_route_reaches_public_entrypoint(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.main import app

    seen = {}

    def fake_start(etype, project_id, target, options):
        seen.update(etype=etype, project_id=project_id, target=target, options=options)
        return {"ok": True, "count": 3, "skipped": 0}

    monkeypatch.setattr("app.routers.projects.export.start_project_export", fake_start)
    with TestClient(app) as client:
        response = client.post("/api/projects/prj-route/export", json={
            "type": "manifest", "target": str(tmp_path),
            "options": {"format": "fcpxml", "favorite_5star": True},
        })

    assert response.status_code == 200
    assert response.json()["count"] == 3
    assert seen["etype"] == "manifest" and seen["project_id"] == "prj-route"
    assert seen["options"] == {"format": "fcpxml", "conflict": "rename",
                               "favorite_5star": True}


def test_fcpxml_creates_event_only_with_original_media_reference(tmp_path):
    # 文件甚至不需要存在：生成器只写 file:// 引用，不读取、更不会复制源媒体。
    source = tmp_path / "原素材 & 不复制.mov"
    xml = exporter._fcpxml(
        [_row(str(source))], event_name='长江 & "颜色"', favorite_5star=True,
    )
    root = ET.fromstring(xml)

    assert root.attrib["version"] == "1.9"
    copy_option = root.find("./import-options/option")
    assert copy_option is not None
    assert copy_option.attrib == {"key": "copy assets", "value": "0"}
    assert root.find(".//event").attrib["name"] == '长江 & "颜色"'
    assert root.find(".//project") is None  # 只建 Event 素材池，不在觅影里造时间线。
    assert root.find(".//asset").get("src") is None  # FCPXML 1.9 URL 应位于 media-rep。
    media_rep = root.find(".//asset/media-rep")
    assert media_rep is not None
    assert media_rep.attrib["kind"] == "original-media"
    assert media_rep.attrib["src"].startswith("file://")
    assert "%E5%8E%9F%E7%B4%A0%E6%9D%90" in media_rep.attrib["src"]
    assert not source.exists()


def test_fcpxml_maps_effective_tags_notes_and_rating(tmp_path):
    root = ET.fromstring(exporter._fcpxml(
        [_row(str(tmp_path / "clip.mov"))], event_name="带元数据", favorite_5star=True,
    ))
    clip = root.find(".//asset-clip")
    assert clip is not None
    assert clip.attrib["duration"] == "31250/2500s"

    keywords = clip.findall("keyword")
    assert [x.attrib["value"] for x in keywords] == ["地点·武汉", "拍法·航拍", "氛围·暖色 & 金色"]
    assert all(x.attrib["start"] == "0s" for x in keywords)
    assert all(x.attrib["duration"] == clip.attrib["duration"] for x in keywords)

    note = clip.findtext("note") or ""
    assert "AI 描述：夕阳下的长江航拍 & 货轮经过。" in note
    assert "素材备注：人工确认：可用 <开场>" in note
    assert "项目内素材备注：只考虑 12–18 秒" in note
    assert "觅影星级：★★★★★（5/5）" in note

    rating = clip.find("rating")
    assert rating is not None and rating.attrib["value"] == "favorite"
    assert rating.attrib["duration"] == clip.attrib["duration"]
    metadata = {x.attrib["key"]: x.attrib["value"] for x in clip.findall("metadata/md")}
    assert metadata["com.yeehx.miying.asset-id"] == "asset-001"
    assert metadata["com.yeehx.miying.rating"] == "5/5"
    assert all(x.attrib["editable"] == "1" for x in clip.findall("metadata/md"))


def test_fcpxml_favorite_is_opt_in_and_old_call_stays_compatible(tmp_path):
    root = ET.fromstring(exporter._fcpxml([_row(str(tmp_path / "clip.mov"))]))
    assert root.find(".//event").attrib["name"] == "觅影导出"
    assert root.find(".//rating") is None
    assert root.find(".//metadata/md[@key='com.yeehx.miying.rating']").attrib["value"] == "5/5"


def test_start_project_export_passes_virtual_scope_and_metadata(monkeypatch, tmp_path):
    captured = {}

    monkeypatch.setattr("app.core.projects.export_context", lambda project_id, favorite_5star=False: {
        "project_id": project_id,
        "project_name": "测试项目",
        "project_note": "项目说明",
        "asset_ids": ["a2", "a1"],
        "project_item_notes": {"a1": "片头"},
        "favorite_5star": favorite_5star,
        "stale_asset_ids": ["gone"],
    })
    paths = {aid: tmp_path / f"{aid}.mov" for aid in ("a1", "a2")}
    for path in paths.values():
        path.write_bytes(b"source")
    monkeypatch.setattr(exporter.assets_mod, "get_many", lambda ids: [
        {"asset_id": aid, "volume_id": "v", "rel_path": paths[aid].name} for aid in ids
    ])
    monkeypatch.setattr(exporter.volumes, "abspath", lambda asset: paths[asset["asset_id"]])

    def fake_start(etype, asset_ids, target, options):
        captured.update(etype=etype, asset_ids=asset_ids, target=target, options=options)
        return {"ok": True, "count": len(asset_ids)}

    monkeypatch.setattr(exporter, "start_export", fake_start)
    result = exporter.start_project_export(
        "manifest", "prj1", str(tmp_path), {"format": "fcpxml", "favorite_5star": True},
    )

    assert captured["asset_ids"] == ["a2", "a1"]
    assert captured["options"]["project_name"] == "测试项目"
    assert captured["options"]["project_item_notes"] == {"a1": "片头"}
    assert captured["options"]["favorite_5star"] is True
    assert captured["options"]["conflict"] == "rename"
    assert result["stale_asset_ids"] == ["gone"]


def test_fcpxml_filters_forbidden_xml_chars_and_includes_project_summary(tmp_path):
    row = _row(str(tmp_path / "clip.mov"))
    row["project_note_global"] = "主项目\x01说明"
    root = ET.fromstring(exporter._fcpxml([row]))
    note = root.findtext(".//asset-clip/note") or ""
    assert "项目说明：主项目�说明" in note


def test_project_export_options_cannot_enable_overwrite_or_transcode():
    image = _export_options("image", {"conflict": "overwrite", "max_px": 99999})
    original = _export_options("original", {"conflict": "overwrite", "burn_lut": True})
    assert image == {"image_preset": "jpg4k", "max_px": 3840, "conflict": "rename"}
    assert original == {"burn_lut": False, "conflict": "rename"}


def test_manifest_rename_conflict_never_overwrites_existing(monkeypatch, tmp_path):
    class FixedDateTime:
        @classmethod
        def now(cls):
            return cls()

        def strftime(self, _format):
            return "20260719_123456"

    monkeypatch.setattr(exporter, "datetime", FixedDateTime)
    monkeypatch.setattr(exporter.assets_mod, "get_many", lambda _ids: [{}])
    monkeypatch.setattr(exporter, "_row_for", lambda _asset: _row(str(tmp_path / "clip.mov")))
    monkeypatch.setattr(exporter, "_log", lambda *_args, **_kwargs: None)
    existing = tmp_path / "清单_20260719_123456.fcpxml"
    existing.write_text("sentinel", encoding="utf-8")

    exporter._write_manifest("ex", ["a"], tmp_path, {"format": "fcpxml", "conflict": "rename"})
    exporter._write_manifest("ex", ["a"], tmp_path, {"format": "fcpxml", "conflict": "rename"})

    assert existing.read_text(encoding="utf-8") == "sentinel"
    assert (tmp_path / "清单_20260719_123456_1.fcpxml").is_file()
    assert (tmp_path / "清单_20260719_123456_2.fcpxml").is_file()
