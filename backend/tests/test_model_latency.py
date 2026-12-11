"""模型响应观测（2026-12-11 批次 5）：每次调用在用量台账里留下「谁发起的、用了哪档推理、等多久出字、结局如何」。

三条口径钉在这里：
(1) 计时从请求发出起算：首 token（含推理）与正文首字分开记——思考模型正文迟迟不出，卡的是这两者之差；
(2) 被上游拒收的尝试不进配额，但留一行失败原因；用户停止不记成断流；
(3) 分位只统计正常收尾的调用，短输出不算出字速度，功能归属取「直接调传输层的那一帧」。
"""
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope import model_transport
from jobscope.main import create_app
from jobscope.repository import Repository
from jobscope.usage_ledger import RETENTION, UsageLedger, _latency_report, latency_snapshot, percentile

from test_model_transport import OPENAI_CONFIG, FakeStream
from test_usage_ledger import FakeResponse, FailingStream, stream_lines

UTC = timezone.utc
T0 = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
MESSAGES = [dict(role='system', content='系统'), dict(role='user', content='问题')]
TOOLS = [dict(name='lookup', description='查一下', parameters=dict(type='object', properties={}))]
CALL = dict(id='c1', type='function', function=dict(name='lookup', arguments='{"q":"x"}'))


def at(hours):
    return T0 + timedelta(hours=hours)


def chunk(delta, finish=None):
    return 'data: ' + json.dumps(dict(choices=[dict(delta=delta, finish_reason=finish)]))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    repo = Repository(tmp_path)
    value = UsageLedger(repo)
    monkeypatch.setattr(model_transport, 'usage_sink', value)
    return value


def rows(ledger):
    with ledger.repo.connection() as conn:
        return [dict(row) for row in conn.execute('SELECT * FROM model_usage_log ORDER BY id')]


class TimedStream(FakeStream):
    """产出指定行之前先等一会儿：把首 token、正文首字、整轮的刻度拉开。"""

    def __init__(self, lines, delays):
        super().__init__(lines)
        self._delays = delays

    def iter_lines(self):
        for index, line in enumerate(self._lines):
            if index in self._delays:
                time.sleep(self._delays[index])
            yield line


def timed_stream(monkeypatch, lines, delays):
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: TimedStream(lines, delays))


class StatusResponse:
    def __init__(self, status):
        self.status_code = status

    def raise_for_status(self):
        raise httpx.HTTPStatusError('upstream', request=httpx.Request('POST', 'https://example.com'),
                                    response=httpx.Response(self.status_code))


class ClosableStream:
    """能被另一线程掐断的流：close() 之后 iter_lines 抛读错误（真实响应被关掉时的行为）。"""

    class Response:
        def __init__(self, lines):
            self._lines, self.closed = lines, False

        def raise_for_status(self):
            return None

        def close(self):
            self.closed = True

        def iter_lines(self):
            for line in self._lines:
                if self.closed:
                    raise httpx.ReadError('stream closed')
                yield line

    def __init__(self, lines):
        self.response = self.Response(lines)

    def __enter__(self):
        return self.response

    def __exit__(self, *exc_info):
        return False


def sample_feature(config):
    return model_transport.stream_complete(config, '', '问题', timeout=5)


# ── 台账：老库迁移与配额口径 ───────────────────────────────────────────────────

