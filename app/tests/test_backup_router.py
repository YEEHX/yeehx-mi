"""设置页使用的 SQLite 在线快照 API。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_backup_api_creates_and_verifies_snapshot():
    with TestClient(app) as client:
        made = client.post("/api/backup", json={})
        assert made.status_code == 200
        body = made.json()
        assert body["ok"] and body["original_files_included"] is False
        name = body["backup"]["name"]
        assert name.endswith(".sqlite") and body["backup"]["quick_check"] == "ok"
        listed = client.get("/api/backup").json()
        assert any(row["name"] == name for row in listed["backups"])
        checked = client.post(f"/api/backup/{name}/verify", json={}).json()
        assert checked["backup"]["quick_check"] == "ok"
