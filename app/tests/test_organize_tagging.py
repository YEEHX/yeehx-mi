"""“快扫 + 打标”统一流程的任务编排回归。"""
from __future__ import annotations

import pytest

from app import db
from app.core import assets, folders, tags
from app.scan import scanner


@pytest.fixture()
def organize_db(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "organize.sqlite"))
    tags.invalidate_term_cache()
    db.init_db()
    yield
    db.close_local()
    tags.invalidate_term_cache()


def _asset(name: str, *, status: str, thumb: str = "") -> str:
    fid = folders.ensure("vol-organize", "")
    aid = assets.upsert(
        "vol-organize", fid, name, name, "photo", 100, 1.0,
    )
    assets.set_fields(aid, status=status, thumb_path=thumb)
    return aid


def test_tagging_reads_originals_and_only_tags_unfinished_by_default(
        organize_db, monkeypatch):
    missing = _asset("missing.jpg", status="pending")
    ready = _asset("ready.jpg", status="failed", thumb="ready.jpg")
    tagged = _asset("tagged.jpg", status="tagged", thumb="tagged.jpg")
    created = []
    monkeypatch.setattr(scanner.tasks, "create_task", lambda *args, **kwargs: (
        created.append((args, kwargs)) or f"task-{len(created)}"
    ))

    result = scanner.organize_assets([missing, ready, tagged])

    assert result["prepare_count"] == 0
    assert result["analyze_count"] == 2
    assert len(created) == 1
    assert created[0][0][:3] == ("ai", "fine_tag", "打标·生成描述与标签")
    assert created[0][0][3] == [missing, ready]


def test_explicit_retag_uses_current_model_for_existing_results(
        organize_db, monkeypatch):
    ready = _asset("ready-retag.jpg", status="pending", thumb="ready-retag.jpg")
    tagged = _asset("tagged-retag.jpg", status="tagged", thumb="tagged-retag.jpg")
    missing = _asset("missing-retag.jpg", status="tagged")
    created = []
    monkeypatch.setattr(scanner.tasks, "create_task", lambda *args, **kwargs: (
        created.append((args, kwargs)) or f"task-{len(created)}"
    ))

    result = scanner.organize_assets([ready, tagged, missing], reanalyze=True)

    assert result["reanalyze"] is True
    assert result["prepare_count"] == 0
    assert result["analyze_count"] == 3
    assert len(created) == 1
    assert created[0][0][3] == [ready, tagged, missing]