def test_old_database_gains_observation_columns_and_keeps_counting_old_rows(tmp_path):
    repo = Repository(tmp_path)
    with repo.connection() as conn:
        # 改造前的表结构，加一行按老口径写入的记录。
        conn.executescript('''
            CREATE TABLE model_usage_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT '',
                channel_id TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                purpose TEXT NOT NULL DEFAULT '',
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                total_tokens INTEGER,
                cached_tokens INTEGER,
                conversation_id TEXT NOT NULL DEFAULT '');
        ''')
        conn.execute('INSERT INTO model_usage_log (created_at,channel_id,model,purpose,total_tokens) VALUES (?,?,?,?,?)',
                     (at(0).isoformat(), 'LC-old', 'm', 'complete', 7))
    ledger = UsageLedger(repo)
    UsageLedger(repo)  # 重复启动不重复补列
    with repo.connection() as conn:
        names = {row['name'] for row in conn.execute('PRAGMA table_info(model_usage_log)')}
        old = dict(conn.execute('SELECT * FROM model_usage_log').fetchone())
    assert {'feature', 'reasoning', 'status', 'error', 'first_token_ms', 'first_text_ms', 'duration_ms',
            'output_chars', 'reasoning_chars', 'reasoning_tokens'} <= names
    # 旧行读出来是「未观测」，配额照旧计入。
    assert (old['status'], old['error'], old['first_token_ms'], old['duration_ms']) == ('', '', None, None)
    assert ledger.events('LC-old', at(-1), at(30)) == [(at(0), 1, 7)]
    ledger.record(channel_id='LC-old', model='m', purpose='complete', usage=dict(prompt_tokens=1, completion_tokens=2), at=at(1).isoformat())
    assert [event[2] for event in ledger.events('LC-old', at(-1), at(30))] == [7, 3]


def test_rejected_rows_stay_out_of_quota_but_in_the_log(tmp_path):
    ledger = UsageLedger(Repository(tmp_path))
    ledger.record(channel_id='LC-a', model='m', purpose='agent_stream', at=at(0).isoformat(), status='stopped')
    ledger.record(channel_id='LC-a', model='m', purpose='agent_stream', at=at(1).isoformat(), status='rejected', error='http 429')
    ledger.record(channel_id='LC-a', model='m', purpose='agent_stream', usage=dict(prompt_tokens=1, completion_tokens=1), at=at(2).isoformat())
    assert [row['status'] for row in rows(ledger)] == ['stopped', 'rejected', 'ok']
    assert [event[2] for event in ledger.events('LC-a', at(-1), at(30))] == [None, 2]  # 停止的照常计数，拒收的不计
    # 开了账没闭合的行停在 open：受理过，照常计数。
    assert ledger.open(channel_id='LC-a', model='m', purpose='complete', at=at(3).isoformat())
    assert rows(ledger)[-1]['status'] == 'open' and len(ledger.events('LC-a', at(-1), at(30))) == 3


# ── 传输层：流式问答 ───────────────────────────────────────────────────────────

def test_stream_records_first_token_first_text_duration_and_reasoning(ledger, monkeypatch):
    lines = [chunk(dict(reasoning_content='先想一想')), chunk(dict(content='你好')),
             'data: ' + json.dumps({'choices': [], 'usage': dict(
                 prompt_tokens=12, completion_tokens=40, completion_tokens_details=dict(reasoning_tokens=20))}), 'data: [DONE]']
    timed_stream(monkeypatch, lines, {1: 0.03})
    text, _usage = model_transport.stream_complete({**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}, '', '问题', timeout=5)
    assert text == '你好'
    [row] = rows(ledger)
    assert (row['status'], row['error'], row['output_chars'], row['reasoning_chars']) == ('ok', '', 2, 4)
    assert (row['reasoning_tokens'], row['completion_tokens'], row['total_tokens']) == (20, 40, 52)
    # 首 token 落在推理增量上，正文首字在其后的等待之后；整轮不早于正文首字。
    assert row['first_token_ms'] is not None and 0 <= row['first_token_ms'] < row['first_text_ms']
    assert row['first_text_ms'] >= 25 and row['duration_ms'] >= row['first_text_ms']


def test_plain_text_stream_marks_token_and_text_together(ledger, monkeypatch):
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FakeStream(stream_lines('你好')))
    model_transport.stream_complete(OPENAI_CONFIG, '', '问题', timeout=5)
    [row] = rows(ledger)
    assert abs(row['first_token_ms'] - row['first_text_ms']) <= 1 and (row['reasoning_chars'], row['reasoning_tokens']) == (0, None)


