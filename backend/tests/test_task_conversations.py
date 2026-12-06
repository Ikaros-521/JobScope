"""会话任务归组（批次 3 最后一项提案）：origin 标记贯通创建/列表/详情。

- 任务入口首轮 run 带 origin='task' → 会话落库 origin，列表与详情可见
- 普通新会话不带 origin → origin=''
- 已有会话续发不带 origin → origin 不被覆盖（任务会话继续聊仍是任务）
- origin='' 仅在创建时生效：普通会话不会被误标

复用 test_chat_runs 的假模型流范式（configure + stream_scripted + await_run）。
"""
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def configure(client):
    assert client.put('/api/settings/models', json={
        'llm': dict(mode='remote', url='https://fixture.example/v1', model='fixture', protocol='openai')
    }).status_code == 200


def sse_final(text):
    return [
        'data: ' + json.dumps({'choices': [{'delta': {'content': text[:len(text) // 2]}}]}),
        'data: ' + json.dumps({'choices': [{'delta': {'content': text[len(text) // 2:]}}]}),
        'data: [DONE]',
    ]


class FakeStreamResponse:
    def __init__(self, lines):
        self._lines = lines
        self.status_code = 200

    def raise_for_status(self):
        return None

    def close(self):
        return None

    def iter_lines(self):
        return iter(self._lines)


class FakeStream:
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return FakeStreamResponse(self._lines)

    def __exit__(self, *args):
        return False


def stream_scripted(monkeypatch, streams):
    original = httpx.Client.stream

    def stream(self, method, url, **kwargs):
        if isinstance(self, TestClient):
            return original(self, method, url, **kwargs)
        return FakeStream(streams.pop(0) if streams else [])

    monkeypatch.setattr(httpx.Client, 'stream', stream)


def await_run(client, run_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = client.get(f'/api/chat/runs/{run_id}').json()
        if status.get('done'):
            return status
        time.sleep(0.05)
    raise AssertionError('运行超时未完成')


def summaries(client):
    return {item['title']: item['origin'] for item in
            client.get('/api/conversations?scope=global').json()['conversations']}


def test_task_origin_roundtrip_and_persistence(client, monkeypatch):
    configure(client)
    stream_scripted(monkeypatch, [sse_final('任务答复完成。'), sse_final('任务会话里继续追问的答复。'), sse_final('普通会话的答复。')])

    # 1) 任务入口首轮：origin='task' 落库，列表与详情可见
    started = client.post('/api/chat/runs', json={
        'message': '请帮我补齐「甲公司」的求职参考数据。', 'agent_mode': 'general', 'origin': 'task',
    }).json()
    await_run(client, started['run_id'])
    conv_id = started['conversation_id']
    assert summaries(client).get(started['title']) == 'task'
    assert client.get(f'/api/conversations/{conv_id}').json()['origin'] == 'task'

    # 2) 任务会话里继续追问（不带 origin）：origin 不被覆盖
    continued = client.post('/api/chat/runs', json={
        'message': '继续追问', 'conversation_id': conv_id, 'agent_mode': 'general',
    }).json()
    await_run(client, continued['run_id'])
    assert client.get(f'/api/conversations/{conv_id}').json()['origin'] == 'task'

    # 3) 普通新会话不带 origin：origin=''
    normal = client.post('/api/chat/runs', json={
        'message': '随便聊聊', 'agent_mode': 'general',
    }).json()
    await_run(client, normal['run_id'])
    titles = summaries(client)
    assert titles.get(normal['title']) == ''
    assert titles.get(started['title']) == 'task'

    # 4) 普通会话发 origin=''（显式空串）：origin 仍为空，不会被误标
    again = client.post('/api/chat/runs', json={
        'message': '再聊一句', 'conversation_id': normal['conversation_id'], 'agent_mode': 'general',
    }).json()
    await_run(client, again['run_id'])
    assert client.get(f'/api/conversations/{normal["conversation_id"]}').json()['origin'] == ''


def test_origin_is_display_only_metadata(client, monkeypatch):
    """origin 不影响对话语义：任务会话续发仍走 general 通路、消息照常落库。"""
    configure(client)
    stream_scripted(monkeypatch, [sse_final('任务首轮。'), sse_final('任务续发。')])

    started = client.post('/api/chat/runs', json={
        'message': '第一问', 'agent_mode': 'general', 'origin': 'task',
    }).json()
    await_run(client, started['run_id'])
    conv_id = started['conversation_id']

    continued = client.post('/api/chat/runs', json={
        'message': '第二问', 'conversation_id': conv_id, 'agent_mode': 'general',
    }).json()
    await_run(client, continued['run_id'])
    detail = client.get(f'/api/conversations/{conv_id}').json()
    roles = [message['role'] for message in detail['messages']]
    assert roles == ['user', 'assistant', 'user', 'assistant']
    assert detail['origin'] == 'task'
