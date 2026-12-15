from __future__ import annotations

import xml.etree.ElementTree as ET
from fractions import Fraction
import pytest

from app import db
from app.core import assets, clips, folders, projects, volumes


@pytest.fixture
def media(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "clips.sqlite"))
    db.init_db()
    fid = folders.ensure("v", "shots")
    path = tmp_path / "one.mov"; path.write_bytes(b"original")
    stat = path.stat()
    aid = assets.upsert("v", fid, "shots/one.mov", "one.mov", "video", stat.st_size, stat.st_mtime,
                        content_id="sample", facts={"duration": 60, "source_mtime_ns": stat.st_mtime_ns})
    monkeypatch.setattr(volumes, "abspath", lambda _a: path)
    from app.media import frames
    monkeypatch.setattr(frames, "video_info", lambda _p: {"duration": 60, "fps": 25, "timecode": "", "width": 1920, "height": 1080})
    yield aid, fid, path
    db.close_local()


def test_multiple_ranges_search_and_undo_preserve_original(media):
    aid, _fid, path = media
    first = clips.save(aid, title="开场", start=1.25, end=5.75, note="雨夜的桥")
    second = clips.save(aid, title="收尾", start=40, end=45)
    assert len(clips.listing(asset_id=aid)) == 2
    assert [row["clip_id"] for row in clips.listing(query="雨夜")] == [first["clip_id"]]
    clips.remove(first["clip_id"])
    assert [row["clip_id"] for row in clips.listing()] == [second["clip_id"]]
    clips.remove(first["clip_id"], undo=True)
    assert len(clips.listing()) == 2
    assert path.read_bytes() == b"original"


@pytest.mark.parametrize("start,end", [(-1, 2), (2, 2), (5, 3), (0, 61), (float('nan'), 1)])
def test_range_validation(media, start, end):
    with pytest.raises(ValueError):
        clips.save(media[0], title="bad", start=start, end=end)


def test_clip_export_has_explicit_in_out_and_rejects_stale_source(media):
    aid, fid, path = media
    clips.save(aid, title="片段 & 引用", start=1.2, end=5.2, note="用途")
    xml = ET.fromstring(clips.fcpxml(clips.listing(asset_id=aid)))
    node = xml.find("./library/event/clip")
    assert Fraction(node.attrib["start"][:-1]) == Fraction(6, 5)
    assert Fraction(node.attrib["duration"][:-1]) == 4
    assert xml.find("./resources/asset/media-rep").attrib["src"] == path.as_uri()
    assert xml.find(".//sequence") is None
    assets.upsert("v", fid, "shots/one.mov", "one.mov", "video", 200, 2,
                  content_id="changed", facts={"duration": 60})
    assert clips.listing()[0]["stale"]
    with pytest.raises(ValueError, match="原文件已变化"):
        clips.fcpxml(clips.listing())


def test_hidden_clip_not_returned_or_changed(media):
    aid, fid, _path = media
    row = clips.save(aid, title="private", start=1, end=2)
    folders.set_meta(fid, hidden=1)
    assert clips.listing() == []
    with pytest.raises(ValueError):
        clips.remove(row["clip_id"])


def test_clip_survives_rehome_and_keeps_project(media):
    aid, _fid, _path = media
    project = projects.create_project("剪辑")
    row = clips.save(aid, title="选段", start=1, end=2, project_id=project["project_id"])
    fid = folders.ensure("v", "moved")
    new = assets.rehome(aid, volume_id="v", folder_id=fid, rel_path="moved/one.mov", name="one.mov")
    found = clips.listing(project_id=project["project_id"])
    assert found[0]["clip_id"] == row["clip_id"] and found[0]["asset_id"] == new
    assert found[0]["stale"] is False


def test_export_adds_source_timecode_and_snaps_to_actual_frame_rate(media, monkeypatch):
    from app.media import frames
    monkeypatch.setattr(frames, "video_info", lambda _p: {"duration": 60, "fps": 25, "timecode": "01:00:00:10"})
    clips.save(media[0], title="source timecode", start=1.21, end=5.19)
    root = ET.fromstring(clips.fcpxml(clips.listing()))
    asset = root.find("./resources/asset")
    clip = root.find("./library/event/clip")
    assert Fraction(asset.get("start")[:-1]) == Fraction(90010, 25)
    assert Fraction(clip.get("start")[:-1]) == Fraction(90040, 25)
    assert Fraction(clip.get("duration")[:-1]) == 4
    assert root.find("./resources/format").get("frameDuration") == "1/25s"
    assert media[2].read_bytes() == b"original"


def test_drop_frame_and_fractional_frame_rate_are_exact(media, monkeypatch):
    from app.media import frames
    rate = Fraction(30000, 1001)
    monkeypatch.setattr(frames, "video_info", lambda _p: {"duration": 60, "fps": 29.97, "timecode": "01:00:00;00"})
    clips.save(media[0], title="DF", start=0, end=1.001)
    root = ET.fromstring(clips.fcpxml(clips.listing()))
    node = root.find("./library/event/clip")
    assert Fraction(node.get("start")[:-1]) == Fraction(107892, 1) / rate
    assert Fraction(node.get("duration")[:-1]) == Fraction(1001, 1000)
    assert node.get("tcFormat") == "DF"
    assert root.find("./resources/format").get("frameDuration") == "1001/30000s"


