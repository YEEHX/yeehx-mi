"""Pixel, file safety and durable task acceptance for local reference preparation."""
from __future__ import annotations

import csv
import hashlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app import db, tasks
from app.core import safe_output
from app.export import reference_spec as jobs
from app.media import reference_spec as media


def make_image(path, size=(800, 600), mode='RGB'):
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new(mode, size, (97, 135, 183, 125) if mode == 'RGBA' else (97, 135, 183))
    image.save(path)
    image.close()
    return path


def run_job(info):
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (info['task_id'],)).fetchone())
    tasks.MANAGER._run_task(task)
    return jobs.result(info['job_id'])


@pytest.fixture(autouse=True)
def setup(isolated_job_modules, monkeypatch):
    # This suite explicitly drives _run_task, so it cannot share its queue with
    # the application pumps started by other modules' live TestClients.
    private_db, private_tasks, private_jobs = isolated_job_modules(jobs)
    module = sys.modules[__name__]
    for name, value in (("db", private_db), ("tasks", private_tasks), ("jobs", private_jobs)):
        monkeypatch.setattr(module, name, value)


def test_four_views_png_crop_is_exact_and_source_unchanged(tmp_path):
    a = np.random.default_rng(7).integers(0, 256, (724, 2172, 3), dtype=np.uint8)
    src = tmp_path / '四视图.png'
    Image.fromarray(a).save(src)
    before = media.sha256(src)
    cfg = media.SpecConfig(format='PNG')
    out = tmp_path / 'four.png'
    result = media.convert(src, out, cfg)
    assert result['new_size'] == [2172, 905]
    assert result['padding'] == {'left': 0, 'right': 0, 'top': 90, 'bottom': 91}
    with Image.open(out) as im:
        assert np.array_equal(np.array(im.crop(tuple(result['subject_box']))), a)
    assert result['pixel_check'] and result['png_readback_check']
    assert media.sha256(src) == before


@pytest.mark.parametrize('padding,color', [('black', '#000000'), ('white', '#ffffff'), ('edge', '#6187b7')])
def test_padding_colors_and_subject_integrity(tmp_path, padding, color):
    src = make_image(tmp_path / 'wide.png', (900, 200))
    result = media.convert(src, tmp_path / 'out.png', media.SpecConfig(format='PNG', padding=padding))
    assert result['padding_color'] == color
    assert result['pixel_check'] and result['png_readback_check']


@pytest.mark.parametrize('mode,size',[('RGB',(1,1)),('RGB',(1,40)),('RGB',(40,1)),('RGB',(33,40)),('RGBA',(33,40))])
def test_edge_only_sampling_matches_full_image_edge_mean(mode,size):
    channels=4 if mode=='RGBA' else 3
    values=np.random.default_rng(12).integers(0,256,(*size[::-1],channels),dtype=np.uint8)
    image=Image.fromarray(values)
    edges=np.concatenate((values[0],values[-1],values[1:-1,0],values[1:-1,-1]),axis=0)
    rgb=edges[:,:3].astype(float)
    expected=np.rint(np.average(rgb,axis=0,weights=edges[:,3]) if channels==4 else rgb.mean(axis=0)).astype(int)
    assert media._border_color(image,'edge')==tuple(expected)


def test_strip_pixel_check_detects_a_single_changed_pixel():
    subject=Image.new('RGB',(1800,500),'orange')
    canvas=Image.new('RGB',(1900,600),'black');canvas.paste(subject,(50,50))
    box=(50,50,1850,550)
    assert media.subject_pixels_match(canvas,subject,box)
    canvas.putpixel((900,305),(0,0,0))
    assert not media.subject_pixels_match(canvas,subject,box)


def test_six_thousand_pixel_jpg_fits_complete_canvas(tmp_path):
    src = make_image(tmp_path / 'large.jpg', (6400, 1200))
    before = media.sha256(src)
    out = tmp_path / 'out.jpg'
    row = media.convert(src, out, media.SpecConfig())
    assert max(row['new_size']) <= 4096
    assert .4 <= row['ratio'] <= 2.5
    assert row['file_size'] < 30_000_000
    assert row['jpeg_quality'] == 92 and row['png_readback_check'] is None
    assert media.sha256(src) == before


