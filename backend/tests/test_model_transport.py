"""模型传输层：token 用量日志全透明（2026-11-30）。

四条调用路径（complete / stream_complete / tool_turn / stream_turn）都打 INFO
用量行；OpenAI 兼容流式必须显式带 stream_options.include_usage 渠道才回传用量，
没回传时落「用量未回传+输出字数」兜底行——模型调用烧了多少永远有迹可查。
"""
import json
import logging
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope.model_transport import _log_usage, _turn_body, stream_complete

OPENAI_CONFIG = dict(model='test-model', protocol='openai',
                     url='https://example.com/v1/chat/completions', key='sk-test')


class FakeStream:
    """httpx.Client.stream 的最小桩：iter_lines 喂 SSE 行，raise_for_status 放行。"""

    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def raise_for_status(self):
        pass

    def read(self):
        pass

    def iter_lines(self):
        return iter(self._lines)


def intercept_stream(monkeypatch, captured, lines):
    def fake_stream(self, method, url, **kwargs):
        captured.append(dict(method=method, url=url, **kwargs))
        return FakeStream(lines)

    monkeypatch.setattr(httpx.Client, 'stream', fake_stream)


@pytest.fixture
def log_cap(caplog):
    caplog.set_level(logging.INFO, logger='jobscope.model_transport')
    return caplog


def test_log_usage_openai_fields(log_cap):
    _log_usage('complete', dict(prompt_tokens=10, completion_tokens=5))
    assert 'tokens 输入=10 输出=5 总计=15' in log_cap.records[-1].getMessage()


def test_log_usage_anthropic_fields(log_cap):
    _log_usage('agent_stream', dict(input_tokens=7, output_tokens=3))
    assert 'tokens 输入=7 输出=3 总计=10' in log_cap.records[-1].getMessage()


def test_log_usage_missing_falls_back_to_chars(log_cap):
    """渠道流式没回传 usage：不静默，落字数兜底行。"""
    _log_usage('complete', {}, output_chars=123)
    assert '用量未回传' in log_cap.records[-1].getMessage()
    assert '输出≈123 字' in log_cap.records[-1].getMessage()
    _log_usage('complete', None)
    assert '输出≈? 字' in log_cap.records[-1].getMessage()


def test_stream_complete_openai_body_requests_usage(monkeypatch, log_cap):
    """openai 流式必须带 stream_options.include_usage；渠道回传用量时打出 token 行。"""
    captured = []
    lines = [
        'data: ' + json.dumps(dict(choices=[dict(delta=dict(content='你好'))])),
        'data: ' + json.dumps(dict(choices=[], usage=dict(prompt_tokens=10, completion_tokens=5, total_tokens=15))),
        'data: [DONE]',
    ]
    intercept_stream(monkeypatch, captured, lines)
    content, usage = stream_complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100)
    assert content == '你好' and usage['total_tokens'] == 15
    body = captured[0]['json']
    assert body['stream_options'] == {'include_usage': True}
    assert 'tokens 输入=10 输出=5 总计=15' in log_cap.records[-1].getMessage()


def test_stream_complete_without_usage_logs_chars(monkeypatch, log_cap):
    """渠道无视 include_usage 不回传用量：落「用量未回传+输出字数」兜底，不静默。"""
    captured = []
    lines = [
        'data: ' + json.dumps(dict(choices=[dict(delta=dict(content='嗨'))])),
        'data: ' + json.dumps(dict(choices=[dict(delta={}, finish_reason='stop')])),
        'data: [DONE]',
    ]
    intercept_stream(monkeypatch, captured, lines)
    content, _usage = stream_complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100)
    assert content == '嗨'
    assert '用量未回传' in log_cap.records[-1].getMessage()
    assert '输出≈1 字' in log_cap.records[-1].getMessage()


def test_turn_body_stream_options_only_for_openai_stream():
    """include_usage 只加在 openai 流式；非流式与 anthropic 都不带（原生协议自带用量）。"""
    openai_config = dict(model='m', protocol='openai')
    tools = [dict(name='t', description='d', parameters=dict(type='object', properties={}))]
    streaming = _turn_body(openai_config, [dict(role='user', content='hi')], tools, stream=True)
    assert streaming['stream_options'] == {'include_usage': True}
    non_streaming = _turn_body(openai_config, [dict(role='user', content='hi')], tools, stream=False)
    assert 'stream_options' not in non_streaming
    anthropic_config = dict(model='m', protocol='anthropic')
    anthro = _turn_body(anthropic_config, [dict(role='user', content='hi')], tools, stream=True)
    assert 'stream_options' not in anthro
