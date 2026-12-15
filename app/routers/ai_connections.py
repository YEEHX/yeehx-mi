"""Settings-only explicit named connection editing and capability probes."""
from fastapi import APIRouter, Body, HTTPException
from app.ai import connections, capabilities

router = APIRouter(prefix='/api/settings/ai', tags=['AI settings'])


@router.get('')
def read():
    return connections.public_settings()


@router.post('')
def save(payload: dict = Body(...)):
    try:
        return {'ok': True, **connections.save_settings(payload)}
    except connections.SettingsConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post('/models')
def models(payload: dict = Body(...)):
    try:
        return connections.refresh_models(str(payload.get('connection_id') or ''), payload.get('revision'))
    except connections.SettingsConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post('/test')
def test(payload: dict = Body(...)):
    try:
        cfg = connections.saved_config(payload)
        purpose = str(payload.get('purpose') or 'tagging')
        if purpose == 'embedding':
            from app.ai import embeddings
            result = embeddings.embed_texts(['觅影连接能力测试'], cfg)
            return {'ok': result['ok'], 'purpose': purpose, 'model': cfg.model,
                    'error': result.get('error'), 'dimension': result.get('dimension'),
                    'sends_library_media': False}
        return capabilities.test_purpose(cfg, purpose)
    except connections.SettingsConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc
