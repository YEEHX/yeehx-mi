from __future__ import annotations

import uuid

from app import db
from app.core import candidates, tags
from app.tasks import manager


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def test_create_task_deduplicates_total_and_items():
    db.init_db()
    task_id = manager.create_task(
        "text", _unique("dedupe-kind"), "去重进度测试", ["a", "a", "b", "b"],
    )
    row = db.connect().execute(
        "SELECT total,status FROM tasks WHERE task_id=?", (task_id,),
    ).fetchone()
    item_count = db.connect().execute(
        "SELECT COUNT(*) FROM task_items WHERE task_id=?", (task_id,),
    ).fetchone()[0]
    assert tuple(row) == (2, "pending")
    assert item_count == 2


def test_task_progress_is_recalculated_from_item_states():
    db.init_db()
    task_id = manager.create_task(
        "text", _unique("progress-kind"), "原子进度测试", ["a", "b"],
    )
    isolated = manager.TaskManager()
    isolated._mark_item(task_id, "a", "done")
    isolated._mark_item(task_id, "b", "failed", "boom")
    row = db.connect().execute(
        "SELECT done,failed FROM tasks WHERE task_id=?", (task_id,),
    ).fetchone()
    assert tuple(row) == (1, 1)

    # 重复写入同一终态不能再次累加。
    isolated._mark_item(task_id, "a", "done")
    row = db.connect().execute(
        "SELECT done,failed FROM tasks WHERE task_id=?", (task_id,),
    ).fetchone()
    assert tuple(row) == (1, 1)


def test_candidate_list_is_read_only_even_when_tag_now_exists():
    db.init_db()
    term = _unique("历史候选")
    tag = tags.add(term, "未分类")
    suggestion_id = _unique("sug")
    now = db.now()
    db.write(lambda conn: conn.execute(
        "INSERT INTO suggestions("
        "id,name,category_id,aliases_json,ref_images_json,hits_json,hit_count,"
        "status,reason,confidence,created_at,updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            suggestion_id, term, tag["category_id"], "[]", "[]",
            '{"folders":[],"assets":[]}', 1, "pending", "", 0.5, now, now,
        ),
    ))

    conn = db.connect()
    changes_before = conn.total_changes
    assert all(item["id"] != suggestion_id for item in candidates.list_("pending"))
    status = conn.execute(
        "SELECT status FROM suggestions WHERE id=?", (suggestion_id,),
    ).fetchone()[0]
    assert conn.total_changes == changes_before
    assert status == "pending"
