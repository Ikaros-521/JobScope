import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app

from test_chat_runs import await_run, join_worker, sse_chunk, stream_scripted


@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def configure(client):
    assert client.put('/api/settings/models', json={'llm': dict(mode='remote', url='https://fixture.example/v1', model='fixture', protocol='openai')}).status_code == 200


def fake_summary_post(monkeypatch, summary='### 📋 上下文压缩摘要\n\n用户咨询了岗位与薪资比较。', before_reply=None):
    """拦截 complete() 的非流式请求，返回固定摘要文本。"""
    captured = []
    original = httpx.Client.post

    def post(self, url, **kwargs):
        from fastapi.testclient import TestClient
        if isinstance(self, TestClient):
            return original(self, url, **kwargs)
        captured.append(dict(url=str(url), headers=dict(kwargs.get('headers', {})), json=json.loads(json.dumps(kwargs['json']))))
        if before_reply:
            before_reply()
        class _Response:
            status_code = 200
            content = b'{}'
            def raise_for_status(self):
                return None
            def json(self):
                return {'choices': [{'message': {'content': summary}}]}
        return _Response()

    monkeypatch.setattr(httpx.Client, 'post', post)
    return captured


def build_history(client, rounds=3):
    """未配置模型时研究模式走本地摘录兜底，快速堆出 user/assistant 成对历史。"""
    conversation_id = None
    for index in range(rounds):
        body = {'message': f'历史问题{index + 1}', 'agent_mode': 'research'}
        if conversation_id:
            body['conversation_id'] = conversation_id
        run = client.post('/api/chat/runs', json=body).json()
        await_run(client, run['run_id'])
        conversation_id = run['conversation_id']
    return conversation_id


def _compress(client, conversation_id):
    """起压缩 run 并等 worker 收尾；返回 (result, error_message, start_status)。"""
    start = client.post(f'/api/conversations/{conversation_id}/compress/runs')
    if start.status_code != 200:
        return None, start.json().get('detail'), start.status_code
    handle = client.app.state.compress_runs.get(start.json()['run_id'])
    handle.thread.join(timeout=15)
    assert handle.done
    for kind, frame in handle.events:
        if kind == 'done':
            return frame['result'], None, 200
    return None, handle.error, 200


def test_compress_folds_old_messages_and_inserts_checkpoint(client, monkeypatch):
    conversation_id = build_history(client, rounds=3)
    assert len(client.get(f'/api/conversations/{conversation_id}').json()['messages']) == 6

    configure(client)
    captured = fake_summary_post(monkeypatch)
    result, err, _status = _compress(client, conversation_id)
    assert err is None
    assert result['compacted_count'] == 2  # 保留最近 4 条，前面的 2 条被折叠

    stored = client.get(f'/api/conversations/{conversation_id}').json()['messages']
    assert len(stored) == 7
    assert stored[0]['compacted'] is True and stored[1]['compacted'] is True
    checkpoint = stored[2]
    assert checkpoint['kind'] == 'compaction' and checkpoint['compacted_count'] == 2
    assert checkpoint['content'].startswith('### 📋 上下文压缩摘要')
    assert not stored[3].get('compacted')
    # 摘要请求确实把可折叠历史转录给了模型
    transcript = captured[0]['json']['messages'][-1]['content']
    assert '历史问题1' in transcript and '历史问题3' not in transcript

    # 重复压缩：只剩检查点可折叠，数量不足直接拒绝
    result, err, _status = _compress(client, conversation_id)
    assert result is None and '暂无需压缩' in err


def test_compress_guards_unconfigured_and_short_history(client, tmp_path):
    conversation_id = build_history(client, rounds=1)
    configure(client)
    # 只有 2 条消息：无可折叠内容；会话不存在 → worker 内 error 帧
    result, err, _status = _compress(client, conversation_id)
    assert result is None and '暂无需压缩' in err
    result, err, _status = _compress(client, 'missing')
    assert result is None and '不存在' in err

    # 未配置模型：独立数据目录的新实例验证 error 帧
    with TestClient(create_app(tmp_path / 'guard-db')) as bare:
        conversation2 = build_history(bare, rounds=3)
        result, err, _status = _compress(bare, conversation2)
        assert result is None and '压缩上下文需要先配置对话模型' in err


def test_active_run_blocks_compress_then_unblocks(client, monkeypatch):
    conversation_id = build_history(client, rounds=3)
    configure(client)
    stream_scripted(monkeypatch, [ [sse_chunk({'delta': {'reasoning_content': '推理中'}}), 'data: [DONE]'] ], delay=0.5)
    run = client.post('/api/chat/runs', json={'message': '正在生成', 'conversation_id': conversation_id, 'agent_mode': 'general'}).json()
    assert client.post(f'/api/conversations/{conversation_id}/compress/runs').status_code == 409
    client.post(f"/api/chat/runs/{run['run_id']}/cancel")
    join_worker(client, run['run_id'])
    fake_summary_post(monkeypatch)
    result, err, _status = _compress(client, conversation_id)
    assert err is None


