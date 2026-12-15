"""Tagging progress is independent of thumbnail, inherited tags and lock state."""
from app import db

STALE_SQL = "(COALESCE(json_extract(a.facts_json,'$.tagging_stale'),0)=1 OR COALESCE(json_extract(a.facts_json,'$.locked_source_changed'),0)=1)"
ACTIVE_SQL = "(a.asset_id IN (SELECT ti.item_key FROM task_items ti JOIN tasks t ON t.task_id=ti.task_id WHERE t.kind='fine_tag' AND t.status IN ('pending','running','paused') AND ti.status IN ('pending','running')))"
PROCESSING_SQL = "(a.asset_id IN (SELECT ti.item_key FROM task_items ti JOIN tasks t ON t.task_id=ti.task_id WHERE t.kind='fine_tag' AND t.status IN ('pending','running','paused') AND ti.status='running'))"
COMPLETE_SQL = f"(a.status='tagged' AND NOT {STALE_SQL} AND NOT {ACTIVE_SQL})"
STATE_SQL = f"(CASE WHEN {PROCESSING_SQL} THEN 'processing' WHEN {ACTIVE_SQL} THEN 'queued' WHEN {STALE_SQL} THEN 'stale' WHEN a.status IN ('tagged','failed') THEN a.status ELSE 'pending' END)"


def state(asset, active=None):
    if active:
        return active
    facts = asset.get('facts') or {}
    if facts.get('tagging_stale') or facts.get('locked_source_changed'):
        return 'stale'
    return {'tagged': 'tagged', 'failed': 'failed'}.get(asset.get('status'), 'pending')


def active_states(ids):
    out = {}
    for chunk in db.chunks(ids):
        q = ','.join('?' * len(chunk))
        for row in db.connect().execute(
            f"SELECT ti.item_key,ti.status FROM task_items ti JOIN tasks t ON t.task_id=ti.task_id "
            f"WHERE ti.item_key IN ({q}) AND t.kind='fine_tag' AND t.status IN ('pending','running','paused') "
            "AND ti.status IN ('pending','running')", chunk):
            aid, status = row
            if status == 'running' or aid not in out:
                out[aid] = 'processing' if status == 'running' else 'queued'
    return out


def progress_many(folders):
    out = {}
    by = {f['folder_id']: f for f in folders if f}
    for chunk in db.chunks(by):
        q = ','.join('?' * len(chunk))
        rows = db.connect().execute(
            f"SELECT a.folder_id,COUNT(*) total,SUM({COMPLETE_SQL}) tagged,MIN(a.asset_id) preview_asset_id "
            f"FROM assets a WHERE a.folder_id IN ({q}) AND a.status!='ignored' GROUP BY a.folder_id", chunk)
        for row in rows:
            f = by[row['folder_id']]
            total = row['total']
            out[row['folder_id']] = {'tagged': int(row['tagged'] or 0), 'total': total,
                'scope': '本层已登记素材', 'registration_complete': False,
                'preview_asset_id': row['preview_asset_id']}
    for fid in by:
        out.setdefault(fid, {'tagged': 0, 'total': 0, 'scope': '本层已登记素材',
                             'registration_complete': False, 'preview_asset_id': None})
    return out


def progress(folder, *, registered_now=False):
    row = progress_many([folder])[folder['folder_id']]
    if registered_now:
        row['registration_complete'] = True
        row['scope'] = '本层素材（不含子文件夹）'
    return row
