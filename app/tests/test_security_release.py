"""密钥落盘、WAL 在线备份与发布供应链门禁。"""
from __future__ import annotations

import os
import json
import sqlite3
from contextlib import closing
import stat
from pathlib import Path

import pytest

from app.config import Config, mask_secret
from app.core.backup import online_backup, timestamped_backup, verify_backup
from release import export_release


def test_model_settings_private_and_redacted(tmp_path):
    test_api_key = "sk-example-secret-1234567890"
    cfg = Config({"paths": {"out": "out"}}, tmp_path)
    cfg.save_model_settings({
        "provider": "api",
        "api_base_url": "https://example.invalid/v1",
        "api_key": test_api_key,
        "api_model": "vision-test",
    })
    raw = cfg.model_settings_path.read_text(encoding="utf-8")
    assert "sk-example-secret-1234567890" in raw  # 兼容旧存储格式
    public = cfg.model_settings(redact_secrets=True)
    assert public["api_key"] == ""
    assert public["api_key_configured"] is True
    assert "secret" not in public["api_key_hint"]
    assert public["api_key_hint"] == mask_secret("sk-example-secret-1234567890")
    if os.name != "nt":
        assert stat.S_IMODE(cfg.model_settings_path.stat().st_mode) == 0o600
    assert not list(cfg.out_dir.glob(".*.tmp"))


def test_redacted_model_settings_round_trip_preserves_secrets(tmp_path):
    cfg = Config({"paths": {"out": "out"}}, tmp_path)
    cfg.save_model_settings({
        "provider": "api",
        "local_api_key": "local-secret",
        "api_key": "remote-secret",
        "api_model": "vision-test",
    })
    public = cfg.model_settings(redact_secrets=True)
    public["api_model"] = "vision-next"
    cfg.save_model_settings(public)

    stored = json.loads(cfg.model_settings_path.read_text(encoding="utf-8"))
    assert stored["api_key"] == "remote-secret"
    assert stored["local_api_key"] == "local-secret"
    assert stored["api_model"] == "vision-next"
    assert not ({"api_key_hint", "api_key_configured", "local_api_key_hint"} & stored.keys())


def test_model_secrets_require_explicit_clear_flag(tmp_path):
    cfg = Config({"paths": {"out": "out"}}, tmp_path)
    cfg.save_model_settings({"api_key": "remote-secret", "local_api_key": "local-secret"})
    cfg.save_model_settings({"api_key": " ", "local_api_key": ""})
    assert cfg.remote_api_key == "remote-secret"
    assert cfg.local_api_key == "local-secret"

    cfg.save_model_settings({"clear_api_key": True, "clear_local_api_key": True})
    assert cfg.remote_api_key == ""
    assert cfg.local_api_key == ""
    stored = json.loads(cfg.model_settings_path.read_text(encoding="utf-8"))
    assert stored["api_key"] == "" and stored["local_api_key"] == ""
    assert "clear_api_key" not in stored and "clear_local_api_key" not in stored


def test_embedding_secret_is_independent_redacted_and_explicitly_cleared(tmp_path):
    cfg = Config({"paths": {"out": "out"}}, tmp_path)
    cfg.save_model_settings({
        "embedding_provider": "api",
        "embedding_base_url": "https://embedding.example.invalid/v1",
        "embedding_api_key": "embedding-secret-123456",
        "embedding_model": "embed-test",
    })
    public = cfg.model_settings(redact_secrets=True)
    assert public["embedding_api_key"] == ""
    assert public["embedding_api_key_configured"] is True
    assert public["embedding_api_key_hint"] == mask_secret("embedding-secret-123456")

    cfg.save_model_settings(public)  # 脱敏 GET 原样回传不能抹掉密钥
    stored = json.loads(cfg.model_settings_path.read_text(encoding="utf-8"))
    assert stored["embedding_api_key"] == "embedding-secret-123456"
    assert "embedding_api_key_hint" not in stored

    cfg.save_model_settings({"clear_embedding_api_key": True})
    assert cfg.embedding_api_key == ""
    assert json.loads(cfg.model_settings_path.read_text(encoding="utf-8"))["embedding_api_key"] == ""