def test_compacted_history_excluded_from_model_context(client, monkeypatch):
    conversation_id = build_history(client, rounds=3)
    configure(client)
    fake_summary_post(monkeypatch)
    result, err, _status = _compress(client, conversation_id)
    assert err is None

    captured = stream_scripted(monkeypatch, [[sse_chunk({'delta': {'content': '完成'}}), 'data: [DONE]']])
    run = client.post('/api/chat/runs', json={'message': '压缩后再问', 'conversation_id': conversation_id, 'agent_mode': 'general'}).json()
    await_run(client, run['run_id'])
    join_worker(client, run['run_id'])
    messages = captured[0]['messages']
    blob = json.dumps(messages, ensure_ascii=False)
    assert '历史问题1' not in blob  # 已折叠的旧消息不再进入模型上下文
    assert '上下文压缩摘要' in blob  # 摘要检查点保留，模型能引用
    assert '压缩后再问' in messages[-1]['content']


def test_compress_uses_conversation_channel_and_model(client, monkeypatch):
    conversation_id = build_history(client, rounds=3)
    configure(client)
    saved = client.post('/api/settings/llm-channels', json=dict(
        name='压缩渠道', channel='custom', url='https://compress.example/v1', model='chan-model', key='sk-chan')).json()['channel']
    assert client.patch(f'/api/conversations/{conversation_id}', json={'llm_channel': saved['id']}).status_code == 200
    captured = fake_summary_post(monkeypatch)
    result, err, _status = _compress(client, conversation_id)
    assert err is None
    request = captured[0]
    assert request['url'] == 'https://compress.example/v1/chat/completions'
    assert request['json']['model'] == 'chan-model'
    assert request['headers'].get('Authorization') == 'Bearer sk-chan'


def test_compress_discards_summary_when_history_changes_midway(client, monkeypatch):
    conversation_id = build_history(client, rounds=3)
    configure(client)
    repo = client.app.state.repo

    def mutate():
        repo.append_messages(conversation_id, [dict(role='user', content='压缩期间的新消息')])

    fake_summary_post(monkeypatch, before_reply=mutate)
    result, err, _status = _compress(client, conversation_id)
    assert result is None and err  # 历史漂移被 repo 闸挡下，error 帧说明历史未被修改
    stored = client.get(f'/api/conversations/{conversation_id}').json()['messages']
    # 摘要没有落库：没有检查点，也没有任何折叠标记。
    assert not any(item.get('kind') == 'compaction' for item in stored)
    assert not any(item.get('compacted') for item in stored)
    assert stored[-1]['content'] == '压缩期间的新消息'


def test_recompression_uses_previous_summary_and_new_messages(client, monkeypatch):
    conversation_id = build_history(client, rounds=3)
    configure(client)
    fake_summary_post(monkeypatch, summary='### 📋 上下文压缩摘要\n\n第一轮摘要：用户在比较岗位薪资。')
    result, err, _status = _compress(client, conversation_id)
    assert err is None
    # 继续对话，产生摘要之后的新消息；统一 Agent 使用流式模型调用。
    stream_scripted(monkeypatch, [[sse_chunk({'delta': {'content': '继续回答'}}), 'data: [DONE]'] for _ in range(3)])
    for index in range(3):
        run = client.post('/api/chat/runs', json={'message': f'压缩后问题{index + 1}', 'conversation_id': conversation_id}).json()
        await_run(client, run['run_id'])

    captured = fake_summary_post(monkeypatch, summary='### 📋 上下文压缩摘要\n\n第二轮摘要。')
    result, err, _status = _compress(client, conversation_id)
    assert err is None
    transcript = captured[0]['json']['messages'][-1]['content']
    assert '第一轮摘要' in transcript  # 上一份摘要参与下一轮压缩，信息不丢
    assert '压缩后问题1' in transcript


def test_summary_chunks_keep_every_message_whole():
    from jobscope.main import SUMMARY_CHUNK_CHARS, _summary_chunks
    long_text = '证' * 9000
    messages = [dict(role='user', content=long_text + '甲'), dict(role='assistant', content=long_text + '乙'), dict(role='user', content='短消息')]
    chunks = _summary_chunks(messages)
    assert len(chunks) >= 2
    joined = '\n\n'.join(chunks)
    assert (long_text + '甲') in joined and (long_text + '乙') in joined and '短消息' in joined
    assert all(len(chunk) <= SUMMARY_CHUNK_CHARS + 10000 for chunk in chunks)


