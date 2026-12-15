"""Audio metadata comes from the existing header probe, without decoding/proxies."""
from types import SimpleNamespace
import subprocess

import pytest

from app.media import frames


@pytest.mark.parametrize('audio,expected', [
    ('Stream #0:1: Audio: aac, 48000 Hz, stereo, fltp',
     {'has_audio': True, 'audio_sources': 1, 'audio_rate': 48000, 'audio_channels': 2}),
    ('Stream #0:1: Audio: pcm_s24le, 96000 Hz, 6 channels, s32',
     {'has_audio': True, 'audio_sources': 1, 'audio_rate': 96000, 'audio_channels': 6}),
    ('Stream #0:1: Audio: aac, 48000 Hz, 5.1(side), fltp',
     {'has_audio': True, 'audio_sources': 1, 'audio_rate': 48000, 'audio_channels': 6}),
    ('Stream #0:1: Audio: aac, 48000 Hz, mono\nStream #0:2: Audio: aac, 48000 Hz, stereo',
     {'has_audio': True, 'audio_sources': 2, 'audio_rate': 48000}),
    ('Stream #0:1: Audio: aac, 48000 Hz, mono\nStream #0:2: Audio: aac, 44100 Hz, mono',
     {'has_audio': True, 'audio_sources': 2}),
    ('Stream #0:1: Audio: unknown, channels not reported',
     {'has_audio': True, 'audio_sources': 1}),
    ('', {'has_audio': False, 'audio_sources': 0}),
])
def test_audio_fields_reuse_one_header_probe(tmp_path, monkeypatch, audio, expected):
    source = tmp_path / 'audio.mov'; source.write_bytes(b'probe-fixture')
    calls = []
    def run(command, **_):
        calls.append(command)
        return SimpleNamespace(stderr='Duration: 00:00:02.00\nStream #0:0: Video: h264, 640x360, 25 fps,\n'+audio)
    monkeypatch.setattr(frames.cancellation, 'run', run)
    monkeypatch.setattr(frames, '_video_info_avfoundation', lambda _: pytest.fail('no second probe'))
    info = frames.video_info(source)
    assert {k: v for k, v in info.items() if k.startswith('audio_') or k == 'has_audio'} == expected
    assert len(calls) == 1 and '-i' in calls[0]


def test_unreadable_header_does_not_claim_no_audio(tmp_path, monkeypatch):
    source = tmp_path / 'unknown.mov'; source.write_bytes(b'unknown')
    monkeypatch.setattr(frames.cancellation, 'run', lambda *a, **k: SimpleNamespace(stderr='error reading header'))
    monkeypatch.setattr(frames, '_video_info_avfoundation', lambda _: {})
    assert 'has_audio' not in frames.video_info(source)


def test_real_stereo_video_audio_probe_keeps_original(tmp_path):
    source = tmp_path / 'stereo.mov'
    subprocess.run([frames.ffmpeg_exe(), '-v', 'error', '-f', 'lavfi', '-i',
                    'color=c=black:s=32x32:r=10:d=0.4', '-f', 'lavfi', '-i',
                    'anullsrc=r=48000:cl=stereo', '-shortest', '-c:v', 'mpeg4',
                    '-c:a', 'aac', str(source)], check=True, capture_output=True, timeout=30)
    original = source.read_bytes()
    info = frames.video_info(source)
    assert info['has_audio'] is True
    assert (info['audio_sources'], info['audio_channels'], info['audio_rate']) == (1, 2, 48000)
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('track,expected', [
    ('Stream #0:1: Data: bin_data (rtmd / 0x646D7472)\n  Metadata:\n    timecode : 05:20:28:56', ''),
    ('Stream #0:1: Data: none (tmcd / 0x64636D74)\n  Metadata:\n    timecode : 01:00:00:10', '01:00:00:10'),
    ('Stream #0:1: Data: none (tmcd / 0x64636D74)\n  Metadata:\n    handler_name : TimeCodeHandler\n'
     'Stream #0:2: Data: bin_data (rtmd / 0x646D7472)\n  Metadata:\n    timecode : 05:20:28:56', ''),
])
def test_final_cut_timecode_uses_tmcd_track_metadata_only(tmp_path, monkeypatch, track, expected):
    source = tmp_path / 'camera.mov'; source.write_bytes(b'probe-fixture')
    header = 'Duration: 00:00:02.00\nStream #0:0: Video: h264, 640x360, 59.94 fps,\n'+track
    monkeypatch.setattr(frames.cancellation, 'run', lambda *a, **k: SimpleNamespace(stderr=header))
    info = frames.video_info(source)
    assert info['fcpxml_timecode'] == expected
    assert info['timecode'] == ('01:00:00:10' if expected else '05:20:28:56')


def test_real_tmcd_probe_separates_final_cut_timecode(tmp_path):
    source = tmp_path / 'timecoded.mov'
    subprocess.run([frames.ffmpeg_exe(), '-v', 'error', '-f', 'lavfi', '-i',
                    'color=c=black:s=32x32:r=25:d=0.4', '-c:v', 'mpeg4',
                    '-timecode', '01:00:00:10', str(source)],
                   check=True, capture_output=True, timeout=30)
    info = frames.video_info(source)
    assert info['timecode'] == info['fcpxml_timecode'] == '01:00:00:10'
