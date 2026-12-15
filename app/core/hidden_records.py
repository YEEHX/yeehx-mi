"""Read-only location checks and record-only removal for hidden folders."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from app import db
from app.core import folders, volumes, osplat


def inspect_volume(volume: dict | None) -> dict:
    """Check identities without register/rediscover writes or mounting a disk."""
    if not volume:
        return {'volume_state': 'unknown', 'mount': None, 'identity_verified': False}
    recorded = Path(volume['last_mount']) if volume.get('last_mount') else None
    candidates = ([recorded] if recorded else []) + list(osplat.candidate_mounts())
    seen, uncertain, reused = set(), False, False
    for mount in candidates:
        if str(mount) in seen:
            continue
        seen.add(str(mount))
        try:
            if not mount.is_dir():
                continue
            info = volumes.peek(mount)
            if info['volume_id'] == volume['volume_id']:
                return {'volume_state': 'online', 'mount': str(mount), 'identity_verified': bool(volume.get('uuid'))}
            if recorded == mount:
                reused = True
        except OSError:
            uncertain = True
    return {'volume_state': 'unknown' if uncertain else ('identity_changed' if reused else 'offline'),
            'mount': None, 'identity_verified': False}


def check(folder: dict, *, checked_volumes: dict | None = None) -> dict:
    volume = volumes.get(folder['volume_id'])
    result = {'folder_id': folder['folder_id'], 'path_state': 'unknown', 'can_forget': True,
              'volume_name': (volume or {}).get('display_name') or (volume or {}).get('name') or '未知硬盘',
              'path': str(Path(volume['last_mount']) / folder['rel_path']) if volume and volume.get('last_mount') else None,
              'checked_at': db.now(), 'system_path_compatible': False}
    # macOS updates replace /'s snapshot UUID. A hidden preference for this
    # computer's current home path still applies, without reassigning any assets.
    compatibility = False
    if volume and volume.get('last_mount') == '/' and folders._in_home(folder['rel_path']):
        try:
            actual = volumes.peek(Path.home())
            if actual['mount'] == '/':
                compatibility = actual['volume_id'] != folder['volume_id']
                state = {'volume_state': 'online', 'mount': '/', 'identity_verified': True}
            else:
                state = {'volume_state': 'unknown', 'mount': None, 'identity_verified': False}
        except OSError:
            state = {'volume_state': 'unknown', 'mount': None, 'identity_verified': False}
    elif checked_volumes is not None and folder['volume_id'] in checked_volumes:
        state = checked_volumes[folder['volume_id']]
    else:
        state = inspect_volume(volume)
        if checked_volumes is not None:
            checked_volumes[folder['volume_id']] = state
    result.update(state)
    result['system_path_compatible'] = compatibility
    mount = state.get('mount')
    if not mount:
        result['path_state'] = state['volume_state']
        return result
    path = Path(mount) / folder['rel_path']
    result['path'] = str(path)
    try:
        actual = os.stat(path)
        result['path_state'] = 'available' if stat.S_ISDIR(actual.st_mode) else 'missing'
    except (FileNotFoundError, NotADirectoryError):
        result['path_state'] = 'missing'
    except OSError:
        result['path_state'] = 'unknown'
    if result['path_state'] == 'missing' and state['identity_verified']:
        # Ejection between volume verification and stat is not a deleted folder.
        try:
            current = volumes.peek(Path.home() if compatibility else Path(mount))
            same = current['mount'] == '/' if compatibility else current['volume_id'] == folder['volume_id']
            if not same:
                result['path_state'] = 'unknown'
                result['volume_state'] = 'unknown'
        except OSError:
            result['path_state'] = 'unknown'
    return result


def check_many(folder_ids: list[str]) -> list[dict]:
    checked_volumes, result = {}, []
    for fid in dict.fromkeys(folder_ids):
        folder = folders.get(fid)
        if folder and folder.get('hidden'):
            result.append(check(folder, checked_volumes=checked_volumes))
    return result


def forget(folder_id: str) -> dict:
    """Remove an explicitly selected visibility preference, even while offline.

    Location checks are informational. Removing a preference never establishes
    that its path is missing, and must not require mounting or probing a disk.
    """
    folder = folders.get(folder_id)
    if not folder or not folder.get('hidden'):
        raise ValueError('这条隐藏记录已不存在')
    with db._WRITE_LOCK:
        aliases = folders.hidden_record_aliases(folder)
        ids = [f['folder_id'] for f in aliases if f.get('hidden')]
        # This is deliberately not delete_records or a restore/index operation.
        # Keep folder/asset rows, annotations, references and all files untouched.
        if ids:
            db.write(lambda conn: conn.execute(
                f"UPDATE folders SET hidden=0,updated_at=? WHERE folder_id IN ({','.join('?' * len(ids))})",
                [db.now(), *ids]))
    return {'ok': True, 'removed_hidden_records': len(ids), 'folder_ids': ids,
            'files_deleted': 0, 'records_deleted': 0,
            'note': '仅移除了隐藏设置；原文件和素材资料保留，硬盘接回后该位置会重新显示。'}