def test_should_auto_compress_thresholds():
    from jobscope.compress_runs import should_auto_compress
    assert not should_auto_compress([dict(role='user', content='短')] * 10)  # 折叠量不足阈值
    big = [dict(role='user', content='长' * 5000) for _ in range(6)] + [dict(role='assistant', content='回')] * 4
    assert should_auto_compress(big)
    compacted = [dict(role='user', content='长' * 5000, compacted=True) for _ in range(6)] + [dict(role='assistant', content='回')] * 4
    assert not should_auto_compress(compacted)  # 已折叠的不重复计


def test_auto_compress_triggers_after_successful_turn(client, monkeypatch):
    from types import SimpleNamespace
    from jobscope import compress_runs as compress_module
    configure(client)
    monkeypatch.setattr(compress_module, 'summarise_messages', lambda config, messages: '自动压缩摘要（测试）')
    repo = client.app.state.repo
    cid = repo.create_conversation({'kind': 'global'})
    big = '历史正文' * 750  # 3000 字/条 ×12 = 36000，可折叠 8 条 = 24000 ≥ 阈值 20000
    repo.append_messages(cid, [dict(role='user' if i % 2 == 0 else 'assistant', content=big) for i in range(12)])
    runs = client.app.state.runs
    compress_handle = runs._maybe_auto_compress(SimpleNamespace(conversation_id=cid), dict(answer='ok'))
    assert compress_handle is not None
    compress_handle.thread.join(timeout=15)
    messages = repo.get_conversation(cid)['messages']
    checkpoints = [m for m in messages if m.get('kind') == 'compaction']
    assert len(checkpoints) == 1 and '自动压缩摘要' in checkpoints[0]['content']


def test_auto_compress_guards_and_toggle(client, monkeypatch):
    from types import SimpleNamespace
    repo = client.app.state.repo
    runs = client.app.state.runs
    cid = repo.create_conversation({'kind': 'global'})
    big = '历史正文' * 750
    repo.append_messages(cid, [dict(role='user', content=big) for _ in range(12)])
    handle = SimpleNamespace(conversation_id=cid)
    # 失败/中断/待审批轮不触发
    assert runs._maybe_auto_compress(handle, dict(failed=True)) is None
    assert runs._maybe_auto_compress(handle, dict(interrupted=True)) is None
    # 开关关闭（PUT 完整系统设置，仅必填三项 + 本开关）
    saved = client.put('/api/settings/system', json={
        'chat_display_mode': 'merged', 'show_reasoning': True,
        'agent_limits': dict(max_model_calls=60, max_tool_calls=50, context_characters=160000, max_seconds=900),
        'chat_auto_compress': False})
    assert saved.status_code == 200 and saved.json()['chat_auto_compress'] is False
    assert runs._maybe_auto_compress(handle, dict(answer='ok')) is None


def test_summary_segments_refine_in_parallel(monkeypatch):
    """分段摘要并行提炼（2026-12-09 B3）：Barrier 证明 3 段同时跑（串行实现会在
    第二段处 Barrier 超时炸掉）；合并提示里段序保持，与串行版口径一致。"""
    import threading
    from jobscope.compress_runs import summarise_messages

    barrier = threading.Barrier(3, timeout=5)
    merge_prompts = []
    original = httpx.Client.post

    def post(self, url, **kwargs):
        from fastapi.testclient import TestClient
        if isinstance(self, TestClient):
            return original(self, url, **kwargs)
        prompt = kwargs['json']['messages'][-1]['content']

        class _Response:
            status_code = 200
            content = b'{}'

            def raise_for_status(self):
                return None

            def json(self):
                if '分段摘要' in prompt:
                    merge_prompts.append(prompt)
                    return {'choices': [{'message': {'content': 'MERGED'}}]}
                barrier.wait()  # 3 段并发到齐才放行；串行实现此处超时抛 BrokenBarrierError
                index = prompt.split('第 ', 1)[1].split('/', 1)[0]
                return {'choices': [{'message': {'content': f'P-{index}'}}]}

        return _Response()

    monkeypatch.setattr(httpx.Client, 'post', post)
    config = dict(url='https://fixture.example/v1/chat/completions', model='m', key='k', protocol='openai')
    messages = [dict(role='user', content='x' * 10000),
                dict(role='assistant', content='y' * 10000),
                dict(role='user', content='z' * 10000)]
    assert summarise_messages(config, messages) == 'MERGED'
    assert len(merge_prompts) == 1
    merged_prompt = merge_prompts[0]
    assert merged_prompt.index('P-1') < merged_prompt.index('P-2') < merged_prompt.index('P-3')