def test_small_image_padded_without_upscaling(tmp_path):
    src = make_image(tmp_path / 'tiny.png', (120, 70))
    row = media.convert(src, tmp_path / 'out.png', media.SpecConfig(format='PNG'))
    assert row['subject_size'] == [120, 70]
    assert min(row['new_size']) >= 300


def test_orientation_is_applied_once_and_normalized(tmp_path):
    src = tmp_path / 'orientation.jpg'
    exif = Image.Exif(); exif[274] = 6
    Image.new('RGB', (700, 400), 'orange').save(src, exif=exif)
    cfg = media.SpecConfig(format='PNG', strip_private_metadata=False)
    assert media.inspect_image(src, cfg)['original_size'] == [400, 700]
    row = media.convert(src, tmp_path / 'out.png', cfg)
    assert row['original_size'] == [400, 700]
    with Image.open(tmp_path / 'out.png') as im:
        assert im.size == (400, 700)
        assert im.getexif().get(274) in (None, 1)


def test_privacy_switch_drops_gps_but_can_preserve_supported_exif(tmp_path):
    src = tmp_path / 'gps.jpg'
    exif = Image.Exif(); exif[34853] = {1: 'N', 2: (30., 0., 0.), 3: 'E', 4: (114., 0., 0.)}
    Image.new('RGB', (800, 600)).save(src, exif=exif)
    for strip in (True, False):
        dest = tmp_path / f'{strip}.png'
        media.convert(src, dest, media.SpecConfig(format='PNG', strip_private_metadata=strip))
        with Image.open(dest) as im:
            assert bool(im.getexif().get(34853)) == (not strip)


def test_alpha_never_silently_flattened(tmp_path):
    src = make_image(tmp_path / 'alpha.png', (700, 400), 'RGBA')
    with pytest.raises(ValueError, match='透明'):
        media.inspect_image(src, media.SpecConfig())
    row = media.convert(src, tmp_path / 'out.png', media.SpecConfig(format='PNG'))
    with Image.open(tmp_path / 'out.png') as im:
        assert im.mode == 'RGBA' and np.array(im)[:, :, 3].min() == 125
    assert row['png_readback_check']


def test_multiframe_and_high_bit_depth_rejected(tmp_path):
    first, second = Image.new('RGB', (400, 400)), Image.new('RGB', (400, 400), 'red')
    first.save(tmp_path / 'pages.tif', save_all=True, append_images=[second])
    with pytest.raises(ValueError, match='多页'):
        media.inspect_image(tmp_path / 'pages.tif', media.SpecConfig())
    Image.fromarray(np.ones((400, 400), dtype=np.uint16)*65000).save(tmp_path / '16bit.tif')
    with pytest.raises(ValueError, match='高位深'):
        media.inspect_image(tmp_path / '16bit.tif', media.SpecConfig())


def test_only_explicit_mpo_thumbnail_is_safe_auxiliary_frame():
    from types import SimpleNamespace
    primary = {'Attribute': {'MPType': 'Baseline MP Primary Image'}}
    thumbnail = {'Attribute': {'MPType': 'Large Thumbnail (VGA Equivalent)', 'DependentChildImageFlag': True}}
    image = SimpleNamespace(format='MPO', mpinfo={45058: [primary, thumbnail]})
    assert media._thumbnail_bundle(image)
    image.mpinfo[45058][1] = {'Attribute': {'MPType': 'Undefined', 'DependentChildImageFlag': True}}
    assert not media._thumbnail_bundle(image)


@pytest.mark.parametrize('change', [{'jpeg_quality':91}, {'max_bytes':float('inf')}, {'min_ratio':.5,'pad_min_ratio':.4}, {'padding':'blur'}, {'format':'WEBP'}])
def test_invalid_config_is_rejected(change):
    with pytest.raises(ValueError):
        media.SpecConfig.from_dict(change)


def test_size_limit_never_reduces_quality_below_92(tmp_path):
    src = tmp_path / 'noisy.png'
    Image.fromarray(np.random.default_rng(1).integers(0, 256, (700, 1000, 3), dtype=np.uint8)).save(src)
    cfg = media.SpecConfig(max_bytes=90_000, jpeg_quality=92)
    row = media.convert(src, tmp_path / 'out.jpg', cfg)
    assert row['file_size'] < 90_000 and row['jpeg_quality'] == 92
    assert max(row['new_size']) < 1000 and row['size_reduction_passes'] > 0


