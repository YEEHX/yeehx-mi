"""读取 config.yaml，提供全局配置对象 cfg。

模型覆盖项落 out/model_settings.json，不改带注释的 config.yaml。
"""
from __future__ import annotations
import json
import math
import os
import re
import secrets
import threading
from pathlib import Path

import yaml

APP_DIR = Path(__file__).resolve().parent

_MODEL_SETTING_KEYS = {
    "provider",
    "local_base_url",
    "local_api_key",
    "local_model",
    "api_base_url",
    "api_key",
    "api_model",
    "embedding_base_url",
    "embedding_provider",
    "embedding_api_key",
    "embedding_model",
    "embedding_follow_vision",
    "embedding_timeout",
    "transcription_model",
    "timeout",
    "temperature",
    "connections",
    "model_routes",
}
_SETTINGS_LOCK = threading.RLock()


def mask_secret(value: str) -> str:
    """返回适合界面展示的密钥提示，不泄露可直接使用的完整值。"""
    value = str(value or "")
    if not value:
        return ""
    if len(value) < 10:
        return "•" * min(len(value), 8)
    return f"{value[:3]}…{value[-4:]}"


def _harden_private_file(path: Path) -> None:
    """把已有配置收紧为仅当前用户可读写；Windows 上 chmod 为尽力而为。"""
    try:
        if path.exists():
            path.chmod(0o600)
    except OSError:
        # 配置仍应可用；调用方可在界面/日志里另行提示文件系统不支持权限位。
        pass


