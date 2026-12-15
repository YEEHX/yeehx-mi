"""Named model connections and immutable, private per-task configuration snapshots.

There is deliberately no local-to-online fallback. A snapshot references a 0600
file, so task APIs and logs never contain a credential.
"""
from __future__ import annotations
import copy
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from app.config import get_cfg, _write_private_json, mask_secret, _SETTINGS_LOCK
from functools import wraps

PURPOSES = {'tagging': '素材打标', 'reference': '图片找素材', 'search': '搜索理解／标签整理',
            'ocr': '画面文字', 'transcription': '语音转写', 'embedding': '含义相似搜索'}
ID = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')


def connection_display_name(provider, base_url):
    """Name an imported connection from its address, without changing its identity."""
    parsed = urlsplit(base_url)
    host = parsed.hostname or '服务'
    if 'mimo' in host or host.endswith('xiaomimimo.com'):
        return '小米 MiMo'
    if provider == 'local':
        local = host in {'localhost', '127.0.0.1', '::1'}
        prefix = '本机' if local else host
        if parsed.port == 11434:
            return prefix + ' Ollama'
        if parsed.port == 1234:
            return prefix + ' LM Studio'
        return prefix + ('模型服务' if local else '')
    return host


def _model_labels(raw, models):
    if not isinstance(raw, dict) or len(raw) > 5000:
        raise ValueError('模型显示名称无效')
    return {model: str(raw[model]).strip()[:100] for model in models
            if isinstance(raw.get(model), str) and raw[model].strip()}



def _locked(function):
    @wraps(function)
    def invoke(*args, **kwargs):
        with _SETTINGS_LOCK:
            return function(*args, **kwargs)
    return invoke

class SettingsConflict(ValueError):
    pass


def _names(values):
    if not isinstance(values, list) or len(values) > 5000:
        raise ValueError('模型列表无效')
    return list(dict.fromkeys(str(v).strip() for v in values if isinstance(v, str) and 0 < len(v.strip()) <= 200))


def _list_failure(error, api_key, base_url=""):
    diagnostic = str(error or '获取模型列表失败')
    if api_key:
        diagnostic = diagnostic.replace(api_key, '[已隐藏]')
    diagnostic = re.sub(r'(?i)(bearer\s+)\S+', r'\1[已隐藏]', diagnostic)[:2000]
    lower = diagnostic.lower()
    if re.search(r'\b(401|403)\b', lower) or 'unauthoriz' in lower or 'forbidden' in lower:
        message = '服务拒绝访问，请检查密钥和访问权限'
    elif 'timeout' in lower or 'timed out' in lower:
        message = '获取列表超时，请检查服务是否正常后重试'
    elif re.search(r'\b404\b', lower):
        message = '未找到模型列表接口，请检查服务地址'
    elif any(text in lower for text in ('connection refused', 'errno 61', 'errno 111', 'winerror 10061')):
        endpoint = urlsplit(base_url)
        if endpoint.hostname in {'localhost', '127.0.0.1', '::1'}:
            service = 'LM Studio' if endpoint.port == 1234 else 'Ollama' if endpoint.port == 11434 else '模型服务'
            port = f'（端口 {endpoint.port}）' if endpoint.port else ''
            message = f'无法连接本机 {service}，请确认本地服务已启动{port}'
        else:
            message = '服务拒绝连接，请确认服务已启动、地址和端口正确'
    else:
        message = '连接失败，请检查服务是否启动或地址是否正确'
    return message, diagnostic


