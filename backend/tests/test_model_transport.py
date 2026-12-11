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


# ---------------------------------------------------------------- 瞬时错误有界重试（2026-12-05）

def _status_error(status, headers=None):
    request = httpx.Request('POST', 'https://example.com/v1/chat/completions')
    return httpx.HTTPStatusError(f'HTTP {status}', request=request,
                                 response=httpx.Response(status, headers=headers or {}, request=request))


class FlakyPost:
    """httpx.Client.post 替身：按序取失败脚本（异常或状态码），耗尽后返回 200 成功响应。"""

    def __init__(self, failures):
        self.failures = list(failures)
        self.posts = 0

    def __call__(self, url, **kwargs):
        self.posts += 1
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, request=httpx.Request('POST', url))
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}],
                                         'usage': dict(prompt_tokens=3, completion_tokens=2, total_tokens=5)},
                              request=httpx.Request('POST', url))


def test_complete_retries_transient_5xx_then_succeeds(monkeypatch):
    from jobscope import model_transport as mt
    flaky = FlakyPost([_status_error(502)])
    sleeps = []
    monkeypatch.setattr(httpx.Client, 'post', flaky)
    monkeypatch.setattr(mt.time, 'sleep', lambda seconds: sleeps.append(seconds))
    content, usage = mt.complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100)
    assert content == 'ok' and usage['total_tokens'] == 5
    assert flaky.posts == 2 and len(sleeps) == 1 and 0 < sleeps[0] <= mt.TRANSIENT_RETRY_CAP


def test_complete_429_honors_retry_after(monkeypatch):
    from jobscope import model_transport as mt
    flaky = FlakyPost([_status_error(429, headers={'retry-after': '2'})])
    sleeps = []
    monkeypatch.setattr(httpx.Client, 'post', flaky)
    monkeypatch.setattr(mt.time, 'sleep', lambda seconds: sleeps.append(seconds))
    content, _usage = mt.complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100)
    assert flaky.posts == 2
    assert 2.0 <= sleeps[0] <= mt.TRANSIENT_RETRY_CAP


def test_complete_does_not_retry_deterministic_4xx(monkeypatch):
    from jobscope import model_transport as mt
    flaky = FlakyPost([_status_error(422)])
    sleeps = []
    monkeypatch.setattr(httpx.Client, 'post', flaky)
    monkeypatch.setattr(mt.time, 'sleep', lambda seconds: sleeps.append(seconds))
    with pytest.raises(httpx.HTTPStatusError):
        mt.complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100)
    assert flaky.posts == 1 and sleeps == []


def test_complete_retries_connect_timeout(monkeypatch):
    from jobscope import model_transport as mt
    request = httpx.Request('POST', 'https://example.com/v1/chat/completions')
    flaky = FlakyPost([httpx.ConnectTimeout('timed out', request=request)])
    monkeypatch.setattr(httpx.Client, 'post', flaky)
    monkeypatch.setattr(mt.time, 'sleep', lambda seconds: None)
    content, _usage = mt.complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100)
    assert content == 'ok' and flaky.posts == 2


def test_stream_complete_retries_only_before_first_delta(monkeypatch):
    from jobscope import model_transport as mt
    ok_lines = [
        'data: ' + json.dumps(dict(choices=[dict(delta=dict(content='最终'))])),
        'data: ' + json.dumps(dict(choices=[dict(delta={}, finish_reason='stop')])),
        'data: [DONE]',
    ]
    calls = {'n': 0}

    def fake_stream(self, method, url, **kwargs):
        calls['n'] += 1
        if calls['n'] == 1:
            class BadStatus:
                def __enter__(self):
                    return self

                def __exit__(self, *exc_info):
                    return False

                def raise_for_status(self):
                    raise _status_error(503)

                def read(self):
                    pass
            return BadStatus()
        return FakeStream(ok_lines)

    sleeps = []
    monkeypatch.setattr(httpx.Client, 'stream', fake_stream)
    monkeypatch.setattr(mt.time, 'sleep', lambda seconds: sleeps.append(seconds))
    content, _usage = stream_complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100)
    assert content == '最终' and calls['n'] == 2 and len(sleeps) == 1