def _write_private_json(path: Path, payload: dict) -> None:
    """以 0600 原子写 JSON，避免半写文件和新建时短暂暴露密钥。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            fd = None
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _harden_private_file(path)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class Config:
    def __init__(self, data: dict, base_dir: Path, config_path: Path | None = None):
        self.base_dir = base_dir
        self.config_path = config_path or (base_dir / "config.yaml")
        self.raw = data or {}
        data = self.raw

        # ── 模型 / 视觉 ──
        v = data.get("vision", {})
        self.provider = v.get("provider", "local")
        self.local_base_url = v.get("local_base_url", v.get("base_url", "http://localhost:11434/v1")).rstrip("/")
        self.local_api_key = v.get("local_api_key", "ollama")
        self.local_model = v.get("local_model", v.get("model", "qwen3.6:35b"))
        self.api_base_url = v.get("api_base_url", "https://api.openai.com/v1").rstrip("/")
        self.remote_api_key = v.get("remote_api_key", "" if self.provider != "api" else v.get("api_key", ""))
        self.api_model = v.get("api_model", "")
        self.embedding_base_url = str(v.get("embedding_base_url") or "").rstrip("/")
        self.embedding_provider = str(v.get("embedding_provider") or "auto").strip().lower()
        if self.embedding_provider not in {"auto", "local", "api"}:
            self.embedding_provider = "auto"
        self.embedding_api_key = str(v.get("embedding_api_key") or "")
        self.embedding_model = str(v.get("embedding_model") or "").strip()
        self.embedding_follow_vision = bool(v.get("embedding_follow_vision", False))
        self.embedding_timeout = float(v.get("embedding_timeout", 30))
        self.transcription_model = str(v.get("transcription_model") or "").strip()
        self.base_url = self.local_base_url
        self.api_key = self.local_api_key
        self.model = self.local_model
        self.timeout = int(v.get("timeout", 240))
        self.temperature = float(v.get("temperature", 0.1))

        # ── LUT / 机型猜测（LUT 在觅影里是手动的，这些表仅供来源·设备识别兜底）──
        self.luts = data.get("luts", {})
        self.camera_profile_map = data.get("camera_profile_map", {})
        self.filename_profile_map = data.get("filename_profile_map", {})
        self.max_px = int(data.get("derivative", {}).get("max_px", 1024))

        # ── 抽帧 ──
        f = data.get("frames", {})
        self.sharp_samples = f.get("sharp_samples", [0.4, 0.5, 0.6])

        # ── 阈值 ──
        t = data.get("thresholds", {})
        self.timelapse_min_frames = int(t.get("timelapse_min_frames", 30))
        # AI place_guess 写标签的最低置信度（兼容旧 yaml 的 locate.guess_conf_min 位置）
        self.guess_conf_min = float(t.get("guess_conf_min", data.get("locate", {}).get("guess_conf_min", 0.7)))

        # ── 成片夹 / AI 标记 ──
        self.film_folder_keywords = data.get("film_folder_keywords", [])
        self.ai_markers = [str(m).lower() for m in data.get("ai_markers", [])]

        # ── 觅影 新增：扫描 ──
        s = data.get("scan", {})
        self.rep_samples = int(s.get("rep_samples", 2))           # 每个有素材的文件夹取几张代表
        self.thumb_max_px = int(s.get("thumb_max_px", self.max_px))

        # ── 觅影 新增：任务并发 ──
        q = data.get("tasks", {})
        self.workers_index = int(q.get("index", 2))
        self.workers_thumb = int(q.get("thumb", 3))
        self.workers_text = int(q.get("text", 4))
        self.workers_ai_local = int(q.get("ai_local", 1))
        self.workers_ai_api = int(q.get("ai_api", 3))
        self.workers_export = int(q.get("export", 2))

        # ── 路径 ──（数据目录默认就在 app/out；测试可用 YEEHX_OUT 覆盖。不动用户其它文件夹。）
        _out_env = os.environ.get("YEEHX_OUT")
        self.out_dir = Path(_out_env) if _out_env else (base_dir / data.get("paths", {}).get("out", "out"))
        self.db_path = self.out_dir / "miying.sqlite"
        self.thumbs_dir = self.out_dir / "thumbs"
        self.refimg_dir = self.out_dir / "refimg"
        self.model_settings_path = self.out_dir / "model_settings.json"
        self.luts_user_path = self.out_dir / "luts_user.json"   # 用户现场导入的 .cube 预设
        self.app_settings_path = self.out_dir / "app_settings.json"

        self.auto_lut = True   # 自动 LUT 预览（DJI SRT / R3D / Sony 可信字段）
        self.connections = []
        self.model_routes = {}
        self.apply_model_settings()
        self.apply_app_settings()

    def apply_app_settings(self, settings: dict | None = None):
        if settings is None:
            settings = {}
            try:
                if self.app_settings_path.exists():
                    _harden_private_file(self.app_settings_path)
                    settings = json.loads(self.app_settings_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                settings = {}
        self.auto_lut = bool(settings.get("auto_lut", True))
        self.settings_revision = int(settings.get("settings_revision", 0))
        # 素材卡片原片扫视：鼠标停留后按横向位置直接 seek 原片，不生成代理或逐帧缓存。
        self.card_scrub_enabled = bool(settings.get("card_scrub_enabled", True))
        # 大图视频声音与启动欢迎均由服务端持久化，避免 pywebview / 浏览器各自的
        # localStorage 状态互相打架。第一次打开仍有正式三步向导，普通欢迎卡默认关闭。
        self.lightbox_sound_enabled = bool(settings.get("lightbox_sound_enabled", True))
        self.startup_welcome_enabled = bool(settings.get("startup_welcome_enabled", False))
        # “含义相似搜索”为普通/AI 两种输入模式补充近义文字的召回与排序。
        self.semantic_search_enabled = bool(settings.get("semantic_search_enabled", False))
        # 浏览模式只保留默认网格与沉浸看片；配色完全独立，可在两种模式间共用。
        ui_layout = str(settings.get("ui_layout") or "desk").strip().lower()
        self.ui_layout = ui_layout if ui_layout in {"desk", "cinema"} else "desk"
        ui_theme = str(settings.get("ui_theme") or "").strip().lower()
        if not ui_theme:  # 从上一版黑夜/白天设置平滑迁移。
            ui_theme = "cloud" if str(settings.get("ui_mode") or "").lower() == "light" else "noir"
        self.ui_theme = ui_theme if ui_theme in {"noir", "ocean", "violet", "forest", "cloud"} else "noir"
        # 局域网访问（同 WiFi 手机等）：默认关；访问口令首次开启时生成，泄露可在设置页更换
        self.lan_access = bool(settings.get("lan_access", False))
        # 局域网默认完全只读；用户可单独允许“打星”，其他管理写操作仍由中间件拒绝。
        self.lan_write_access = bool(settings.get("lan_write_access", False))
        self.lan_token = str(settings.get("lan_token") or "")
        # 首跑向导完成标记（服务端记，换浏览器不重弹；老库升级由 /api/setup/status 自动补）
        self.setup_done = bool(settings.get("setup_done", False))
        # 检查更新（仅此一处出站请求：GET yeehx.com/miying/version.json；设置页可关）
        self.update_check = bool(settings.get("update_check", True))
        # 独立窗口模式（pywebview 壳）：关掉则启动脚本走纯浏览器（重启生效）
        self.window_mode = bool(settings.get("window_mode", True))
        # 升级搬家的来源目录（清理旧版本用；清理完成后置空）
        self.last_migrated_from = str(settings.get("last_migrated_from") or "")

    def save_app_settings(self, settings: dict, *, expected_revision=None):
        with _SETTINGS_LOCK:
            if expected_revision is not None and int(expected_revision) != self.settings_revision:
                raise ValueError('其他窗口已更新设置，请核对当前配色后重试')
            return self._save_app_settings(settings)

    def _save_app_settings(self, settings: dict):
        # ⚠ cur 是全量基底：新增持久字段必须加进来，否则任何一次 save 都会把它抹掉
        cur = {"settings_revision": self.settings_revision + 1,
               "auto_lut": self.auto_lut, "card_scrub_enabled": self.card_scrub_enabled,
               "lightbox_sound_enabled": self.lightbox_sound_enabled,
               "startup_welcome_enabled": self.startup_welcome_enabled,
               "semantic_search_enabled": self.semantic_search_enabled,
               "ui_layout": self.ui_layout, "ui_theme": self.ui_theme,
               "lan_access": self.lan_access,
               "lan_write_access": self.lan_write_access, "lan_token": self.lan_token,
               "setup_done": self.setup_done, "update_check": self.update_check,
               "window_mode": self.window_mode,
               "last_migrated_from": self.last_migrated_from or None}
        cur.update(settings or {})
        _write_private_json(self.app_settings_path, cur)
        self.apply_app_settings(cur)

    # ── 并发：按当前 provider 给 AI 队列线程数 ──
    def ai_workers(self) -> int:
        return self.workers_ai_api if self.provider == "api" else self.workers_ai_local

    def model_settings(self, *, redact_secrets: bool = False) -> dict:
        """返回模型配置；API 响应应传 ``redact_secrets=True``。"""
        api_key = self.remote_api_key
        local_api_key = self.local_api_key
        embedding_api_key = self.embedding_api_key
        if redact_secrets:
            api_key = ""
            local_api_key = ""
            embedding_api_key = ""
        return {
            "provider": self.provider,
            "local_base_url": self.local_base_url,
            "local_api_key": local_api_key,
            "local_model": self.local_model,
            "api_base_url": self.api_base_url,
            "api_key": api_key,
            "api_key_configured": bool(self.remote_api_key),
            "api_key_hint": mask_secret(self.remote_api_key),
            "local_api_key_configured": bool(self.local_api_key),
            "local_api_key_hint": mask_secret(self.local_api_key),
            "api_model": self.api_model,
            "embedding_base_url": self.embedding_base_url,
            "embedding_provider": self.embedding_provider,
            "embedding_api_key": embedding_api_key,
            "embedding_api_key_configured": bool(self.embedding_api_key),
            "embedding_api_key_hint": mask_secret(self.embedding_api_key),
            "embedding_model": self.embedding_model,
            "embedding_follow_vision": self.embedding_follow_vision,
            "embedding_timeout": self.embedding_timeout,
            "transcription_model": self.transcription_model,
            "active_base_url": self.base_url,
            "active_model": self.model,
            "timeout": self.timeout,
            "temperature": self.temperature,
        }

    def apply_model_settings(self, settings: dict | None = None):
        """应用 out/model_settings.json 里的模型覆盖项；不改带注释的 config.yaml。"""
        if settings is None:
            settings = {}
            try:
                if self.model_settings_path.exists():
                    _harden_private_file(self.model_settings_path)
                    settings = json.loads(self.model_settings_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                settings = {}
        if "connections" in settings:
            self.connections = settings["connections"] or []
        if "model_routes" in settings:
            self.model_routes = settings["model_routes"] or {}
        if "timeout" in settings:
            self.timeout = max(5, min(int(settings["timeout"]), 1800))
        if "temperature" in settings:
            self.temperature = max(0, min(float(settings["temperature"]), 2))
        provider = (settings.get("provider") or self.provider or "local").strip().lower()
        self.provider = "api" if provider == "api" else "local"
        self.local_base_url = (settings.get("local_base_url") or self.local_base_url).rstrip("/")
        if "local_api_key" in settings:
            self.local_api_key = str(settings.get("local_api_key") or "")
        self.local_model = settings.get("local_model") or self.local_model
        self.api_base_url = (settings.get("api_base_url") or self.api_base_url).rstrip("/")
        self.remote_api_key = settings.get("api_key", self.remote_api_key) or ""
        self.api_model = settings.get("api_model") or self.api_model
        if "transcription_model" in settings:
            self.transcription_model = str(settings.get("transcription_model") or "").strip()[:200]
        if "embedding_base_url" in settings:
            self.embedding_base_url = str(settings.get("embedding_base_url") or "").strip().rstrip("/")
        if "embedding_provider" in settings:
            provider = str(settings.get("embedding_provider") or "auto").strip().lower()
            self.embedding_provider = provider if provider in {"auto", "local", "api"} else "auto"
        if "embedding_api_key" in settings:
            self.embedding_api_key = str(settings.get("embedding_api_key") or "")
        if "embedding_model" in settings:
            self.embedding_model = str(settings.get("embedding_model") or "").strip()
        if "embedding_follow_vision" in settings:
            self.embedding_follow_vision = bool(settings.get("embedding_follow_vision"))
        if "embedding_timeout" in settings:
            try:
                self.embedding_timeout = max(1.0, min(float(settings["embedding_timeout"]), 300.0))
            except (TypeError, ValueError):
                pass
        if self.provider == "api":
            self.base_url = self.api_base_url
            self.api_key = self.remote_api_key
            self.model = self.api_model or self.local_model
        else:
            self.base_url = self.local_base_url
            self.api_key = self.local_api_key
            self.model = self.local_model

    def save_model_settings(self, settings: dict):
        with _SETTINGS_LOCK:
            return self._save_model_settings(settings)

    def _save_model_settings(self, settings: dict):
        """保存模型配置；脱敏 GET 原样 POST 时不会意外清空已有密钥。

        缺省或空白的 ``api_key`` / ``local_api_key`` 默认沿用内存中的旧值。确实要
        清空时，调用方必须显式传 ``clear_api_key=true`` 或
        ``clear_local_api_key=true``。界面展示用的 hint/configured 字段不会落盘。
        """
        incoming = dict(settings or {})
        persisted = {
            "provider": self.provider,
            "local_base_url": self.local_base_url,
            "local_api_key": self.local_api_key,
            "local_model": self.local_model,
            "api_base_url": self.api_base_url,
            "api_key": self.remote_api_key,
            "api_model": self.api_model,
            "embedding_base_url": self.embedding_base_url,
            "embedding_provider": self.embedding_provider,
            "embedding_api_key": self.embedding_api_key,
            "embedding_model": self.embedding_model,
            "embedding_follow_vision": self.embedding_follow_vision,
            "embedding_timeout": self.embedding_timeout,
            "transcription_model": self.transcription_model,
            "connections": self.connections,
            "model_routes": self.model_routes,
            "timeout": self.timeout,
            "temperature": self.temperature,
        }
        persisted.update({k: incoming[k] for k in _MODEL_SETTING_KEYS if k in incoming})

        if incoming.get("clear_api_key"):
            persisted["api_key"] = ""
        elif not str(incoming.get("api_key") or "").strip():
            persisted["api_key"] = self.remote_api_key

        if incoming.get("clear_local_api_key"):
            persisted["local_api_key"] = ""
        elif not str(incoming.get("local_api_key") or "").strip():
            persisted["local_api_key"] = self.local_api_key

        if incoming.get("clear_embedding_api_key"):
            persisted["embedding_api_key"] = ""
        elif not str(incoming.get("embedding_api_key") or "").strip():
            persisted["embedding_api_key"] = self.embedding_api_key

        # Validate before publishing: a malformed numeric field must not leave a
        # settings file that prevents the next application restart.
        try:
            timeout = float(persisted["timeout"])
            temperature = float(persisted["temperature"])
            if not math.isfinite(timeout) or not math.isfinite(temperature):
                raise ValueError()
            persisted["timeout"] = max(5, min(int(timeout), 1800))
            persisted["temperature"] = max(0.0, min(temperature, 2.0))
        except (ValueError, TypeError, OverflowError):
            raise ValueError("等待时间和温度必须是有效数字") from None
        _write_private_json(self.model_settings_path, persisted)
        self.apply_model_settings(persisted)

    # ── LUT 路径：先查内置 luts dict，再查用户导入的 luts_user.json ──
    def lut_path(self, profile: str) -> Path | None:
        rel = self.luts.get(profile)
        if not rel:
            user = self._user_luts()
            rel = user.get(profile)
        if not rel:
            return None
        p = Path(rel)
        return p if p.is_absolute() else (self.base_dir / p)

    def _user_luts(self) -> dict:
        try:
            if self.luts_user_path.exists():
                return json.loads(self.luts_user_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def all_luts(self) -> dict:
        """内置 + 用户导入，合并后的 {名称: 相对/绝对路径}。原片不在此（= 不套）。"""
        merged = dict(self.luts)
        merged.update(self._user_luts())
        return merged

    def add_user_lut(self, name: str, cube_path: str):
        user = self._user_luts()
        user[name] = cube_path
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.luts_user_path.write_text(json.dumps(user, ensure_ascii=False, indent=2), encoding="utf-8")

    def remove_user_lut(self, name: str):
        user = self._user_luts()
        user.pop(name, None)
        self.luts_user_path.write_text(json.dumps(user, ensure_ascii=False, indent=2), encoding="utf-8")

    def guess_profile(self, make: str, model: str) -> str | None:
        hay = f"{make} {model}".strip()
        if not hay:
            return None
        for needle, profile in self.camera_profile_map.items():
            if needle and needle.lower() in hay.lower():
                return profile
        return None

    def guess_profile_by_filename(self, filename: str) -> str | None:
        if not filename:
            return None
        for pat, profile in self.filename_profile_map.items():
            try:
                if re.search(pat, filename, re.IGNORECASE):
                    return profile
            except re.error:
                if str(pat).lower() in filename.lower():
                    return profile
        return None


def load_config(path: Path | None = None) -> Config:
    path = path or (APP_DIR / "config.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return Config(data, path.parent.resolve(), path.resolve())


# 单例：全应用共享一个 cfg
_CFG: Config | None = None


def get_cfg() -> Config:
    global _CFG
    if _CFG is None:
        _CFG = load_config()
    return _CFG
