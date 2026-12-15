"""后台任务：快扫 / 打标准备画面 / AI 打标 / 同步。"""
from app.scan.scanner import (
    register_all, quick_import, fill_thumbs, fine_tag, cleanup_scope,
)