def _ensure_catalog(cfg):
    """Import existing choices once, without probing or claiming capabilities.

    Missing routes were legacy defaults; explicit null means intentionally unset.
    """
    rows, routes = copy.deepcopy(cfg.connections), copy.deepcopy(cfg.model_routes)
    changed = False
    for row in rows:
        if row.get('name') in {'原有本地连接', '原有在线连接', '原有含义模型连接'}:
            row['name'] = connection_display_name(row['provider'], row['base_url'])
            changed = True
        if 'models' not in row:
            known = [row.get('model', '')] + [r.get('model', '') for r in routes.values()
                if isinstance(r, dict) and r.get('connection_id') == row.get('id')]
            row.update(models=_names(known), models_source='imported', models_updated_at=None, unlisted_models=[])
            changed = True

    def imported(provider, base, key, model, preferred, name):
        found = next((c for c in rows if c['provider'] == provider and c['base_url'].rstrip('/') == base.rstrip('/')
            and c.get('api_key', '') == key), None)
        if found:
            if model not in found['models']:
                found['models'].append(model)
                found['models_source'] = 'imported'
            return found
        ident = preferred
        if any(c['id'] == ident for c in rows):
            ident += '_' + hashlib.sha256((base + model).encode()).hexdigest()[:12]
        row = {'id': ident, 'name': connection_display_name(provider, base), 'provider': provider, 'base_url': base.rstrip('/'),
            'api_key': key, 'model': model, 'models': [model], 'models_source': 'imported',
            'models_updated_at': None, 'unlisted_models': []}
        rows.append(row)
        return row

    if any(p not in routes for p in PURPOSES):
        # Also retain the inactive saved local/online choice for later selection.
        for provider, base, key, model in [
            ('local', cfg.local_base_url, cfg.local_api_key, cfg.local_model),
            ('api', cfg.api_base_url, cfg.remote_api_key, cfg.api_model),
        ]:
            if base and model:
                imported(provider, base, key, model, 'imported_' + provider,
                    '原有本地连接' if provider == 'local' else '原有在线连接')
    for purpose in PURPOSES:
        if purpose in routes:
            continue
        changed = True
        routes[purpose] = None
        if purpose == 'embedding':
            from app.ai import embeddings
            profile = embeddings.embedding_profile(cfg)
            model, base, provider = profile['model'], profile['base_url'], profile['provider']
            key = embeddings.resolve_embedding_api_key(cfg, profile=profile)
            ident, name = 'imported_embedding', '原有含义模型连接'
        else:
            model = cfg.transcription_model if purpose == 'transcription' else cfg.model
            base, provider, key = cfg.base_url, cfg.provider, cfg.api_key
            ident = 'imported_' + provider
            name = '原有本地连接' if provider == 'local' else '原有在线连接'
        if model and base:
            row = imported(provider, base, key, model, ident, name)
            routes[purpose] = {'connection_id': row['id'], 'model': model}
    if changed:
        cfg.save_model_settings({'connections': rows, 'model_routes': routes})