def test_stream_with_truncated_body_is_failed(ledger, monkeypatch):
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FakeStream(
        ['data: ' + json.dumps(dict(choices=[dict(delta=dict(content=''), finish_reason='length')])), 'data: [DONE]']))
    with pytest.raises(model_transport.OutputLimitError):
        model_transport.stream_complete(OPENAI_CONFIG, '', '问题', timeout=5)
    [row] = rows(ledger)
    assert (row['status'], row['error']) == ('failed', 'output_limit')  # 上游受理并计费了，只是没有可用正文


def test_retried_stream_settles_each_round_once(ledger, monkeypatch):
    # 第一轮受理后、还没发出任何增量就断流 → 重试的第二轮正常：两行各记各的，第一行不会被第二轮改写。
    streams = [FailingStream(stream_lines('重试成功'), fail_after=0), FakeStream(stream_lines('重试成功'))]
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: streams.pop(0) if streams else FakeStream([]))
    text, _usage = model_transport.stream_complete(OPENAI_CONFIG, '', '问题', timeout=5)
    assert text == '重试成功'
    first, second = rows(ledger)
    assert (first['status'], first['error'], first['first_text_ms'], first['output_chars']) == ('failed', 'transport', None, 0)
    assert (second['status'], second['output_chars']) == ('ok', 4) and second['first_text_ms'] is not None


# ── 传输层：功能归属与推理档 ───────────────────────────────────────────────────

def test_call_is_attributed_to_the_frame_that_called_the_transport(ledger, monkeypatch):
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FakeStream(stream_lines('好')))
    mapping = dict(off={'thinking': {'type': 'disabled'}}, on={'thinking': {'type': 'enabled'}})
    sample_feature({**OPENAI_CONFIG, 'reasoning': mapping, 'reasoning_level': 'on'})
    sample_feature({**OPENAI_CONFIG, 'reasoning': mapping, 'reasoning_default': 'on'})  # 没指定档位 → 渠道默认
    sample_feature({**OPENAI_CONFIG, 'reasoning': mapping, 'reasoning_level': 'gone', 'reasoning_default': 'gone'})  # 档位键都失效 → 第一档
    sample_feature(OPENAI_CONFIG)  # 渠道没配档位
    attributed = rows(ledger)
    assert {row['feature'] for row in attributed} == {'test_model_latency.sample_feature'}
    assert [row['reasoning'] for row in attributed] == ['on', 'on', 'off', '']


# ── 传输层：非流式与工具轮 ─────────────────────────────────────────────────────

def test_non_stream_success_and_200_without_usable_body(ledger, monkeypatch):
    config = {**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(
        dict(choices=[dict(message=dict(content='回答'), finish_reason='stop')], usage=dict(prompt_tokens=30, completion_tokens=4))))
    assert model_transport.complete(config, '', '问题')[0] == '回答'
    # 思考模型把预算全花在推理上：200 + 正文为空 + 触顶。token 已经烧了，必须照实记账。
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(dict(
        choices=[dict(message=dict(content=''), finish_reason='length')],
        usage=dict(prompt_tokens=9, completion_tokens=600, completion_tokens_details=dict(reasoning_tokens=600)))))
    with pytest.raises(model_transport.OutputLimitError):
        model_transport.complete(config, '', '问题')
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(dict(choices=[dict(message=dict(content='  '))])))
    with pytest.raises(ValueError):
        model_transport.complete(config, '', '问题')
    ok, burned, blank = rows(ledger)
    assert (ok['status'], ok['output_chars'], ok['feature'], ok['reasoning']) == (
        'ok', 2, 'test_model_latency.test_non_stream_success_and_200_without_usable_body', '')
    assert (burned['status'], burned['error'], burned['completion_tokens'], burned['reasoning_tokens'], burned['output_chars']) == (
        'failed', 'output_limit', 600, 600, 0)
    assert (blank['status'], blank['error']) == ('failed', 'empty')
    assert burned['first_token_ms'] is None and burned['duration_ms'] is not None  # 非流式没有首 token 刻度，整轮就是等待