def test_old_listing_cannot_bypass_new_source_version_or_deleted_clip(media):
    aid, fid, path = media
    saved = clips.save(aid, title="old snapshot", start=1, end=2)
    rows = clips.listing()
    clips.remove(saved["clip_id"])
    with pytest.raises(ValueError, match="移除"):
        clips.fcpxml(rows)
    clips.remove(saved["clip_id"], undo=True)
    assets.upsert("v", fid, "shots/one.mov", "one.mov", "video", 200, 2, content_id="changed")
    with pytest.raises(ValueError, match="原文件已变化"):
        clips.fcpxml(rows)


def test_export_detects_external_replacement_before_rescan(media):
    clips.save(media[0], title="external replacement", start=1, end=2)
    media[2].write_bytes(b"different source content")
    assert not clips.listing()[0]["stale"]  # SQL cache has not been rescanned yet.
    with pytest.raises(ValueError, match="尚未重新扫描"):
        clips.fcpxml(clips.listing())


def test_unknown_fps_refuses_xml_but_keeps_json_selection(media, monkeypatch):
    from app.media import frames
    clips.save(media[0], title="unknown fps", start=1, end=2)
    monkeypatch.setattr(frames, "video_info", lambda _p: {"duration": 60})
    with pytest.raises(ValueError, match="帧率"):
        clips.fcpxml(clips.listing())
    assert clips.listing()[0]["title"] == "unknown fps"


def test_digest_backfill_does_not_make_unchanged_clip_stale(media):
    clips.save(media[0], title="stable", start=1, end=2)
    assets.set_fields(media[0], content_id="completed-background-digest")
    assert clips.listing()[0]["stale"] is False


def test_deleted_project_does_not_leave_a_queryable_project_scope(media):
    project = projects.create_project("temporary")
    clips.save(media[0], title="retained selection", start=1, end=2, project_id=project["project_id"])
    projects.delete(project["project_id"])
    assert clips.listing(project_id=project["project_id"]) == []
    row = clips.listing()[0]
    assert row["project_id"] is None and row["project_missing"]


def test_editing_removed_clip_requires_explicit_undo(media):
    row = clips.save(media[0], title="removed", start=1, end=2)
    clips.remove(row["clip_id"])
    with pytest.raises(ValueError):
        clips.save(media[0], clip_id=row["clip_id"], title="hidden resurrection", start=1, end=2)


def test_hide_during_probe_blocks_export(media, monkeypatch):
    from app.media import frames
    clips.save(media[0], title="hidden during probe", start=1, end=2)
    def probe(_path):
        folders.set_meta(media[1], hidden=1)
        return {"duration": 60, "fps": 25, "timecode": ""}
    monkeypatch.setattr(frames, "video_info", probe)
    with pytest.raises(ValueError, match="隐藏"):
        clips.fcpxml(clips.listing())


def test_project_change_after_listing_requires_refresh(media):
    first = projects.create_project("first")
    second = projects.create_project("second")
    row = clips.save(media[0], title="selection", start=1, end=2, project_id=first["project_id"])
    selected = clips.listing(project_id=first["project_id"])
    clips.save(media[0], clip_id=row["clip_id"], title="selection", start=1, end=2, project_id=second["project_id"])
    with pytest.raises(ValueError, match="项目已变化"):
        clips.fcpxml(selected)


def test_control_characters_in_manual_notes_do_not_break_xml(media):
    clips.save(media[0], title="usable\x00 title", note="manual\x01 note", start=1, end=2)
    root = ET.fromstring(clips.fcpxml(clips.listing()))
    assert root.find("./library/event/clip").get("name") == "usable� title"


def test_real_ffmpeg_timecode_probe_and_export_preserve_source(tmp_path, monkeypatch):
    import hashlib
    import subprocess
    from app.media import frames
    path = tmp_path / "timecoded.mov"
    subprocess.run([frames.ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=32x32:r=25:d=2", "-c:v", "mpeg4",
                    "-timecode", "01:00:00:10", str(path)], check=True, capture_output=True, timeout=30)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    stat = path.stat()
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "real-probe.sqlite"))
    db.init_db()
    try:
        fid = folders.ensure("v", "synthetic")
        aid = assets.upsert("v", fid, "synthetic/timecoded.mov", "timecoded.mov", "video", stat.st_size,
                            stat.st_mtime, facts={"duration": 2, "source_mtime_ns": stat.st_mtime_ns})
        monkeypatch.setattr(volumes, "abspath", lambda _a: path)
        assert frames.video_info(path)["timecode"] == "01:00:00:10"
        clips.save(aid, title="真实探测验证", start=0.24, end=1.24)
        xml = clips.fcpxml(clips.listing())
        root = ET.fromstring(xml)
        assert root.get("version") == "1.10"
        node = root.find("./library/event/clip")
        assert Fraction(node.get("start")[:-1]) == Fraction(90016, 25)
        assert Fraction(node.get("duration")[:-1]) == 1
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before
        (tmp_path / "clip-timing.fcpxml").write_text(xml)
    finally:
        db.close_local()
