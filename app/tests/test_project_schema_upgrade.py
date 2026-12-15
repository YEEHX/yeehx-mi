"""Frozen pre-folder-project schemas, not a fresh DB made with current code."""
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import db
from app.core import projects

# Keep this old definition literal. Building a fixture through current init_db
# would rerun current v3 CREATE statements and conceal a missing version bump.
LEGACY_PROJECT_SCHEMA = '''
CREATE TABLE projects(project_id TEXT PRIMARY KEY,name TEXT NOT NULL COLLATE NOCASE UNIQUE,
 note TEXT NOT NULL DEFAULT '',created_at REAL NOT NULL,updated_at REAL NOT NULL);
CREATE TABLE project_items(project_id TEXT NOT NULL,asset_id TEXT NOT NULL,ord INTEGER NOT NULL DEFAULT 0,
 note TEXT NOT NULL DEFAULT '',created_at REAL NOT NULL,updated_at REAL NOT NULL,
 PRIMARY KEY(project_id,asset_id),FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE);
'''
LEGACY_CLIP_SCHEMA = '''
CREATE TABLE asset_clips(clip_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL,project_id TEXT,
 title TEXT NOT NULL,note TEXT DEFAULT '',in_seconds REAL NOT NULL,out_seconds REAL NOT NULL,
 source_version TEXT NOT NULL,created_at REAL,updated_at REAL,deleted_at REAL);
'''
NEW_TABLES = {'project_sources','project_selection_order','project_asset_sources'}


def old_library(path, version):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(db.SCHEMA)
        conn.executescript(LEGACY_PROJECT_SCHEMA)
        conn.execute("INSERT INTO projects VALUES ('p','旧项目','保留项目备注',1,2)")
        for aid in ('a','b','c'):
            conn.execute("INSERT INTO assets(asset_id,volume_id,rel_path,name,kind,size,mtime,facts_json,note,score) "
                         "VALUES (?, 'vol', ?, ?, 'video', 100, 1, '{}', '保留素材备注', 4)", (aid,aid+'.mov',aid+'.mov'))
        conn.executemany("INSERT INTO project_items VALUES ('p',?,?,?,?,?)",[
            ('b',7,'第二条先排',2,3),('a',11,'第一条后排',1,4),('missing',15,'离线引用保留',3,4)])
        if version >= 6:
            conn.executescript(LEGACY_CLIP_SCHEMA)
            conn.executemany("INSERT INTO asset_clips VALUES (?,?,?,?,'保留片段备注',1,3,'saved-version',?,?,?)",[
                ('clip-c','c','p','原有片段',4,5,None),('removed','c','p','已移出片段',5,6,7),
                ('unassigned','c',None,'未归项目片段',6,7,None)])
        conn.execute(f'PRAGMA user_version={version}')