def test_non_stream_failures_are_recorded_without_counting_toward_quota(ledger, monkeypatch):
    config = {**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: StatusResponse(404))
    with pytest.raises(httpx.HTTPStatusError):
        model_transport.complete(config, '', '问题')
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(dict(object='list', data=[])))
    with pytest.raises(ValueError):
        model_transport.complete(config, '', '问题')
    rejected, invalid = rows(ledger)
    assert (rejected['status'], rejected['error'], rejected['total_tokens'], rejected['duration_ms'] is not None) == ('rejected', 'http 404', None, True)
    assert (invalid['status'], invalid['error']) == ('failed', 'invalid')
    # 没拿到可用响应的不计配额；受理后结构不对的那一笔照常计数（渠道已计费）。
    assert len(ledger.events('LC-a', at(-1), at(24 * 400))) == 1


def test_tool_turn_outcomes(ledger, monkeypatch):
    config = {**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(dict(
        choices=[dict(message=dict(content='', tool_calls=[CALL]), finish_reason='tool_calls')], usage=dict(prompt_tokens=100, completion_tokens=40))))
    model_transport.tool_turn(config, MESSAGES, TOOLS)
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(dict(
        choices=[dict(message=dict(content='', tool_calls=[dict(CALL, function=dict(name='lookup', arguments='not json'))]))])))
    with pytest.raises(ValueError):
        model_transport.tool_turn(config, MESSAGES, TOOLS)
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: StatusResponse(500))
    with pytest.raises(ValueError):
        model_transport.tool_turn(config, MESSAGES, TOOLS)
    ok, invalid, rejected = rows(ledger)
    assert (ok['purpose'], ok['status'], ok['output_chars']) == ('agent_turn', 'ok', len('lookup') + len('{"q":"x"}'))
    assert (invalid['status'], invalid['error']) == ('failed', 'invalid')
    assert (rejected['status'], rejected['error']) == ('rejected', 'http 500')


# ── 传输层：流式工具轮的停止与拒收 ─────────────────────────────────────────────

TOOL_LINES = [
    chunk(dict(reasoning_content='想一想')),
    chunk(dict(tool_calls=[dict(index=0, id='c1', function=dict(name='lookup', arguments='{"q":'))])),
    chunk(dict(tool_calls=[dict(index=0, function=dict(arguments='"x"}'))]), finish='tool_calls'),
    'data: ' + json.dumps({'choices': [], 'usage': dict(prompt_tokens=50, completion_tokens=60, completion_tokens_details=dict(reasoning_tokens=10))}),
    'data: [DONE]',
]


def test_stream_turn_records_tool_call_output(ledger, monkeypatch):
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FakeStream(TOOL_LINES))
    assistant, usage, reasoning = model_transport.stream_turn({**OPENAI_CONFIG, 'saved_channel_id': 'LC-a'}, MESSAGES, TOOLS)
    assert assistant['tool_calls'][0]['function']['arguments'] == '{"q":"x"}' and reasoning == '想一想'
    [row] = rows(ledger)
    assert (row['status'], row['output_chars'], row['reasoning_chars']) == ('ok', len('lookup{"q":"x"}'), 3)
    # 整轮只有工具调用：有首 token、没有正文首字。
    assert (row['completion_tokens'], row['reasoning_tokens'], row['first_text_ms']) == (60, 10, None)
    assert row['first_token_ms'] is not None and row['duration_ms'] >= row['first_token_ms']