def test_stream_complete_never_retries_after_deltas(monkeypatch):
    # 已流出增量再断流：重发会拼出重复文本——不重试，直接报错，半截增量留给调用方处置。
    from jobscope import model_transport as mt
    calls = {'n': 0}

    def fake_stream(self, method, url, **kwargs):
        calls['n'] += 1
        if calls['n'] == 1:
            class MidStreamDrop:
                def __enter__(self):
                    return self

                def __exit__(self, *exc_info):
                    return False

                def raise_for_status(self):
                    pass

                def iter_lines(self):
                    yield 'data: ' + json.dumps(dict(choices=[dict(delta=dict(content='半截'))]))
                    raise httpx.ReadError('connection dropped')
            return MidStreamDrop()
        raise AssertionError('已流出增量后不应重试')

    deltas = []
    monkeypatch.setattr(httpx.Client, 'stream', fake_stream)
    monkeypatch.setattr(mt.time, 'sleep', lambda seconds: None)
    with pytest.raises(ValueError):
        stream_complete(OPENAI_CONFIG, 'sys', 'user', max_tokens=100, on_delta=deltas.append)
    assert deltas == ['半截'] and calls['n'] == 1


def _reasoning_hog(monkeypatch, budgets, *, answer_at=8192, always_empty=False):
    """思考模型桩：预算不够时把 max_tokens 全花在推理上（200 + finish_reason=length + 正文为空）。"""
    def post(self, url, **kwargs):
        budget = kwargs['json']['max_tokens']
        budgets.append(budget)
        enough = budget >= answer_at and not always_empty
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop' if enough else 'length',
                                                      'message': {'content': '[{"content":"记一条"}]' if enough else '',
                                                                  'reasoning_content': 'hidden reasoning'}}]},
                              request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)


def test_complete_lifts_budget_once_when_reasoning_eats_it(monkeypatch):
    """D4（2026-12-11）：思考模型把 max_tokens 全花在推理上、正文为空——同参数重试必然再空，
    抬一档预算重试一次，第二次正常返回即成功，不把一次可自愈的调用报成「输出上限」。"""
    from jobscope.model_transport import complete
    budgets = []
    _reasoning_hog(monkeypatch, budgets)
    content, _usage = complete(OPENAI_CONFIG, '', '提取记忆', max_tokens=600, timeout=5)
    assert '记一条' in content and budgets == [600, 8192]


def test_complete_still_reports_output_limit_when_lift_is_also_empty(monkeypatch):
    """抬高后仍空：如实抛 OutputLimitError，且只多试这一次（不无限抬）。"""
    from jobscope.model_transport import OutputLimitError, complete
    budgets = []
    _reasoning_hog(monkeypatch, budgets, always_empty=True)
    with pytest.raises(OutputLimitError):
        complete(OPENAI_CONFIG, '', '提取记忆', max_tokens=600, timeout=5)
    assert budgets == [600, 8192]


def test_complete_lift_respects_channel_output_cap(monkeypatch):
    """封顶服从渠道的输出上限：渠道 max_output_tokens=1000 时最多抬到 1000。"""
    from jobscope.model_transport import complete
    budgets = []
    _reasoning_hog(monkeypatch, budgets, answer_at=1000)
    content, _usage = complete(dict(OPENAI_CONFIG, max_output_tokens=1000), '', 'x', max_tokens=600, timeout=5)
    assert content and budgets == [600, 1000]


def test_complete_does_not_lift_when_truncated_content_is_present(monkeypatch):
    """正文非空的截断（半截 JSON）不触发自愈：照旧返回内容交上层软校验，不多打一次模型。"""
    from jobscope.model_transport import complete
    budgets = []

    def post(self, url, **kwargs):
        budgets.append(kwargs['json']['max_tokens'])
        return httpx.Response(200, json={'choices': [{'finish_reason': 'length', 'message': {'content': '半截'}}]},
                              request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)
    content, _usage = complete(OPENAI_CONFIG, '', 'x', max_tokens=600, timeout=5)
    assert content == '半截' and budgets == [600]
