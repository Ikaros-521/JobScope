"""用量台账与配额窗口（2026-12-05）。

台账是配额余量的唯一数据源：每次模型调用在传输层出口落一行。两条口径钉死在这里——
(1) 上游受理即记一笔请求，用户中途停止的流照样计数（渠道照常计费）；
(2) 窗口自首条调用起算、到期整窗重置，必须从历史顺推，不能从现在倒推。
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope import model_transport
from jobscope.main import create_app
from jobscope.repository import Repository
from jobscope.usage_ledger import (FIVE_HOURS, ONE_WEEK, UsageLedger, channel_quota, current_window,
                                   parse_ts, quota_snapshot, token_fields, window_status)

from test_model_transport import OPENAI_CONFIG, intercept_stream

UTC = timezone.utc
T0 = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)


def at(hours):
    return T0 + timedelta(hours=hours)


def events(*hours, tokens=None):
    return [(at(hour), 1, tokens) for hour in hours]


def test_token_fields_accept_both_provider_dialects():
    assert token_fields(dict(prompt_tokens=10, completion_tokens=5)) == dict(
        prompt_tokens=10, completion_tokens=5, total_tokens=15, cached_tokens=None)
    assert token_fields(dict(input_tokens=7, output_tokens=3, total_tokens=9, cache_read_input_tokens=4))['cached_tokens'] == 4
    assert token_fields(dict(prompt_tokens=1, completion_tokens=2, prompt_tokens_details={'cached_tokens': 1}))['cached_tokens'] == 1
    # 渠道没回传 / 回传了怪东西：一律当未知，不把布尔或字符串混进求和。
    assert token_fields(None) == token_fields('oops') == dict(prompt_tokens=None, completion_tokens=None, total_tokens=None, cached_tokens=None)
    assert token_fields(dict(prompt_tokens=True, completion_tokens='3'))['total_tokens'] is None


def test_ledger_open_close_record_and_prune(tmp_path):
    repo = Repository(tmp_path)
    ledger = UsageLedger(repo)
    row_id = ledger.open(channel_id='LC-a', model='m', purpose='agent_stream', conversation_id='C-1', at=at(0).isoformat())
    with repo.connection() as conn:
        stored = conn.execute('SELECT * FROM model_usage_log').fetchone()
    assert stored['id'] == row_id and stored['channel_id'] == 'LC-a' and stored['conversation_id'] == 'C-1'
    assert stored['prompt_tokens'] is None and stored['total_tokens'] is None  # 中途停止的流停在这一步
    ledger.close(row_id, dict(prompt_tokens=12, completion_tokens=3))
    ledger.record(channel_id='LC-a', model='m', purpose='complete', usage=None, at=at(1).isoformat())  # 渠道未回传用量
    ledger.record(channel_id='LC-b', model='m', purpose='complete', usage=dict(input_tokens=4, output_tokens=1), at=at(2).isoformat())
    ledger.record(channel_id='LC-a', model='m', purpose='complete', usage=dict(total_tokens=30), at=at(-24 * 40).isoformat())
    assert ledger.events('LC-a', at(-1), at(30)) == [(at(0), 1, 15), (at(1), 1, None)]
    assert ledger.events('LC-b', at(-1), at(30)) == [(at(2), 1, 5)]
    assert ledger.prune(before=at(-24 * 35)) == 1  # 只清保留期外的那一行
    assert len(ledger.events('LC-a', at(-24 * 41), at(30))) == 2


def test_window_is_anchored_at_first_call_and_resets_as_a_whole():
    # 0h 与 4.9h 的调用同属第一窗 [0h, 5h)；5h 整窗到期，9h 时没有进行中的窗口——
    # 倒推/滚动读法会把 4.9h 那条并进「当前窗」，这里钉死不并。
    assert current_window(events(0, 4.9), at(9), FIVE_HOURS) is None
    # 到期后的第一条调用开启新窗。
    window = current_window(events(0, 4.9, 9), at(10), FIVE_HOURS)
    assert (window['start'], window['end'], len(window['events'])) == (at(9), at(14), 1)
    # 恰好落在窗口终点上的调用属于下一窗；未来时刻的条目忽略。
    window = current_window(events(0, 5, 30), at(6), FIVE_HOURS)
    assert (window['start'], len(window['events'])) == (at(5), 1)
    assert current_window([], at(3), FIVE_HOURS) is None
    weekly = current_window(events(0, 24 * 6, 24 * 8), at(24 * 9), ONE_WEEK)
    assert (weekly['start'], len(weekly['events'])) == (at(24 * 8), 1)


def test_window_status_pace_and_exhaustion_forecast():
    idle = window_status(100, 'requests', None, at(1), FIVE_HOURS)
    assert idle['status'] == 'idle' and idle['remaining'] == 100 and idle['fraction'] == 1 and idle['reset_at'] is None
    # 窗口刚开不外推：一两次大调用会把燃烧速率放大到失真。
    early = window_status(100, 'requests', current_window(events(0.1, 0.2), at(0.3), FIVE_HOURS), at(0.3), FIVE_HOURS)
    assert early['status'] == 'ok' and early['used'] == 2 and early['pace'] is None and early['exhaust_at'] is None
    assert early['reset_in'] == round(5 * 3600 - 0.2 * 3600)
    # 开窗第一小时烧掉四成：照这个速率再过 1.5 小时就见底，撑不到 5 小时重置；节奏是匀速的两倍。
    hour = current_window(events(*[i / 40 for i in range(40)]), at(1), FIVE_HOURS)
    tight = window_status(100, 'requests', hour, at(1), FIVE_HOURS)
    assert tight['status'] == 'tight' and tight['pace'] == 2.0
    assert datetime.fromisoformat(tight['exhaust_at']) == at(2.5)
    assert window_status(40, 'requests', hour, at(1), FIVE_HOURS)['status'] == 'exhausted'
    # 按 token 计量：没回传用量的请求计入「未计量」，不冒充 0。
    mixed = [(at(0.5), 1, 30), (at(0.6), 1, None), (at(0.7), 1, None)]
    tokens = window_status(50, 'tokens', current_window(mixed, at(1), FIVE_HOURS), at(1), FIVE_HOURS)
    assert tokens['used'] == 30 and tokens['remaining'] == 20 and tokens['requests'] == 3 and tokens['unmeasured'] == 2


def test_channel_quota_only_settles_configured_windows(tmp_path):
    repo = Repository(tmp_path)
    plain = channel_quota(dict(id='LC-a', name='甲', quota=None), events(0.1), at(1))
    assert plain['five_hour'] is None and plain['weekly'] is None and plain['unit'] == 'requests'
    both = channel_quota(dict(id='LC-b', name='乙', quota=dict(five_hour=20, weekly=100, unit='tokens')), events(0.1, tokens=5), at(1))
    assert both['five_hour']['used'] == 5 and both['five_hour']['unit'] == 'tokens'
    assert both['weekly']['remaining'] == 95 and both['weekly']['requests'] == 1
    # 快照只列配了配额的渠道，并带上窗口长度供前端换算。
    snapshot = quota_snapshot(repo, [dict(id='LC-a', name='甲', quota=None), dict(id='LC-b', name='乙', quota=dict(five_hour=20))])
    assert [item['channel_id'] for item in snapshot['channels']] == ['LC-b']
    assert snapshot['channels'][0]['five_hour']['status'] == 'idle' and snapshot['channels'][0]['weekly'] is None
    assert snapshot['windows'] == dict(five_hour=18000, weekly=604800)


def test_snapshot_counts_real_ledger_rows(tmp_path):
    repo = Repository(tmp_path)
    ledger = UsageLedger(repo)
    now_value = at(10)
    for hour in (6, 7, 8):
        ledger.record(channel_id='LC-a', model='m', purpose='complete', usage=dict(prompt_tokens=100, completion_tokens=20), at=at(hour).isoformat())
    ledger.record(channel_id='LC-a', model='m', purpose='complete', at=at(1).isoformat())  # 上一窗的调用：已过期，不计
    snapshot = quota_snapshot(repo, [dict(id='LC-a', name='甲', quota=dict(five_hour=1000, weekly=5000, unit='tokens'))], now=now_value)
    five_hour = snapshot['channels'][0]['five_hour']
    assert (five_hour['used'], five_hour['remaining'], five_hour['requests']) == (360, 640, 3)
    assert five_hour['start'] == at(6).isoformat() and five_hour['reset_at'] == at(11).isoformat()
    assert snapshot['channels'][0]['weekly']['used'] == 360


class FailingStream:
    def __init__(self, lines, fail_after=None, status=None):
        self._lines, self._fail_after, self._status = lines, fail_after, status

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def raise_for_status(self):
        if self._status:
            raise httpx.HTTPStatusError('upstream', request=httpx.Request('POST', 'https://example.com'),
                                        response=httpx.Response(self._status))

    def read(self):
        pass

    def iter_lines(self):
        for index, line in enumerate(self._lines):
            if self._fail_after is not None and index >= self._fail_after:
                raise httpx.ReadError('connection reset')
            yield line


def stream_lines(content, usage=None):
    lines = ['data: ' + json.dumps({'choices': [{'delta': {'content': content}}]})]
    if usage:
        lines.append('data: ' + json.dumps({'choices': [], 'usage': usage}))
    return lines + ['data: [DONE]']


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    repo = Repository(tmp_path)
    value = UsageLedger(repo)
    monkeypatch.setattr(model_transport, 'usage_sink', value)
    return value


def rows(ledger):
    with ledger.repo.connection() as conn:
        return [dict(row) for row in conn.execute('SELECT * FROM model_usage_log ORDER BY id')]


def test_stream_records_request_on_accept_then_fills_tokens(ledger, monkeypatch):
    captured = []
    intercept_stream(monkeypatch, captured, stream_lines('你好', dict(prompt_tokens=12, completion_tokens=3)))
    config = {**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}
    text, usage = model_transport.stream_complete(config, '', '问题', timeout=5)
    assert text == '你好' and usage['prompt_tokens'] == 12
    [row] = rows(ledger)
    assert (row['channel_id'], row['purpose'], row['total_tokens'], row['conversation_id']) == ('LC-a', 'complete', 15, '')
    # 会话归属由 worker 的 usage_trace 提供，台账据此按会话回看。
    intercept_stream(monkeypatch, captured, stream_lines('再见'))
    with model_transport.usage_trace(conversation_id='C-9'):
        model_transport.stream_complete(config, '', '问题', timeout=5)
    assert rows(ledger)[1]['conversation_id'] == 'C-9' and rows(ledger)[1]['total_tokens'] is None


def test_aborted_or_rejected_streams(ledger, monkeypatch):
    # 用户中途停止：响应头已到、流被掐断——请求已发出且渠道照常计费，必须留在台账里。
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FailingStream(stream_lines('半截'), fail_after=1))
    with pytest.raises(ValueError):
        model_transport.stream_complete(OPENAI_CONFIG, '', '问题', timeout=5)
    [row] = rows(ledger)
    assert row['total_tokens'] is None and row['channel_id'] == ''
    assert (row['status'], row['error'], row['output_chars']) == ('failed', 'transport', 2)
    # 上游直接拒收（429/5xx）的请求没有计费：不进配额；但每次尝试留一行失败原因（有界重试各记一笔）。
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FailingStream([], status=429))
    with pytest.raises(ValueError):
        model_transport.stream_complete(OPENAI_CONFIG, '', '问题', timeout=5)
    attempts = rows(ledger)[1:]
    assert attempts and {(row['status'], row['error']) for row in attempts} == {('rejected', 'http 429')}
    assert len(ledger.events('', at(-24 * 400), at(24 * 400))) == 1  # 配额只数受理过的那一笔


class FakeResponse:
    def __init__(self, payload):
        self._payload, self.content = payload, json.dumps(payload).encode()
        self.status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_non_stream_calls_record_once_with_tokens(ledger, monkeypatch):
    captured = []

    def post(self, url, **kwargs):
        captured.append(kwargs['json'])
        return FakeResponse(dict(choices=[dict(message=dict(content='回答'), finish_reason='stop')],
                                 usage=dict(prompt_tokens=30, completion_tokens=4)))
    monkeypatch.setattr(httpx.Client, 'post', post)
    model_transport.complete({**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}, '', '问题')
    model_transport.tool_turn({**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}, [dict(role='user', content='问题')], [])
    assert [row['purpose'] for row in rows(ledger)] == ['complete', 'agent_turn']
    assert {row['total_tokens'] for row in rows(ledger)} == {34} and {row['channel_id'] for row in rows(ledger)} == {'LC-a'}


def test_ledger_failure_never_breaks_a_model_call(tmp_path, monkeypatch):
    class Exploding:
        def open(self, **kwargs):
            raise RuntimeError('disk full')

        def record(self, **kwargs):
            raise RuntimeError('disk full')

    monkeypatch.setattr(model_transport, 'usage_sink', Exploding())
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(
        dict(choices=[dict(message=dict(content='回答'), finish_reason='stop')])))
    assert model_transport.complete(OPENAI_CONFIG, '', '问题')[0] == '回答'
    captured = []
    intercept_stream(monkeypatch, captured, stream_lines('流式回答'))
    assert model_transport.stream_complete(OPENAI_CONFIG, '', '问题')[0] == '流式回答'


@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def save_channel(client, **extra):
    return client.post('/api/settings/llm-channels', json=dict(
        name='配额渠道', channel='custom', protocol='openai', url='https://relay.example/v1', model='m',
        models=['m'], key='sk-test', quota=dict(five_hour=10, weekly=40), **extra)).json()['channel']


def test_quota_endpoint_settles_from_ledger_and_prunes_on_restart(client):
    channel = save_channel(client)
    assert client.app.state.usage_ledger is model_transport.usage_sink
    empty = client.get('/api/usage/quota').json()
    assert [item['channel_id'] for item in empty['channels']] == [channel['id']]
    assert empty['channels'][0]['five_hour']['status'] == 'idle' and empty['channels'][0]['five_hour']['remaining'] == 10
    for _ in range(3):
        client.app.state.usage_ledger.record(channel_id=channel['id'], usage=dict(prompt_tokens=5, completion_tokens=1))
    settled = client.get('/api/usage/quota').json()['channels'][0]
    assert settled['five_hour']['used'] == 3 and settled['five_hour']['remaining'] == 7
    assert 17900 < settled['five_hour']['reset_in'] <= 18000  # 窗口自首条调用起算，满 5 小时重置
    assert settled['weekly']['used'] == 3 and settled['unit'] == 'requests'
    # 保留期外的旧行在应用重启时清掉。
    ledger, data_dir = client.app.state.usage_ledger, client.app.state.repo.data_dir
    ledger.record(channel_id=channel['id'], at=(datetime.now(UTC) - timedelta(days=40)).isoformat())
    assert len(ledger.events(channel['id'], datetime.now(UTC) - timedelta(days=45))) == 4
    with TestClient(create_app(data_dir)):
        pass
    assert len(ledger.events(channel['id'], datetime.now(UTC) - timedelta(days=45))) == 3
    assert parse_ts('not-a-time') is None and parse_ts(at(0).isoformat()) == at(0)


def test_app_shutdown_detaches_only_its_own_sink(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    monkeypatch.setattr(model_transport, 'usage_sink', None)
    replacement = object()
    with TestClient(create_app(tmp_path / 'a')) as first:
        assert model_transport.usage_sink is first.app.state.usage_ledger
        model_transport.usage_sink = replacement  # 同进程里后建的应用换上了它的台账
    assert model_transport.usage_sink is replacement  # 先建应用的关闭不摘别人的
    with TestClient(create_app(tmp_path / 'b')) as second:
        assert model_transport.usage_sink is second.app.state.usage_ledger
    assert model_transport.usage_sink is None  # 自己挂的自己摘，不把已消失的临时目录留给后来的调用