def test_stream_turn_stop_is_not_recorded_as_a_failure(ledger, monkeypatch):
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FakeStream(
        stream_lines('先出来一截', dict(prompt_tokens=1, completion_tokens=1))))
    seen = []
    model_transport.stream_turn(OPENAI_CONFIG, MESSAGES, TOOLS, on_delta=seen.append, should_stop=lambda: bool(seen))
    # 用户在出字之前就停止：半截轮次校验不过会抛错，但账要闭合成「停止」而不是「断流」。
    with pytest.raises(ValueError):
        model_transport.stream_turn(OPENAI_CONFIG, MESSAGES, TOOLS, should_stop=lambda: True)
    stream = ClosableStream(stream_lines('说了一半'))
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: stream)
    with pytest.raises(ValueError):
        model_transport.stream_turn(OPENAI_CONFIG, MESSAGES, TOOLS, register_abort=lambda fn: setattr(stream, 'abort', fn) or (lambda: None),
                                    on_delta=lambda piece: stream.abort())
    first, early, aborted = rows(ledger)
    assert [(row['status'], row['error'], row['total_tokens']) for row in (first, early, aborted)] == [
        ('stopped', '', None), ('stopped', 'stopped', None), ('stopped', 'transport', None)]
    assert (first['output_chars'], first['first_text_ms'] is not None) == (5, True)


def test_stream_turn_rejection_and_validation_failure(ledger, monkeypatch):
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FailingStream([], status=429))
    with pytest.raises(model_transport.RateLimitError):
        model_transport.stream_turn(OPENAI_CONFIG, MESSAGES, TOOLS)
    monkeypatch.setattr(httpx.Client, 'stream', lambda self, method, url, **kwargs: FakeStream([
        chunk(dict(tool_calls=[dict(index=0, id='c1', function=dict(name='lookup', arguments='not json'))]), finish='tool_calls'),
        'data: ' + json.dumps({'choices': [], 'usage': dict(prompt_tokens=5, completion_tokens=9)}), 'data: [DONE]']))
    with pytest.raises(ValueError):
        model_transport.stream_turn(OPENAI_CONFIG, MESSAGES, TOOLS)
    rejected, invalid = rows(ledger)
    assert (rejected['status'], rejected['error']) == ('rejected', 'http 429')
    # 校验不过的轮次此前会留下一笔永远不闭合的账（token 永远是空）。
    assert (invalid['status'], invalid['error'], invalid['total_tokens']) == ('failed', 'invalid', 14)


# ── 统计口径 ───────────────────────────────────────────────────────────────────

def row(**fields):
    base = dict(created_at=at(1).isoformat(), channel_id='LC-a', model='m', purpose='agent_stream', conversation_id='',
                feature='interview_runs._turn_execute', reasoning='on', status='ok', error='', prompt_tokens=10,
                completion_tokens=100, total_tokens=110, cached_tokens=None, reasoning_tokens=None,
                first_token_ms=1000, first_text_ms=1500, duration_ms=11000, output_chars=150, reasoning_chars=50)
    base.update(fields)
    return base


def report(*rows_, limit=6):
    return _latency_report(list(rows_), hours=24, since=at(-24), now=at(0), limit=limit)


def test_percentile_is_nearest_rank():
    assert percentile([], 0.5) is None and percentile([None], 0.9) is None
    values = [1000 * index for index in range(1, 11)]
    assert percentile(values, 0.5) == 5000 and percentile(values, 0.9) == 9000 and percentile(values, 1) == 10000


