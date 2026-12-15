"""On-demand storage inventory. This endpoint never removes user data."""
import os
import threading
import time
from pathlib import Path

from fastapi import APIRouter
from app.config import get_cfg

router = APIRouter(prefix='/api/maintenance', tags=['maintenance'])
LOCK = threading.Lock()
CACHE = {}


def usage(path):
    total, count = 0, 0
    if not path.exists() or path.is_symlink():
        return total, count
    for current, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(current)/d).is_symlink()]
        for name in files:
            p = Path(current)/name
            try:
                if not p.is_symlink():
                    total += p.stat().st_size; count += 1
            except OSError:
                continue
    return total, count


@router.get('/storage')
def storage():
    root = get_cfg().out_dir
    with LOCK:
        if CACHE.get('root') == str(root) and time.monotonic()-CACHE.get('time',0)<60:
            return CACHE['data']
        categories = []
        names = [('thumbs','离线小图 / 旧封面','可选离线小图；在线浏览直接读取原片，可在存储管理中独立清理。'),
                 ('backups','备份','恢复资料库所需，须核对日期和用途后再选择保留范围。'),
                 ('mcp','集成工具输出','可能包含已交付文件，不能按目录大小视为垃圾。'),
                 ('reference_spec','参考图任务记录','用于恢复与核验；清单仅主动导出时生成。'),
                 ('reference_search','图片查找记录','保留文字结果与素材引用，不保存参考原图。'),
                 ('dji_cleanup','清理恢复记录','用于定位废纸篓项目和恢复，不能自动删除。')]
        for key, label, note in names:
            path = root/key; size,count=usage(path)
            categories.append({'id':key,'label':label,'bytes':size,'files':count,'note':note,'path':str(path)})
        database = Path(os.environ.get('YEEHX_DB') or get_cfg().db_path)
        size, count = 0, 0
        for suffix in ('', '-wal', '-shm'):
            path = Path(str(database) + suffix)
            try:
                if path.is_file() and not path.is_symlink():
                    size += path.stat().st_size
                    count += 1
            except OSError:
                continue
        categories.insert(0, {'id':'database','label':'素材库数据库','bytes':size,'files':count,
                              'note':'保存素材引用、标签、备注和任务状态，不能作为缓存删除。', 'path':str(database)})
        from app.export.reference_spec import stale_preflights
        preview=[{**entry,'reason':'超过7天且未用于导出的预检记录'} for entry in stale_preflights()]
        data={'categories':categories,'total_bytes':sum(c['bytes'] for c in categories),'scanned_at':time.time(),
              'cleanup_preview':preview,'automatic_deletion':False}
        CACHE.update(root=str(root),time=time.monotonic(),data=data)
        return data