def test_recursive_selection_excludes_generated_and_deduplicates(tmp_path):
    src = make_image(tmp_path / 'a.png')
    make_image(tmp_path / 'a_AI规格.png')
    make_image(tmp_path / 'nested' / 'b.png')
    make_image(tmp_path / 'nested' / 'b_AI规格_1.png')
    doc = jobs.preflight(paths=[str(src)], folder=str(tmp_path), recursive=True)
    assert doc['total'] == doc['valid'] == 2
    assert {r['name'] for r in doc['rows']} == {'a.png', 'b.png'}


def test_cross_folder_same_names_default_and_shared_target(tmp_path):
    sources = [make_image(tmp_path / part / '相同.jpg') for part in ('a', 'b')]
    before = [media.sha256(p) for p in sources]
    for shared in (False, True):
        out = tmp_path / 'output'; out.mkdir(exist_ok=True)
        pre = jobs.preflight(paths=list(map(str, sources)), output_dir=str(out) if shared else '')
        info = jobs.start(pre['preflight_id'])
        assert jobs.start(pre['preflight_id']) == info  # Admission is idempotent.
        result = run_job(info)
        assert result['task']['status'] == 'done'
        paths = [Path(r['output_path']) for r in result['rows']]
        assert len(set(paths)) == 2 and all(p.is_file() for p in paths)
        assert {p.name for p in paths} == ({'相同_AI规格.jpg', '相同_AI规格_1.jpg'} if shared else {'相同_AI规格.jpg'})
    assert [media.sha256(p) for p in sources] == before


def test_one_bad_file_does_not_stop_others_and_checklist_is_explicit(tmp_path):
    good = make_image(tmp_path / 'good.png')
    bad = tmp_path / 'bad.jpg'; bad.write_bytes(b'not an image')
    pre = jobs.preflight(paths=[str(good), str(bad)])
    result = run_job(jobs.start(pre['preflight_id']))
    assert result['task']['status'] == 'partial'
    assert [r['status'] for r in result['rows']] == ['done', 'failed']
    assert '无法识别这张图片' in result['rows'][1]['error']
    assert 'cannot identify image file' not in result['rows'][1]['error']
    assert result['csv_path'] is None
    assert not list(jobs._file(result['job_id']).parent.glob('*.csv'))
    report = jobs.write_csv(result['job_id'])
    with report.open(encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2 and rows[1]['结果'] == 'failed' and rows[1]['错误']
    # Repeated explicit requests reuse the unchanged file, not just its name.
    before = report.stat()
    assert jobs.write_csv(result['job_id']) == report
    assert report.stat().st_mtime_ns == before.st_mtime_ns
    assert report.stat().st_ino == before.st_ino
    assert len(list(report.parent.glob('*.csv'))) == 1


def test_cancel_and_resume_never_create_or_update_optional_checklist(tmp_path):
    src = make_image(tmp_path / 'cancel.jpg')
    info = jobs.start(jobs.preflight(paths=[str(src)])['preflight_id'])
    assert jobs.result(info['job_id'])['csv_path'] is None
    stopped = jobs.cancel(info['job_id'])
    assert stopped['task']['status'] == 'cancelled'
    assert stopped['rows'][0]['status'] == 'cancelled'
    assert stopped['csv_path'] is None
    report = jobs.write_csv(info['job_id'])
    contents = report.read_bytes()
    assert 'cancelled' in contents.decode('utf-8-sig')
    jobs.resume(info['job_id'])
    result = run_job(info)
    assert result['task']['status'] == 'done'
    assert len(list(tmp_path.glob('*_AI规格.jpg'))) == 1
    assert report.read_bytes() == contents  # Existing reports are untouched automatically.
    assert jobs.write_csv(info['job_id']) == report
    with report.open(encoding='utf-8-sig') as f:
        assert list(csv.DictReader(f))[0]['结果'] == 'done'
    assert len(list(report.parent.glob('*.csv'))) == 1


def test_replay_after_publication_reuses_verified_output(tmp_path):
    src = make_image(tmp_path / 'recovery.jpg')
    info = jobs.start(jobs.preflight(paths=[str(src)])['preflight_id'])
    result = run_job(info)
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (info['task_id'],)).fetchone())
    jobs._handler(task, result['rows'][0]['item_key'])
    assert len(list(tmp_path.glob('*_AI规格.jpg'))) == 1
    assert jobs.result(info['job_id'])['rows'][0]['recovered'] is True
    assert jobs.result(info['job_id'])['csv_path'] is None