def test_report_percentiles_speed_and_reasoning_share():
    waits = [1000 * index for index in range(1, 11)]
    data = [row(first_text_ms=wait, first_token_ms=1000, duration_ms=21000, completion_tokens=600) for wait in waits]
    # 停止的：首字等到了照算，半截的整轮不算；断流的：正文没出来就不进首字分位；拒收的：根本没进上游。
    data += [row(status='stopped', duration_ms=999999, completion_tokens=None),
             row(status='failed', error='timeout', duration_ms=888888, first_text_ms=None),
             row(status='rejected', error='http 429', duration_ms=777777, first_token_ms=None, first_text_ms=None)]
    result = report(*data)
    assert (result['calls'], result['counted'], result['ok'], result['stopped'], result['failed'], result['rejected']) == (13, 12, 10, 1, 1, 1)
    # 十个正常轮次 + 一个停止的（首字 1500ms）：11 个样本。
    assert (result['first_text_n'], result['first_text_p50'], result['first_text_p90']) == (11, 5000, 9000)
    assert result['first_token_p50'] == 1000
    assert (result['duration_p50'], result['duration_p90']) == (21000, 21000)
    # 速度 = 输出 token ÷（整轮 − 首 token）：600 ÷ 20s = 30；输出太短或出字窗口不足半秒的不算。
    assert (result['speed_n'], result['speed_p50'], result['speed_p10']) == (10, 30.0, 30.0)
    assert report(row(completion_tokens=10))['speed_n'] == 0
    assert report(row(first_token_ms=10900, duration_ms=11000))['speed_n'] == 0
    # 推理占比：渠道回传了推理 token 就按 token 算；没回传的按流式记下的推理 / 输出字数估。
    assert (result['reasoning_share'], result['reasoning_basis']) == (0.25, 'chars')
    assert report(row(reasoning_tokens=60), row(reasoning_tokens=30))['reasoning_basis'] == 'tokens'
    assert report(row(reasoning_tokens=60), row(reasoning_tokens=30))['reasoning_share'] == 0.45
    assert report(row(reasoning_chars=300, output_chars=100), row(reasoning_chars=0, output_chars=100))['reasoning_share'] == 0.6
    assert (report(row(output_chars=0, reasoning_chars=0))['reasoning_share'], report(row(output_chars=0, reasoning_chars=0))['reasoning_basis']) == (None, None)


def test_report_groups_by_feature_with_reasoning_levels():
    result = report(
        row(feature='interview_runs._turn_execute', reasoning='on', model='glm-a', first_text_ms=9000),
        row(feature='interview_runs._turn_execute', reasoning='on', model='glm-b', first_text_ms=11000),
        row(feature='interview_runs._turn_execute', reasoning='off', model='glm-a', first_text_ms=1000),
        row(feature='semantic._llm', purpose='complete', reasoning='', first_token_ms=None, first_text_ms=None, duration_ms=4000, model='x'),
        row(feature='semantic._llm', purpose='complete', reasoning='', status='rejected', error='http 429', first_token_ms=None, first_text_ms=None, duration_ms=300, model='x'),
        row(feature='', reasoning='', status='', first_token_ms=None, first_text_ms=None, duration_ms=None))
    interview, semantic, legacy = result['features']
    assert [item['calls'] for item in result['features']] == [3, 2, 1]
    assert (interview['label'], interview['models'], interview['first_text_p50']) == ('模拟面试对话轮', ['glm-a', 'glm-b'], 9000)
    assert [(level['level'], level['label'], level['calls'], level['first_text_p50']) for level in interview['levels']] == [
        ('on', '开', 2, 9000), ('off', '关', 1, 1000)]
    # 拒收的调用同样归到发起它的功能下：这个功能的失败率才看得见。
    assert (semantic['label'], semantic['rejected'], semantic['duration_p50'], semantic['levels'][0]['label']) == ('语义拆解', 1, 4000, '未配档位')
    assert legacy['label'] == '早期记录（未归属）'
    assert result['statuses'] == [dict(status='ok', label='正常', count=4), dict(status='rejected', label='上游拒收', count=1),
                                  dict(status='other', label='早期记录（未观测）', count=1)]
    assert result['failure_reasons'] == [dict(status='rejected', error='http 429', count=1)]


def test_report_slowest_waits_and_failure_reasons():
    result = report(
        row(first_text_ms=5000, duration_ms=20000),                                             # 流式：等到第一段正文 5s
        row(purpose='complete', feature='x.f', first_token_ms=None, first_text_ms=None, duration_ms=30000),  # 非流式：整份返回才是等待
        row(status='rejected', error='http 504', first_token_ms=None, first_text_ms=None, duration_ms=8000),
        row(status='failed', error='timeout', first_text_ms=None, duration_ms=7000),
        row(status='rejected', error='http 504', first_token_ms=None, first_text_ms=None, duration_ms=None),
        row(status='failed', error='timeout', first_text_ms=None, duration_ms=None), limit=3)
    assert [(item['wait_ms'], item['status'], item['error']) for item in result['slowest']] == [
        (30000, 'ok', ''), (8000, 'rejected', 'http 504'), (7000, 'failed', 'timeout')]
    assert (result['slowest'][0]['feature'], result['slowest'][0]['model']) == ('x.f', 'm')
    assert result['failure_reasons'] == [dict(status='rejected', error='http 504', count=2), dict(status='failed', error='timeout', count=2)]
    assert (result['hours'], result['since'], result['server_time']) == (24, at(-24).isoformat(), at(0).isoformat())