def rows(conn,table):
    return [tuple(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]


@pytest.mark.parametrize('old_version',[3,5,6])
def test_existing_library_versioned_upgrade_keeps_records_and_populates_mixed_order(tmp_path,monkeypatch,old_version):
    path=tmp_path/'old-library.sqlite';old_library(path,old_version)
    db.close_local();monkeypatch.setenv('YEEHX_DB',str(path))
    monkeypatch.setattr(db,'get_cfg',lambda:SimpleNamespace(out_dir=tmp_path/'out'))
    before=sqlite3.connect(path)
    saved={t:rows(before,t) for t in ('assets','projects','project_items')}
    if old_version>=6:saved['asset_clips']=rows(before,'asset_clips')
    assert NEW_TABLES.isdisjoint({r[0] for r in before.execute("SELECT name FROM sqlite_master WHERE type='table'")})
    before.close()
    try:
        conn=db.init_db()
        assert conn.execute('PRAGMA user_version').fetchone()[0]==db.SCHEMA_VERSION==8
        assert NEW_TABLES <= {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'preview_asset_id','save_previews'} <= {r[1] for r in conn.execute('PRAGMA table_info(folders)')}
        assert all(rows(conn,t)==data for t,data in saved.items())
        expected=['asset:b','asset:a','asset:missing']+(['clip:clip-c'] if old_version>=6 else [])
        actual=[r[0] for r in conn.execute("SELECT selection_id FROM project_selection_order WHERE project_id='p' ORDER BY ord")]
        assert actual==expected
        assert projects.list_sources('p')==[]
        # The real route reads every new table, plus hydration of old mixed rows.
        from app.routers.projects import project_selections
        response=project_selections('p',limit=500,offset=0)
        assert [r['selection_id'] for r in response['items']]==expected
        assert response['items'][2]['exists'] is False
        snapshots=list((tmp_path/'out/backups/database').glob('pre_migrate_*.sqlite'))
        assert len(snapshots)==1
        with closing(sqlite3.connect(snapshots[0])) as backup, backup:
            assert backup.execute('PRAGMA user_version').fetchone()[0]==old_version
            assert all(rows(backup,t)==data for t,data in saved.items())
        # Reopening must neither duplicate order rows nor create another backup.
        db.close_local();conn=db.init_db()
        assert [r[0] for r in conn.execute("SELECT selection_id FROM project_selection_order WHERE project_id='p' ORDER BY ord")]==expected
        assert len(list((tmp_path/'out/backups/database').glob('pre_migrate_*.sqlite')))==1
    finally:db.close_local()


def test_partially_prepared_v6_preserves_existing_mixed_order_and_source_overrides(tmp_path,monkeypatch):
    path=tmp_path/'partial-v6.sqlite';old_library(path,6)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript('''CREATE TABLE project_selection_order(project_id TEXT NOT NULL,selection_id TEXT NOT NULL,
          ord INTEGER NOT NULL,PRIMARY KEY(project_id,selection_id));
          CREATE TABLE project_asset_sources(project_id TEXT NOT NULL,asset_id TEXT NOT NULL,
          source_type TEXT NOT NULL DEFAULT 'unknown',PRIMARY KEY(project_id,asset_id));''')
        conn.executemany("INSERT INTO project_selection_order VALUES ('p',?,?)",[('clip:clip-c',0),('asset:a',1)])
        conn.execute("INSERT INTO project_asset_sources VALUES ('p','a','ai')")
    db.close_local();monkeypatch.setenv('YEEHX_DB',str(path));monkeypatch.setattr(db,'get_cfg',lambda:SimpleNamespace(out_dir=tmp_path/'out'))
    try:
        conn=db.init_db()
        assert [r[0] for r in conn.execute("SELECT selection_id FROM project_selection_order ORDER BY ord")]==['clip:clip-c','asset:a','asset:b','asset:missing']
        assert conn.execute("SELECT source_type FROM project_asset_sources WHERE asset_id='a'").fetchone()[0]=='ai'
        assert projects.list_sources('p')==[]
    finally:db.close_local()


def test_upgrade_keeps_all_existing_migration_backups(tmp_path, monkeypatch):
    path = tmp_path / 'old-library.sqlite'
    old_library(path, 6)
    out = tmp_path / 'out'
    backups = out / 'backups/database'
    backups.mkdir(parents=True)
    saved = {}
    for version in (3, 4, 5):
        backup = backups / f'pre_migrate_v{version}_to_v6_20250101_00000{version}.sqlite'
        # Existing snapshots are opaque recovery data: the migration must leave
        # every byte in place, independent of count or file age.
        saved[backup] = f'existing-recovery-point-{version}'.encode()
        backup.write_bytes(saved[backup])
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(path))
    monkeypatch.setattr(db, 'get_cfg', lambda: SimpleNamespace(out_dir=out))
    try:
        db.init_db()
        assert len(list(backups.glob('pre_migrate_*.sqlite'))) == 4
        assert all(p.read_bytes() == data for p, data in saved.items())
        created = next(p for p in backups.glob('pre_migrate_*.sqlite') if p not in saved)
        with closing(sqlite3.connect(created)) as conn, conn:
            assert conn.execute('PRAGMA user_version').fetchone()[0] == 6
            assert conn.execute('SELECT COUNT(*) FROM projects').fetchone()[0] == 1
    finally:
        db.close_local()