def _revision(cfg):
    data = json.dumps([cfg.connections, cfg.model_routes], ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


@_locked
def public_settings(cfg=None):
    cfg = cfg or get_cfg()
    _ensure_catalog(cfg)
    rows = []
    for row in cfg.connections:
        c = copy.deepcopy(row)
        key = c.pop('api_key', '')
        c.update(api_key='', api_key_configured=bool(key), api_key_hint=mask_secret(key))
        rows.append(c)
    return {'connections': rows, 'routes': copy.deepcopy(cfg.model_routes),
            'purposes': PURPOSES, 'revision': _revision(cfg)}

def validate_connection(raw, existing=None):
    if not isinstance(raw, dict):
        raise ValueError("连接内容必须是一组设置")
    existing = existing or {}
    ident = str(raw.get('id') or '').strip()
    if not ID.fullmatch(ident):
        raise ValueError('连接标识无效')
    name = str(raw.get('name') or '').strip()[:80]
    if not name:
        raise ValueError('请给连接起一个名字')
    provider = str(raw.get('provider') or 'local')
    if provider not in {'local', 'api'}:
        raise ValueError('连接类型必须是本地或在线')
    base_url = str(raw.get('base_url') or '').strip().rstrip('/')
    parsed = urlsplit(base_url)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('请输入有效的 HTTP/HTTPS 服务地址，密钥请放在密钥框')
    # "local" is an explicit privacy boundary: never send to a public endpoint.
    if provider == 'local':
        from app.ai.provenance import _local_endpoint
        import ipaddress
        try:
            private = ipaddress.ip_address(parsed.hostname).is_private
        except ValueError:
            private = parsed.hostname.endswith('.local')
        if not (_local_endpoint(base_url) or private):
            raise ValueError('本地连接只接受本机或局域网地址；公网服务请选择在线')
    key = '' if raw.get('clear_api_key') else str(raw.get('api_key') or existing.get('api_key') or '')
    return {'id': ident, 'name': name, 'provider': provider, 'base_url': base_url,
            'api_key': key, 'model': str(raw.get('model') or '').strip()[:200]}


@_locked
def save_settings(payload):
    cfg = get_cfg()
    _ensure_catalog(cfg)
    if payload.get('revision') and payload['revision'] != _revision(cfg):
        raise SettingsConflict('AI 设置已在其他窗口更新，请重新载入后修改；当前草稿仍保留')
    raw_connections = payload.get('connections', cfg.connections)
    if not isinstance(raw_connections, list) or len(raw_connections) > 40:
        raise ValueError('最多保存 40 组连接')
    old = {c['id']: c for c in cfg.connections}
    rows = []
    for raw in raw_connections:
        existing = old.get(raw.get('id')) if isinstance(raw, dict) else None
        row = validate_connection(raw, existing)
        previous = existing or {}
        models = _names(raw.get('models', previous.get('models', [])))
        if set(models) - set(previous.get('models', [])):
            raise ValueError('只能选择已保存的模型；请先保存连接，再获取模型列表')
        endpoint_changed = existing and any(row[k] != existing[k] for k in ('provider', 'base_url'))
        if endpoint_changed:
            models = []
            row['model'] = ''
        if row['model'] and row['model'] not in models:
            raise ValueError('默认模型不在已保存列表中，请先获取模型列表或重新选择')
        row.update(models=models, models_source='none' if endpoint_changed else previous.get('models_source', 'none'),
            models_updated_at=None if endpoint_changed else previous.get('models_updated_at'),
            unlisted_models=[m for m in previous.get('unlisted_models', []) if m in models],
            model_labels=_model_labels(raw.get('model_labels', previous.get('model_labels', {})), models))
        rows.append(row)
    by = {r['id']: r for r in rows}
    if len(by) != len(rows):
        raise ValueError('连接标识不能重复')
    route_updates = payload.get('routes', {})
    if not isinstance(route_updates, dict) or set(route_updates) - PURPOSES.keys():
        raise ValueError('模型用途无效')
    routes = {**cfg.model_routes, **route_updates}
    cleaned = {purpose: None for purpose in PURPOSES}
    for purpose, route in routes.items():
        if route is not None and not isinstance(route, dict):
            raise ValueError('模型用途必须指定连接和模型')
        if not route or not route.get('connection_id'):
            continue
        ident = str(route.get('connection_id'))
        if ident not in by:
            raise ValueError(f'{PURPOSES[purpose]}仍引用被删除的连接，请先改选或明确设为未配置')
        model = str(route.get('model') or by[ident]['model']).strip()[:200]
        if model not in by[ident]['models']:
            raise ValueError(f'{PURPOSES[purpose]}的模型不在保存列表中，请先改选或明确设为未配置')
        # A connection created in this request has not yet been saved/probed.
        if ident not in old:
            raise ValueError('请先保存新连接，再获取模型列表并分配用途')
        cleaned[purpose] = {'connection_id': ident, 'model': model}
    cfg.save_model_settings({'connections': rows, 'model_routes': cleaned})
    return public_settings(cfg)


def refresh_models(connection_id, revision=None):
    """Network runs outside the settings lock; stale replies cannot rewrite edits."""
    from app.ai import vision
    with _SETTINGS_LOCK:
        cfg = get_cfg()
        _ensure_catalog(cfg)
        if revision and revision != _revision(cfg):
            raise SettingsConflict('连接设置已在其他窗口更新，请重新载入后获取列表')
        row = next((c for c in cfg.connections if c['id'] == connection_id), None)
        if row is None:
            raise ValueError('请先保存连接，再获取模型列表')
        before = copy.deepcopy(row)
        probe = _connection_config(before, cfg=cfg)
    try:
        ok, names, error = vision.list_models(probe)
    except Exception as exc:
        ok, names, error = False, [], str(exc)
    if not ok:
        error, diagnostic = _list_failure(error, probe.api_key, probe.base_url)
        return {'ok': False, 'error': error, 'diagnostic': diagnostic, 'models': before['models'],
            'note': '获取失败，已保存的模型列表未改变'}
    fetched = _names(names)
    if not fetched:
        return {'ok': False, 'error': '服务返回空模型列表，已保留原列表', 'models': before['models']}
    with _SETTINGS_LOCK:
        cfg = get_cfg()
        current = next((c for c in cfg.connections if c['id'] == connection_id), None)
        if current != before:
            raise SettingsConflict('获取期间连接已被修改或删除，未保存旧响应；请重新获取')
        referenced = [r['model'] for r in cfg.model_routes.values() if r and r['connection_id'] == connection_id]
        if current.get('model'):
            referenced.append(current['model'])
        missing = [m for m in dict.fromkeys(referenced) if m not in fetched]
        updated = {**current, 'models': fetched + missing, 'models_source': 'fetched',
            'models_updated_at': time.time(), 'unlisted_models': missing,
            'model_labels': _model_labels(current.get('model_labels', {}), fetched + missing)}
        rows = [updated if c['id'] == connection_id else c for c in cfg.connections]
        cfg.save_model_settings({'connections': rows})
        return {'ok': True, 'models': updated['models'], 'fetched_count': len(fetched),
            'unlisted_count': len(missing), 'settings': public_settings(cfg),
            'note': '模型列表已保存；列表不代表视觉或转写能力。仍在使用但本次未返回的模型已保留并标注。'}


@_locked
def saved_config(payload):
    cfg = get_cfg()
    _ensure_catalog(cfg)
    if payload.get('revision') and payload['revision'] != _revision(cfg):
        raise SettingsConflict('连接设置已在其他窗口更新，请重新载入后测试')
    ident = str(payload.get('connection_id') or '')
    row = next((c for c in cfg.connections if c['id'] == ident), None)
    if row is None:
        raise ValueError('请先保存连接，再选择已保存的模型')
    model = str(payload.get('model') or row.get('model') or '')
    if model not in row.get('models', []):
        raise ValueError('模型不在已保存列表中，请先获取模型列表')
    return _connection_config(row, model, cfg)


@_locked
def register_prepared_embedding(base_url, model, provider='local', api_key='', cfg=None):
    """Register a model explicitly prepared by the local setup workflow."""
    if provider != 'local':
        raise ValueError('自动准备只支持本地模型；在线连接请在设置中保存并选择')
    cfg = cfg or get_cfg()
    _ensure_catalog(cfg)
    ident = 'prepared_embedding_' + hashlib.sha256(base_url.encode()).hexdigest()[:12]
    previous = next((c for c in cfg.connections if c['id'] == ident), None)
    row = validate_connection({'id': ident, 'name': '本地含义模型', 'provider': provider,
        'base_url': base_url, 'api_key': api_key, 'model': model}, previous)
    row.update(models=_names([*(previous or {}).get('models', []), model]), models_source='prepared',
        models_updated_at=time.time(), unlisted_models=[],
        model_labels=copy.deepcopy((previous or {}).get('model_labels', {})))
    rows = [c for c in cfg.connections if c['id'] != ident] + [row]
    routes = {**cfg.model_routes, 'embedding': {'connection_id': ident, 'model': model}}
    cfg.save_model_settings({'connections': rows, 'model_routes': routes})
    return public_settings(cfg)

def _connection_config(raw, model='', cfg=None):
    cfg = copy.copy(cfg or get_cfg())
    cfg.base_url, cfg.api_key = raw['base_url'], raw.get('api_key') or ''
    cfg.provider = raw['provider']
    cfg.local_api_key = cfg.remote_api_key = cfg.api_key
    cfg.model = model or raw.get('model') or ''
    cfg.transcription_model = cfg.model
    cfg.embedding_base_url, cfg.embedding_api_key = cfg.base_url, cfg.api_key
    cfg.embedding_model, cfg.embedding_provider = cfg.model, cfg.provider
    cfg.embedding_follow_vision = False
    return cfg


@_locked
def config_for(purpose, snapshot=None, cfg=None):
    if purpose not in PURPOSES:
        raise ValueError('模型用途无效')
    cfg = cfg or get_cfg()
    if snapshot:
        ident = str(snapshot.get('id') or '')
        if not re.fullmatch(r'[0-9a-f]{64}', ident) or snapshot.get('purpose') != purpose:
            raise ValueError('任务模型快照无效；未改用当前模型')
        path = cfg.out_dir / 'model_snapshots' / f'{ident}.json'
        if not path.is_file():
            raise ValueError('任务原有模型快照缺失；请核对配置后新建任务')
        data = path.read_bytes()
        # Older Windows writers converted the canonical LF document to CRLF.
        if (hashlib.sha256(data).hexdigest() != ident
                and hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest() != ident):
            raise ValueError('任务模型快照已变化；未改用当前模型')
        saved = json.loads(data)
        fixed = _connection_config(saved, saved['model'], cfg)
        fixed.timeout, fixed.temperature = saved['timeout'], saved['temperature']
        if purpose == 'embedding':
            fixed.embedding_timeout = saved['timeout']
        fixed.connection_name = saved.get('name', '')
        return fixed
    _ensure_catalog(cfg)
    route = cfg.model_routes.get(purpose)
    if not route:
        raise ValueError(f'尚未配置{PURPOSES[purpose]}，请在设置中选择已保存的连接与模型')
    row = next((c for c in cfg.connections if c['id'] == route['connection_id']), None)
    if row is None or route.get('model') not in row.get('models', []):
        raise ValueError('所选连接或模型不在保存列表中；请在设置中重新选择')
    fixed = _connection_config(row, route['model'], cfg)
    fixed.connection_name = row['name']
    return fixed


@_locked
def snapshot_for(purpose, cfg=None):
    cfg = cfg or get_cfg()
    fixed = config_for(purpose, cfg=cfg)
    data = {'base_url': fixed.base_url, 'api_key': fixed.api_key, 'provider': fixed.provider,
            'model': fixed.model, 'timeout': fixed.embedding_timeout if purpose == 'embedding' else fixed.timeout, 'temperature': fixed.temperature,
            'name': fixed.connection_name}
    encoded = (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode()
    ident = hashlib.sha256(encoded).hexdigest()
    path = cfg.out_dir / 'model_snapshots' / f'{ident}.json'
    if not path.exists():
        _write_private_json(path, data)
    return {'id': ident, 'purpose': purpose, 'provider': fixed.provider,
            'model': fixed.model, 'connection_name': fixed.connection_name}