# ── 接口 ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def test_latency_endpoint_reads_the_ledger_and_clamps_the_window(client):
    empty = client.get('/api/usage/latency').json()
    assert (empty['calls'], empty['features'], empty['slowest'], empty['hours']) == (0, [], [], 24)
    ledger = client.app.state.usage_ledger
    now = datetime.now(timezone.utc)
    ledger.record(channel_id='LC-a', model='m', purpose='complete', feature='semantic._llm', reasoning='high',
                  usage=dict(prompt_tokens=1, completion_tokens=2), timing=dict(duration_ms=4200), output_chars=8, at=now.isoformat())
    ledger.record(channel_id='LC-a', model='m', purpose='agent_stream', feature='general_agent._loop', status='rejected', error='timeout',
                  timing=dict(duration_ms=60000), at=now.isoformat())
    ledger.record(channel_id='LC-a', model='m', purpose='complete', status='rejected', error='http 429', at=(now - timedelta(days=3)).isoformat())
    day = client.get('/api/usage/latency').json()
    assert (day['calls'], day['counted'], day['rejected']) == (2, 1, 1)
    assert [item['label'] for item in day['features']] == ['全局对话', '语义拆解']
    assert day['features'][1]['duration_p50'] == 4200 and day['features'][1]['levels'][0]['label'] == '高'
    assert [(item['wait_ms'], item['label']) for item in day['slowest']] == [(60000, '全局对话'), (4200, '语义拆解')]
    assert client.get('/api/usage/latency', params=dict(hours=168)).json()['calls'] == 3
    assert client.get('/api/usage/latency', params=dict(hours=1)).json()['calls'] == 2
    assert client.get('/api/usage/latency', params=dict(hours=999999)).json()['hours'] == int(RETENTION.total_seconds() // 3600)
    assert client.get('/api/usage/latency', params=dict(hours=0)).json()['hours'] == 1
    assert client.get('/api/usage/latency', params=dict(hours='abc')).status_code == 422


def test_connection_test_is_attributed_to_the_channel(client, monkeypatch):
    channel = client.post('/api/settings/llm-channels', json=dict(
        name='冒烟渠道', channel='custom', protocol='openai', url='https://relay.example/v1', model='m',
        models=['m'], key='sk-test', quota=dict(five_hour=10))).json()['channel']
    monkeypatch.setattr(httpx.Client, 'post', lambda self, url, **kwargs: FakeResponse(
        dict(choices=[dict(message=dict(content='OK'), finish_reason='stop')], usage=dict(prompt_tokens=3, completion_tokens=1))))
    tested = client.post('/api/settings/models/test', json=dict(
        target='llm', channel_id=channel['id'],
        config=dict(mode='remote', channel='custom', protocol='openai', url=channel['url'], model=channel['model'])))
    assert tested.status_code == 200, tested.text
    ledger = client.app.state.usage_ledger
    [row] = rows(ledger)
    # 测的就是已保存的渠道地址：这次调用归到渠道头上，配额浮窗按渠道结算时才数得到它。
    assert (row['channel_id'], row['feature'], row['status']) == (channel['id'], 'settings._probe', 'ok')
    assert client.get('/api/usage/quota').json()['channels'][0]['five_hour']['requests'] == 1


def test_ledger_reading_failure_is_reported_not_hidden_as_empty(tmp_path):
    class Locked:
        def connection(self):
            raise RuntimeError('database is locked')

    with pytest.raises(RuntimeError):
        latency_snapshot(Locked(), now=at(0))  # 读不出来就让接口报错（前端落错误态 + 重试），不谎报成「还没有调用」
