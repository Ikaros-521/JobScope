"""模拟面试语音能力：TTS 引擎配置/文本清洗/合成接口 + ASR 实时转写接口（模型/网络打桩，数据 tmp_path 隔离）。"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope import tts
from jobscope.main import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path)) as value:
        yield value


def test_tts_clean_speech_text_and_normalization():
    raw = '## 开场白\n\n请介绍 **核心项目** 中 `user_id` 的 [架构图](https://example.com) 设计。\n- 性能提升 30%'
    cleaned = tts.clean_speech_text(raw)
    assert '##' not in cleaned
    assert '**' not in cleaned
    assert 'https://example.com' not in cleaned
    assert 'user_id' in cleaned
    assert '核心项目' in cleaned and '架构图' in cleaned and '性能提升 30%' in cleaned

    assert tts.normalize_rate('+15%') == '+15%'
    assert tts.normalize_rate('90%') == '+50%'
    assert tts.normalize_rate('-80%') == '-30%'
    assert tts.normalize_rate('1.2') == '+20%'
    assert tts.normalize_rate('invalid') == '+0%'

    assert tts.normalize_voice('zh-CN-YunxiNeural') == 'zh-CN-YunxiNeural'
    assert tts.normalize_voice('../bad voice!') == tts.DEFAULT_VOICE


def test_tts_system_settings_and_status(client):
    initial = client.get('/api/settings/system').json()
    assert initial['tts_engine'] == 'edge-tts'
    assert initial['tts_voice'] == 'zh-CN-XiaoxiaoNeural'
    assert initial['tts_rate'] == '+0%'

    updated = client.put('/api/settings/system', json={
        **initial,
        'tts_voice': 'zh-CN-YunxiNeural',
        'tts_rate': '+80%',
    })
    assert updated.status_code == 200
    body = updated.json()
    assert body['tts_voice'] == 'zh-CN-YunxiNeural'
    assert body['tts_rate'] == '+50%'

    status = client.get('/api/tts/status')
    assert status.status_code == 200
    payload = status.json()
    assert payload['configured_engine'] == 'edge-tts'
    assert payload['configured_voice'] == 'zh-CN-YunxiNeural'
    assert payload['configured_rate'] == '+50%'
    assert any(item['key'] == 'edge-tts' and item['voices'] for item in payload['engines'])


def test_tts_synthesize_uses_settings_and_handles_errors(client, monkeypatch):
    current = client.get('/api/settings/system').json()
    client.put('/api/settings/system', json={**current, 'tts_voice': 'zh-CN-YunjianNeural', 'tts_rate': '+10%'})

    seen = []

    async def fake_edge(text, voice, rate):
        seen.append((text, voice, rate))
        return b'ID3-fake-mp3-bytes'

    monkeypatch.setattr('jobscope.tts.available', lambda engine='edge-tts': True)
    monkeypatch.setattr('jobscope.tts._synthesize_edge', fake_edge)

    ok = client.post('/api/tts/synthesize', json={'text': '**你好**，请介绍项目。'})
    assert ok.status_code == 200
    assert ok.headers['content-type'].startswith('audio/mpeg')
    assert ok.content == b'ID3-fake-mp3-bytes'
    assert seen == [('你好，请介绍项目。', 'zh-CN-YunjianNeural', '+10%')]

    # 覆盖参数优先
    ok2 = client.post('/api/tts/synthesize', json={'text': '试听一下', 'voice': 'zh-CN-XiaoyiNeural', 'rate': '-10%'})
    assert ok2.status_code == 200
    assert seen[-1] == ('试听一下', 'zh-CN-XiaoyiNeural', '-10%')

    # 纯符号清洗后为空 → 400
    empty = client.post('/api/tts/synthesize', json={'text': '   ``` ```   '})
    assert empty.status_code == 400

    # 上游网络异常 → 502
    async def fail_edge(text, voice, rate):
        raise ConnectionError('网络不可达')

    monkeypatch.setattr('jobscope.tts._synthesize_edge', fail_edge)
    bad = client.post('/api/tts/synthesize', json={'text': '你好'})
    assert bad.status_code == 502

    # 未安装引擎 → 400
    monkeypatch.setattr('jobscope.tts.available', lambda engine='edge-tts': False)
    missing = client.post('/api/tts/synthesize', json={'text': '你好'})
    assert missing.status_code == 400


def test_asr_transcribe_endpoint(client, tmp_path, monkeypatch):
    monkeypatch.setattr('jobscope.asr.available', lambda: False)
    no_asr = client.post('/api/asr/transcribe?ext=webm', content=b'0' * 128)
    assert no_asr.status_code == 400

    monkeypatch.setattr('jobscope.asr.available', lambda: True)
    too_short = client.post('/api/asr/transcribe?ext=webm', content=b'123')
    assert too_short.status_code == 400

    current = client.get('/api/settings/system').json()
    client.put('/api/settings/system', json={**current, 'asr_model': 'base'})

    seen = []

    def fake_transcribe(path, size='small'):
        p = Path(path)
        assert p.exists()
        assert p.suffix == '.webm'
        # 临时音频写系统 temp，不污染测试 tmp_path 数据目录
        assert tmp_path not in p.parents
        seen.append((p, size, p.read_bytes()))
        return [dict(start=0.0, end=2.0, text='我负责核心链路优化。')], '我负责核心链路优化。', 2.0

    monkeypatch.setattr('jobscope.asr.transcribe', fake_transcribe)
    payload = b'OggS' + b'\x00' * 200
    res = client.post('/api/asr/transcribe?ext=webm', content=payload)
    assert res.status_code == 200
    data = res.json()
    assert data == {'text': '我负责核心链路优化。', 'duration_sec': 2.0, 'model': 'base'}
    assert len(seen) == 1
    assert seen[0][1] == 'base'
    assert seen[0][2] == payload
    # 转写完成后临时文件立即被清理
    assert not seen[0][0].exists()

    # 超过通用 600KB 中间件上限（如 1MB 长语音）仍可正常转写；超 25MB 才返回 413
    large_audio = b'OggS' + b'\x00' * (1024 * 1024)
    large_res = client.post('/api/asr/transcribe?ext=webm', content=large_audio)
    assert large_res.status_code == 200 and large_res.json()['text'] == '我负责核心链路优化。'

    too_large = client.post('/api/asr/transcribe?ext=webm',
                            headers={'Content-Length': str(25 * 1024 * 1024 + 1)},
                            content=b'0')
    assert too_large.status_code == 413 and '25 MB' in too_large.json()['detail']


def test_transcribe_lazy_limits_stop_tail_and_keep_prefix(monkeypatch):
    """转写达量即停（2026-12-09 B3）：生成器消费计数证明尾部不再转写；
    保留前缀与「全部转完再截」逐字一致；on_segment 逐段回调带累计字数。"""
    from types import SimpleNamespace

    from jobscope import asr

    yielded = []

    class _Info:
        duration = 61.5

    def fake_transcribe(path, language, vad_filter, initial_prompt):
        def gen():
            for index in range(600):
                yielded.append(index)
                yield SimpleNamespace(start=float(index), end=index + 1.0,
                                      text=f'第{index}段内容')
        return gen(), _Info()

    monkeypatch.setattr(asr, 'get_model', lambda size=None: SimpleNamespace(transcribe=fake_transcribe))

    seen = []

    def on_segment(item, total_chars):
        seen.append((item['start'], total_chars))

    limited_segments, limited_text, duration = asr.transcribe(
        'x.mp4', on_segment=on_segment, max_chars=40, max_segments=5)
    assert len(yielded) == 5, f'达量后仍在转写尾部：消费了 {len(yielded)} 段'
    assert len(limited_segments) == 5 and duration == 61.5
    assert limited_text == ''.join(f'第{i}段内容' for i in range(5))
    assert seen[0] == (0.0, 5) and len(seen) == 5

    # 与不设限的完整转写比对：前缀逐字一致（截停只省尾部，不改口径）。
    yielded.clear()
    full_segments, full_text, _ = asr.transcribe('x.mp4')
    assert len(yielded) == 600
    assert full_text.startswith(limited_text)
    assert full_segments[:5] == limited_segments