def test_app_settings_with_lan_token_is_private(tmp_path):
    cfg = Config({"paths": {"out": "out"}}, tmp_path)
    cfg.save_app_settings({"lan_access": True, "lan_token": "private-token"})
    assert cfg.lan_token == "private-token"
    if os.name != "nt":
        assert stat.S_IMODE(cfg.app_settings_path.stat().st_mode) == 0o600


def test_online_backup_includes_committed_wal_rows(tmp_path):
    source = tmp_path / "live.sqlite"
    target = tmp_path / "backups" / "snapshot.sqlite"
    live = sqlite3.connect(source)
    try:
        assert live.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        live.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT)")
        live.executemany("INSERT INTO items(value) VALUES (?)", [("一",), ("二",), ("三",)])
        live.commit()
        assert Path(f"{source}-wal").exists()

        result = online_backup(source, target)
        assert result.path == target.resolve()
        assert result.size > 0 and result.quick_check == "ok"
        assert verify_backup(target) == "ok"
        with closing(sqlite3.connect(target)) as copied, copied:
            assert copied.execute("SELECT value FROM items ORDER BY id").fetchall() == [
                ("一",), ("二",), ("三",),
            ]
    finally:
        live.close()
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_online_backup_refuses_overwrite_and_same_file(tmp_path):
    source = tmp_path / "live.sqlite"
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("CREATE TABLE t(x)")
    target = tmp_path / "snapshot.sqlite"
    online_backup(source, target)
    with pytest.raises(FileExistsError):
        online_backup(source, target)
    with pytest.raises(ValueError):
        online_backup(source, source, overwrite=True)
    assert online_backup(source, target, overwrite=True).quick_check == "ok"


def test_timestamped_backup_does_not_overwrite(tmp_path):
    source = tmp_path / "live.sqlite"
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("CREATE TABLE t(x)")
    first = timestamped_backup(source, tmp_path / "backups")
    second = timestamped_backup(source, tmp_path / "backups")
    assert first.path != second.path
    assert first.path.exists() and second.path.exists()


def test_runtime_checksum_manifest_and_launchers():
    app_dir = Path(__file__).resolve().parents[1]
    entries = {}
    for line in (app_dir / "runtime-checksums.sha256").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        digest, filename = line.split()
        assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        entries[filename] = digest
    assert set(entries) == {
        "cpython-3.12.13+20260623-aarch64-apple-darwin-install_only_stripped.tar.gz",
        "cpython-3.12.13+20260623-x86_64-apple-darwin-install_only_stripped.tar.gz",
        "cpython-3.12.13+20260623-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
    }
    assert "shasum -a 256" in (app_dir / "启动觅影.command").read_text(encoding="utf-8")
    assert "Get-FileHash -Algorithm SHA256" in (app_dir / "启动觅影.bat").read_text(encoding="utf-8")


def test_release_source_allowlist_and_version_are_consistent(monkeypatch):
    tracked = set(export_release._git_tracked_files()) | export_release.REQUIRED_SOURCE_FILES
    monkeypatch.setattr(export_release, "_git_tracked_files", lambda: sorted(tracked))
    monkeypatch.setattr(export_release, "_dirty_entries", lambda: [])
    assert export_release.source_audit(allow_dirty=True) == []

    monkeypatch.setattr(
        export_release,
        "_git_tracked_files",
        lambda: sorted(tracked - {"app/core/semantic_service.py"}),
    )
    problems = export_release.source_audit(allow_dirty=True)
    assert "必要发布文件未被 Git 追踪：app/core/semantic_service.py" in problems


def test_allow_dirty_never_allows_untracked_publish_files(monkeypatch):
    tracked = set(export_release._git_tracked_files()) | export_release.REQUIRED_SOURCE_FILES
    tracked.discard("app/web/projects.js")
    monkeypatch.setattr(export_release, "_git_tracked_files", lambda: sorted(tracked))
    monkeypatch.setattr(
        export_release,
        "_dirty_entries",
        lambda: [" M app/main.py", "?? app/web/projects.js"],
    )
    problems = export_release.source_audit(allow_dirty=True)
    assert any(
        "发布文件尚未纳入 Git" in problem and "app/web/projects.js" in problem
        for problem in problems
    )
    assert "必要发布文件未被 Git 追踪：app/web/projects.js" in problems