def test_source_change_after_preflight_never_exports(tmp_path):
    src = make_image(tmp_path / 'changed.png')
    info = jobs.start(jobs.preflight(paths=[str(src)])['preflight_id'])
    Image.new('RGB', (900, 800), 'red').save(src)
    result = run_job(info)
    assert result['task']['status'] == 'failed'
    assert not list(tmp_path.glob('*_AI规格.*'))
    assert result['csv_path'] is None


def test_concurrent_no_replace_and_symlink_protection(tmp_path):
    src = tmp_path / 'source.jpg'; src.write_bytes(b'original')
    target = tmp_path / 'same.jpg'; target.symlink_to(src)
    barrier = threading.Barrier(2)
    def worker(n):
        def produce(path):
            path.write_bytes(str(n).encode()); barrier.wait(timeout=5); return {}
        return safe_output.publish_copy(src, target, produce, lambda *_: None)[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(worker, (1, 2)))
    assert {p.name for p in outputs} == {'same_1.jpg', 'same_2.jpg'}
    assert src.read_bytes() == b'original' and target.is_symlink()


def test_cancel_during_encode_never_publishes_partial(tmp_path, monkeypatch):
    src = make_image(tmp_path / 'mid.jpg')
    info = jobs.start(jobs.preflight(paths=[str(src)])['preflight_id'])
    def interrupt(source, staging, cfg, checkpoint):
        staging.write_bytes(b'partial')
        tasks.cancel_task(info['task_id'])
        checkpoint()
    monkeypatch.setattr(media, 'convert', interrupt)
    result = run_job(info)
    assert result['task']['status'] == 'cancelled'
    assert not list(tmp_path.glob('*_AI规格.*'))
    assert not list(tmp_path.glob('.miying-reference-*'))
    assert result['csv_path'] is None


def test_checklist_api_only_writes_after_explicit_request(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import reference_spec as routes
    monkeypatch.setattr(routes, "jobs", jobs)
    router = routes.router
    from app.core import osplat
    app = FastAPI(); app.include_router(router)
    client = TestClient(app)
    info = jobs.start(jobs.preflight(paths=[str(make_image(tmp_path / 'api.png'))])['preflight_id'])
    result = run_job(info)
    url = '/api/reference-spec/job/' + info['job_id']
    shown = []
    monkeypatch.setattr(osplat, 'reveal', shown.append)
    assert client.get(url).json()['csv_path'] is None
    assert client.post(url + '/reveal', json={'item_key': result['rows'][0]['item_key']}).status_code == 200
    assert client.get(url).json()['csv_path'] is None
    response = client.post(url + '/reveal', json={'csv': True})
    assert response.status_code == 200
    report = Path(response.json()['path'])
    assert report == shown[-1] and response.json()['size_bytes'] == report.stat().st_size
    before = report.stat().st_mtime_ns
    download = client.get(url + '/csv')
    assert download.status_code == 200 and download.content == report.read_bytes()
    assert report.stat().st_mtime_ns == before
    assert len(list(report.parent.glob('*.csv'))) == 1


def test_tool_presets_and_route_validation(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import reference_spec as routes
    monkeypatch.setattr(routes, "jobs", jobs)
    router = routes.router
    app = FastAPI(); app.include_router(router)
    client = TestClient(app)
    data = client.get('/api/reference-spec/presets').json()
    assert data['defaults']['min_short_edge'] == 300 and data['defaults']['max_long_edge'] == 4096
    assert data['presets'][0]['verified_at'] == '2026-10-11'
    assert client.post('/api/reference-spec/preflight', json={'config':{'jpeg_quality': 80}}).status_code == 400
    assert client.get('/api/reference-spec/job/not-an-id').status_code == 400