NEW_TOOL_RUNTIME = {
    "app/desktop.py", "app/desktop_bridge.py", "app/build_reference_app.py",
    "app/macos_reference_launcher.m", "app/AI参考图规格化.command",
    "app/core/osplat.py", "app/core/safe_output.py", "app/core/dji_cleanup.py",
    "app/ai/reference_jobs.py", "app/export/reference_spec.py",
    "app/media/cancellation.py", "app/media/reference_spec.py",
    "app/media/reference_spec_estimate.py", "app/maintenance/__init__.py",
    "app/maintenance/dji_cleanup.py", "app/routers/reference_spec.py",
    "app/routers/dji_cleanup.py", "app/routers/maintenance.py",
    "app/web/workspace-actions.js", "app/web/workspace-ui.css", "app/web/觅影-logo.png",
    "app/web/tool-shell.js", "app/web/tool-shell.css",
} | {
    f"app/web/{tool}.{extension}"
    for tool in ("reference-spec", "reference-search", "dji-cleanup")
    for extension in ("html", "js", "css")
} | {
    "app/ai/connections.py", "app/core/tagging_state.py",
    "app/media/previews.py", "app/media/folder_previews.py", "app/media/saved_previews.py",
    "app/media/storage.py", "app/routers/ai_connections.py", "app/routers/previews.py",
    "app/routers/storage.py", "app/web/ai-connections.js", "app/web/native-drag.js",
    "app/web/video-cache.js", "app/web/workspace-previews.js",
}


def test_release_requires_complete_standalone_tools_and_desktop_runtime():
    assert NEW_TOOL_RUNTIME <= export_release.REQUIRED_RUNTIME_FILES
    assert all(export_release._allowlisted(rel) for rel in NEW_TOOL_RUNTIME)
    assert not any(export_release._excluded(rel) for rel in NEW_TOOL_RUNTIME)


def test_library_script_dependencies_are_required_source_files():
    import re
    page = (export_release.ROOT / 'app/web/index.html').read_text()
    scripts = {'app/' + path for path in re.findall(r'<script\s+src="/(web/[^?\"]+)', page)}
    assert scripts <= export_release.REQUIRED_RUNTIME_FILES
    assert all((export_release.ROOT / script).is_file() for script in scripts)


@pytest.mark.parametrize("missing", sorted(NEW_TOOL_RUNTIME))
def test_source_gate_rejects_each_untracked_tool_dependency(monkeypatch, missing):
    tracked = set(export_release._git_tracked_files()) | export_release.REQUIRED_SOURCE_FILES
    monkeypatch.setattr(export_release, "_git_tracked_files", lambda: sorted(tracked - {missing}))
    monkeypatch.setattr(export_release, "_dirty_entries", lambda: [])
    assert f"必要发布文件未被 Git 追踪：{missing}" in export_release.source_audit(allow_dirty=True)


def test_export_audit_detects_missing_tool_files_and_excludes_local_state(tmp_path, monkeypatch):
    source = tmp_path / "source"
    package = tmp_path / "dist"
    candidates = NEW_TOOL_RUNTIME | {"LICENSE", "NOTICE", "app/out/secret.json",
                                     "app/.venv/bin/python", "output/capture.png",
                                     "app/runtime/python", "app/__pycache__/cached.pyc"}
    for rel in candidates:
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    monkeypatch.setattr(export_release, "ROOT", source)
    monkeypatch.setattr(export_release, "OUT_DIR", package)
    monkeypatch.setattr(export_release, "_git_tracked_files", lambda: sorted(candidates))
    copied = set(export_release.export())
    assert copied == NEW_TOOL_RUNTIME | {"LICENSE", "NOTICE"}
    assert not any((package / rel).exists() for rel in candidates - copied)
    missing = "app/media/reference_spec_estimate.py"
    (package / missing).unlink()
    assert f"发布包缺核心运行文件：{missing}" in export_release.audit()
