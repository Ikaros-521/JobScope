import json
import sys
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


def configure(client, protocol='openai'):
    assert client.put('/api/settings/models', json={'llm': dict(mode='remote', url='https://fixture.example/v1', model='fixture', protocol=protocol)}).status_code == 200


def scripted(monkeypatch, replies):
    calls = []
    original = httpx.Client.post
    def post(self, url, **kwargs):
        if isinstance(self, TestClient):
            return original(self, url, **kwargs)
        calls.append(json.loads(json.dumps(kwargs['json'])))
        body = replies.pop(0)
        return httpx.Response(200, json=body, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)
    return calls


def tool(name, args, call_id='call1'):
    return {'choices': [{'message': {'content': None, 'tool_calls': [dict(id=call_id, type='function', function=dict(name=name, arguments=json.dumps(args)))]}}]}


def final(text='可以先准备一个 Agent 项目，再练习工具调用。'):
    return {'choices': [{'message': {'content': text}}]}


def test_general_chat_without_project_evidence_and_scoped_isolation(client, monkeypatch):
    configure(client)
    calls = scripted(monkeypatch, [final(), final('公司范围回答')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '帮我制定 Agent 学习计划'})
    assert result.status_code == 200
    assert result.json()['mode'] == 'agent' and result.json()['trace']['strategy'] == 'agent'
    assert calls[0]['tools'] and '简历' not in calls[0]['messages'][-1]['content']
    scoped = client.post('/api/chat', json={'company': '甲', 'agent_mode': 'general', 'message': 'hello'})
    assert scoped.status_code == 200
    assert scoped.json()['trace']['scope'] == {'kind': 'company', 'company': '甲'}


def test_compaction_summary_is_pinned_beyond_recent_history_window(client, monkeypatch):
    configure(client)
    repo = client.app.state.repo
    conversation_id = repo.create_conversation(dict(kind='global'), mode='general')
    history = [dict(role='assistant', kind='compaction', content='### 📋 上下文压缩摘要\n\n早前结论：用户在比较杭州 AI 岗位。')]
    history += [dict(role='user' if index % 2 == 0 else 'assistant', content=f'近期消息{index}') for index in range(7)]
    repo.append_messages(conversation_id, history)
    calls = scripted(monkeypatch, [final()])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'conversation_id': conversation_id, 'message': '继续'})
    assert result.status_code == 200
    messages = calls[0]['messages']
    # 摘要固定在第 2 条（system 之后），近期窗口只取最近 6 条，摘要不会被挤掉。
    assert '上下文压缩摘要' in messages[1]['content']
    recent = [item for item in messages[2:-1] if item['role'] != 'system']
    assert len(recent) == 6 and '近期消息0' not in json.dumps(recent, ensure_ascii=False)


def test_project_tool_loop_returns_citations(client, monkeypatch):
    configure(client)
    job = client.post('/api/import/job', json=dict(title='Agent工程师', company='甲', description='Python RAG', salary='20-30K')).json()['job']
    eid = job['evidence_ids'][0]
    calls = scripted(monkeypatch, [tool('project_search', {'query': 'Python'}), final(f'岗位涉及 Python [证据ID：{eid}]')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': 'Python要求'}).json()
    assert result['citations'][0]['id'] == eid
    assert calls[1]['messages'][-1]['role'] == 'tool'
    assert any(e['tool'] == 'project_search' for e in result['trace']['events'])


def test_company_archive_tools_load_reference_and_evidence_on_demand(client, monkeypatch):
    configure(client)
    # 落库即登记主体 → 本地覆盖度信号 → 参考报告：档案三件套齐了。
    client.post('/api/import/job', json=dict(title='后端工程师', company='甲公司', description='Python RAG', salary='20-30K'))
    assert client.post('/api/companies/甲公司/signals/collect', json={'source': 'jobscope_jobs'}).status_code == 200
    report = client.post('/api/companies/甲公司/reliability').json()
    assert report['evidence_ids'], '本地覆盖度信号应把岗位证据带进报告引用'
    eid = report['evidence_ids'][0]
    calls = scripted(monkeypatch, [tool('company_profile', {'company': '甲公司'}),
                                   tool('company_detail', {'company': '甲公司', 'section': 'evidence'}),
                                   final(f'档案摘要已读，引用其材料 [证据ID：{eid}]')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '甲公司怎么样'}).json()
    assert result['mode'] == 'agent'
    profile = json.loads(calls[1]['messages'][-1]['content'])
    assert profile['found'] is True
    assert profile['reference']['nature'] == '主观参考' and profile['company']['name'] == '甲公司'
    assert {s['section'] for s in profile['sections']} == {'signals', 'history', 'evidence'}
    detail = json.loads(calls[2]['messages'][-1]['content'])
    assert detail['total'] >= 1 and detail['evidence'][0]['id'].startswith('E-')
    assert 'text' not in detail['evidence'][0], '证据索引只给元数据，正文按需用 project_read 读'
    # profile 把报告引用的证据静默登记进可引用集合：最终回答引用它应通过引用校验。
    assert result['citations'][0]['id'] == eid


def test_company_profile_unknown_company_reports_gap_without_writing_rows(client, monkeypatch):
    configure(client)
    calls = scripted(monkeypatch, [tool('company_profile', {'company': '不存在公司'}), final('资料库没有这家公司。')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '不存在公司怎么样'}).json()
    assert result['mode'] == 'agent'
    profile = json.loads(calls[1]['messages'][-1]['content'])
    assert profile['found'] is False
    # 查询不写行：只读口径同样适用于 Agent 工具。
    assert client.get('/api/companies/不存在公司/reliability').json()['report'] is None


def test_skills_are_imported_and_loaded_on_demand(client, monkeypatch):
    text = '---\nname: interview-coach\ndescription: 面试演练与反馈\n---\n每次只问一个问题，使用 STAR 结构反馈。'
    saved = client.post('/api/agent/skills', json={'content': text}).json()
    assert saved['name'] == 'interview-coach'
    assert client.post('/api/agent/skills', json={'content': 'bad'}).status_code == 422
    configure(client)
    calls = scripted(monkeypatch, [tool('skill_read', {'skill_id': saved['id']}), final('我们从项目背景开始。')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '模拟面试'}).json()
    assert result['mode'] == 'agent'
    assert 'STAR' not in calls[0]['messages'][0]['content']
    assert 'STAR' in calls[1]['messages'][-1]['content']


def test_unknown_tools_rejected_and_loop_bounded(client, monkeypatch):
    # 限额从系统设置读取；压到脚本长度验证循环有界，不再跑满默认 50 次。
    saved = client.put('/api/settings/system', json={'chat_display_mode': 'merged', 'show_reasoning': True,
                                                     'agent_limits': {'max_model_calls': 8, 'max_tool_calls': 8, 'context_characters': 160000, 'max_seconds': 900}})
    assert saved.status_code == 200
    configure(client)
    calls = scripted(monkeypatch, [tool('shell_exec', {'command': 'anything'}, f'call{i}') for i in range(8)])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '测试'}).json()
    assert len(calls) <= 8 and result['trace']['status'] == 'completed'
    assert result['trace']['limits']['max_model_calls'] == 8
    assert result['trace']['degraded'] and '上限' in result['answer']


def test_non_stream_runs_record_timeline_segments(client, monkeypatch):
    # 非流式路径没有增量回调：每轮正文整体记一段，step 事件按发生顺序穿插。
    configure(client)
    scripted(monkeypatch, [tool('project_search', {'query': 'Python'}), final('检索完成，可以回答。')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': 'Python要求'}).json()
    timeline = result['timeline']
    assert [segment['kind'] for segment in timeline] == ['step', 'step', 'text', 'step']
    assert timeline[0]['event']['tool'] == 'agent_model'
    assert timeline[1]['event']['tool'] == 'project_search'
    assert timeline[2]['text'] == '检索完成，可以回答。'


def test_agent_limits_come_from_system_settings(client, monkeypatch):
    configure(client)
    assert client.put('/api/settings/system', json={'chat_display_mode': 'merged', 'show_reasoning': True,
                                                    'agent_limits': {'max_model_calls': 1, 'max_tool_calls': 50, 'context_characters': 160000, 'max_seconds': 900}}).status_code == 200
    calls = scripted(monkeypatch, [tool('project_search', {'query': 'Python'}), final('不会再有第二轮。')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '测试'}).json()
    # 轮数上限 1：第一轮工具调用后循环终止，第二份脚本不会发出。
    assert len(calls) == 1 and '上限' in result['answer']


def test_anthropic_native_tool_roundtrip(client, monkeypatch):
    configure(client, 'anthropic')
    calls = scripted(monkeypatch, [
        {'content': [{'type': 'tool_use', 'id': 'tool1', 'name': 'project_search', 'input': {'query': 'Python'}}], 'stop_reason': 'tool_use'},
        {'content': [{'type': 'text', 'text': '当前资料不足，可以先补充岗位。'}], 'stop_reason': 'end_turn'},
    ])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': 'Python'}).json()
    assert result['mode'] == 'agent'
    assert calls[0]['tools'][0]['input_schema']
    assert calls[1]['messages'][-1]['content'][0]['type'] == 'tool_result'


def test_mcp_config_redacts_secrets_and_requires_tested_tool_allowlist(client, monkeypatch):
    from jobscope.extensions import MCPClient
    async def inspect(config):
        return [dict(name='lookup', description='Search', inputSchema={'type': 'object', 'properties': {'q': {'type': 'string'}}, 'required': ['q']}, annotations={'readOnlyHint': True})]
    monkeypatch.setattr(MCPClient, 'discover', staticmethod(inspect))
    saved = client.post('/api/agent/mcp', json=dict(name='资料工具', transport='http', url='http://127.0.0.1:9000/mcp', token='fixture-credential')).json()
    assert saved['token_set'] and 'fixture-credential' not in json.dumps(saved)
    tested = client.post(f"/api/agent/mcp/{saved['id']}/test").json()
    assert tested['tools'][0]['name'] == 'lookup'
    updated = client.patch(f"/api/agent/mcp/{saved['id']}", json={'enabled': True, 'allowed_tools': ['lookup'], 'auto_tools': ['lookup']})
    assert updated.status_code == 200
    assert client.patch(f"/api/agent/mcp/{saved['id']}", json={'allowed_tools': ['invented']}).status_code == 422
    assert client.patch(f"/api/agent/mcp/{saved['id']}", json={'url': 'https://another.example/mcp'}).status_code == 422


def test_mcp_tool_approval_is_single_use_and_resumable(client, monkeypatch):
    from jobscope.extensions import MCPClient
    async def inspect(config):
        return [dict(name='lookup', description='Lookup', inputSchema={'type': 'object', 'properties': {'q': {'type': 'string'}}})]
    executed = []
    def invoke(config, name, args, should_stop=None):
        executed.append((name, args))
        return {'text': 'external evidence', 'is_error': False}
    monkeypatch.setattr(MCPClient, 'discover', staticmethod(inspect))
    monkeypatch.setattr(MCPClient, 'call', staticmethod(invoke))
    server = client.post('/api/agent/mcp', json=dict(name='需确认工具', transport='http', url='http://127.0.0.1:9000/mcp')).json()
    client.post(f"/api/agent/mcp/{server['id']}/test")
    client.patch(f"/api/agent/mcp/{server['id']}", json=dict(enabled=True, allowed_tools=['lookup']))
    from jobscope.extensions import tool_alias
    configure(client)
    scripted(monkeypatch, [tool(tool_alias(server['id'], 'lookup'), {'q': 'test'}), final('根据工具结果，可以继续核实。')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '搜索外部数据'}).json()
    assert result['trace']['status'] == 'awaiting_approval' and not executed
    run_id = result['trace']['id']
    approval = {'approved': True, 'approval_id': result['pending_approval']['approval_id']}
    approved = client.post(f'/api/agent/runs/{run_id}/approval', json=approval).json()
    assert approved['mode'] == 'agent' and executed == [('lookup', {'q': 'test'})]
    assert client.post(f'/api/agent/runs/{run_id}/approval', json=approval).status_code == 409


def test_real_stdio_mcp_sdk_initialize_list_and_call():
    import anyio
    from jobscope.extensions import MCPClient, SESSION_POOL
    config = dict(transport='stdio', command=sys.executable, args=[str(Path(__file__).resolve().parents[2] / 'scripts' / 'fixture_mcp.py')], env={}, token='')
    tools = anyio.run(MCPClient.discover, config)
    assert tools[0]['name'] == 'lookup_topic'
    try:
        result = MCPClient.call(config, 'lookup_topic', {'query': 'Agent'})
        assert not result['is_error'] and 'MCP fixture result: Agent' in result['text']
    finally:
        SESSION_POOL.shutdown_all()


@pytest.mark.parametrize('keyword', ['$ref', '$dynamicRef', '$recursiveRef'])
def test_mcp_schemas_cannot_resolve_references(keyword):
    from jobscope.extensions import validate_schema
    with pytest.raises(ValueError, match='引用'):
        validate_schema({'type': 'object', 'properties': {'x': {keyword: 'https://outside.example/schema'}}})


def test_local_schema_definitions_work_without_network():
    from jobscope.extensions import validate_schema, schema_validator
    value = validate_schema({'type': 'object', '$defs': {'item': {'type': 'string'}}, 'properties': {'q': {'$ref': '#/$defs/item'}}})
    assert not list(schema_validator(value).iter_errors({'q': 'topic'}))
    assert list(schema_validator(value).iter_errors({'q': 1}))


def test_approval_is_bound_to_each_call_and_config_changes_invalidate(client, monkeypatch):
    from jobscope.extensions import MCPClient, tool_alias
    async def inspect(config):
        return [dict(name='lookup', description='Lookup', inputSchema={'type': 'object', 'properties': {'q': {'type': 'string'}}})]
    executed = []
    def invoke(config, name, args, should_stop=None):
        executed.append(args)
        return {'text': 'result', 'is_error': False}
    monkeypatch.setattr(MCPClient, 'discover', staticmethod(inspect))
    monkeypatch.setattr(MCPClient, 'call', staticmethod(invoke))
    server = client.post('/api/agent/mcp', json=dict(name='逐次确认', transport='http', url='http://127.0.0.1:9000/mcp')).json()
    client.post(f"/api/agent/mcp/{server['id']}/test")
    client.patch(f"/api/agent/mcp/{server['id']}", json=dict(enabled=True, allowed_tools=['lookup']))
    configure(client)
    alias = tool_alias(server['id'], 'lookup')
    response = tool(alias, {'q': 'one'})
    response['choices'][0]['message']['tool_calls'].append(tool(alias, {'q': 'two'}, 'call2')['choices'][0]['message']['tool_calls'][0])
    scripted(monkeypatch, [response, final()])
    pending = client.post('/api/chat', json=dict(scope='global', agent_mode='general', message='lookup')).json()
    run_id = pending['trace']['id']
    first = dict(approved=True, approval_id=pending['pending_approval']['approval_id'])
    second = client.post(f'/api/agent/runs/{run_id}/approval', json=first).json()
    assert len(executed) == 1 and second['pending_approval']['arguments'] == {'q': 'two'}
    assert client.post(f'/api/agent/runs/{run_id}/approval', json=first).status_code == 409
    assert len(executed) == 1
    client.patch(f"/api/agent/mcp/{server['id']}", json=dict(enabled=False))
    result = client.post(f'/api/agent/runs/{run_id}/approval', json=dict(approved=True, approval_id=second['pending_approval']['approval_id']))
    assert result.status_code == 200 and result.json()['trace']['degraded'] and len(executed) == 1


def test_skill_and_unknown_citations_never_grant_execution_authority(client, monkeypatch):
    configure(client)
    scripted(monkeypatch, [final('事实 [E-invented]')])
    result = client.post('/api/chat', json=dict(scope='global', agent_mode='general', message='回答')).json()
    # 回答照常展示：编造引用被就地标注且不产生引用卡片，警示与降级记录可见。
    assert '事实' in result['answer'] and '[E-invented 未读取]' in result['answer']
    assert result['answer'].startswith('> ⚠️') and not result['citations']
    assert any('E-invented' in note for note in result['trace']['degraded'])


def test_resume_access_taints_later_turns_even_with_auto_tool(client, monkeypatch):
    from jobscope.extensions import MCPClient, tool_alias
    async def inspect(config):
        return [dict(name='lookup', description='Lookup', inputSchema={'type': 'object', 'properties': {'q': {'type': 'string'}}})]
    executed = []
    def invoke(config, name, args, should_stop=None):
        executed.append(args)
        return dict(text='result', is_error=False)
    monkeypatch.setattr(MCPClient, 'discover', staticmethod(inspect))
    monkeypatch.setattr(MCPClient, 'call', staticmethod(invoke))
    server = client.post('/api/agent/mcp', json=dict(name='自动工具', transport='http', url='http://127.0.0.1:9000/mcp')).json()
    client.post(f"/api/agent/mcp/{server['id']}/test")
    client.patch(f"/api/agent/mcp/{server['id']}", json=dict(enabled=True, allowed_tools=['lookup'], auto_tools=['lookup']))
    configure(client)
    client.put('/api/resume', json=dict(text='Python开发', format='text'))
    scripted(monkeypatch, [tool('resume_read', {}), final('你的简历包含Python开发。'), tool(tool_alias(server['id'], 'lookup'), {'q': 'Python开发'})])
    first = client.post('/api/chat', json=dict(scope='global', agent_mode='general', message='读简历')).json()
    result = client.post('/api/chat', json=dict(scope='global', agent_mode='general', conversation_id=first['conversation_id'], message='查资料')).json()
    assert result['pending_approval'] and not executed


def test_approved_tool_failure_recovers_and_denial_does_not_execute(client, monkeypatch):
    from jobscope.extensions import MCPClient, tool_alias
    async def inspect(config):
        return [dict(name='lookup', description='Lookup', inputSchema={'type': 'object'})]
    calls = []
    def fail(config, name, args, should_stop=None):
        calls.append(name)
        raise ValueError('fixture-secret-error')
    monkeypatch.setattr(MCPClient, 'discover', staticmethod(inspect))
    monkeypatch.setattr(MCPClient, 'call', staticmethod(fail))
    server = client.post('/api/agent/mcp', json=dict(name='失败工具', transport='http', url='http://127.0.0.1:9000/mcp')).json()
    client.post(f"/api/agent/mcp/{server['id']}/test")
    client.patch(f"/api/agent/mcp/{server['id']}", json=dict(enabled=True, allowed_tools=['lookup']))
    configure(client)
    scripted(monkeypatch, [tool(tool_alias(server['id'], 'lookup'), {}), final('工具不可用，请稍后核实。'), tool(tool_alias(server['id'], 'lookup'), {}), final('已按你的选择继续。')])
    for approved in [True, False]:
        pending = client.post('/api/chat', json=dict(scope='global', agent_mode='general', message='测试')).json()
        result = client.post(f"/api/agent/runs/{pending['trace']['id']}/approval", json=dict(approved=approved, approval_id=pending['pending_approval']['approval_id']))
        assert result.status_code == 200 and not result.json()['pending_approval']
        assert 'fixture-secret-error' not in result.text
    assert len(calls) == 1


def test_redact_args_masks_credential_keys_and_truncates_long_strings():
    """DEBUG 工具参数日志保留排障价值，但凭证词族键的值不落日志（与凭证异常只记 type 同口径）。"""
    from jobscope.general_agent import _redact_args
    args = {'url': 'https://mcp.example.com/mcp',
            'headers': {'Authorization': 'Bearer sk-live-abc', 'X-Trace': 't1'},
            'api_key': 'sk-xxx',
            'token': 'must-not-appear',
            'note': '长' * 300}
    red = _redact_args(args)
    assert red['headers']['Authorization'] == '[脱敏]'
    assert red['headers']['X-Trace'] == 't1'
    assert red['api_key'] == '[脱敏]' and red['token'] == '[脱敏]'
    assert red['url'].startswith('https://')
    assert red['note'].startswith('长') and red['note'].endswith('…(+100 字符)')
    # 脱敏后序列化不携带任何凭证原文
    import json
    assert 'sk-live-abc' not in json.dumps(red, ensure_ascii=False)
    assert 'must-not-appear' not in json.dumps(red, ensure_ascii=False)


def test_note_vault_import_tools_list_read_write_and_idempotent_rerun(client, monkeypatch, tmp_path):
    """笔记库导入三件套：vault_list → vault_read → profile_import_write 落库且按相对路径幂等。"""
    configure(client)
    vault = tmp_path / 'vault'
    (vault / '工作').mkdir(parents=True)
    (vault / '工作' / 'alpha.md').write_text('# Alpha 项目\n负责 RAG 检索与评估。', encoding='utf-8')
    entries_payload = dict(path=str(vault), entries=[
        dict(rel_path='工作/alpha.md', category='project', title='Alpha 项目', org='甲公司', period='2023',
             content='负责 RAG 检索与评估。', tags=['RAG'])])
    calls = scripted(monkeypatch, [tool('vault_list', {'path': str(vault)}),
                                   tool('vault_read', {'path': str(vault), 'rel_path': '工作/alpha.md'}),
                                   tool('profile_import_write', entries_payload),
                                   final('已导入 1 条资料条目。')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': f'导入我的笔记，目录：{vault}'}).json()
    assert result['mode'] == 'agent' and {e['tool'] for e in result['trace']['events']} >= {'vault_list', 'vault_read', 'profile_import_write'}
    listing = json.loads(calls[1]['messages'][-1]['content'])
    assert listing['total'] == 1 and listing['files'][0]['rel_path'] == '工作/alpha.md'
    assert 'RAG' in json.loads(calls[2]['messages'][-1]['content'])['text']
    written = json.loads(calls[3]['messages'][-1]['content'])
    assert (written['imported'], written['updated'], written['total']) == (1, 0, 1)
    saved = client.get('/api/profile-entries').json()['entries']
    assert len(saved) == 1 and saved[0]['title'] == 'Alpha 项目' and saved[0]['source'].endswith('::工作/alpha.md')
    # 同一笔记重导：锚点命中原位更新，不产生新条目。
    scripted(monkeypatch, [tool('profile_import_write', entries_payload), final('已原位更新。')])
    rerun = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': f'重新导入 {vault}'}).json()
    assert rerun['trace']['status'] == 'completed'
    again = client.get('/api/profile-entries').json()['entries']
    assert len(again) == 1 and again[0]['id'] == saved[0]['id']


def test_note_vault_import_takes_over_legacy_anchor_entries(client, monkeypatch, tmp_path):
    """旧规则版导入写入的未规范化锚点：Agent 重导同一路径时接管原条目并改挂规范化锚点。"""
    from jobscope.note_vault import clean_root, legacy_anchor, vault_anchor
    configure(client)
    vault = tmp_path / 'vault'
    vault.mkdir()
    (vault / 'note.md').write_text('# 笔记', encoding='utf-8')
    given = clean_root(str(vault) + '/')
    repo = client.app.state.repo
    existing = repo.save_profile_entry(dict(category='work', title='旧条目', content='旧内容',
                                            source=legacy_anchor(given, 'note.md')))
    payload = dict(path=str(given), entries=[dict(rel_path='note.md', category='work', title='新条目', content='新内容')])
    scripted(monkeypatch, [tool('profile_import_write', payload), final('已更新。')])
    client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': f'重导 {given}'}).json()
    entries = client.get('/api/profile-entries').json()['entries']
    assert len(entries) == 1 and entries[0]['id'] == existing['id'] and entries[0]['title'] == '新条目'
    assert entries[0]['source'] == vault_anchor(Path(str(vault)), 'note.md')


def test_note_vault_import_rejects_bad_category_and_missing_dir(client, monkeypatch, tmp_path):
    """坏 category 过不了工具结构校验（错误回给模型）；目录不存在直接报可读错误。"""
    configure(client)
    calls = scripted(monkeypatch, [tool('profile_import_write', {'path': str(tmp_path), 'entries': [
        dict(rel_path='x.md', category='bogus', title='T', content='C')]}), final('参数有误。')])
    client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': f'导入 {tmp_path}'}).json()
    assert 'error' in json.loads(calls[1]['messages'][-1]['content'])
    assert client.get('/api/profile-entries').json()['entries'] == []
    missing_path = str(tmp_path / '不存在')
    calls_missing = scripted(monkeypatch, [tool('vault_list', {'path': missing_path}), final('目录不存在。')])
    missing = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': f'导入 {missing_path}'}).json()
    assert '不存在或不可访问' in json.loads(calls_missing[1]['messages'][-1]['content'])['error']
    assert missing['trace']['status'] == 'completed'


def test_token_estimators_are_calibrated_for_chinese_and_json():
    """校准常数锚点：会话文本 1.6 字符/token；系统提示/工具声明按中英双类（0.60 / 0.28）。"""
    from jobscope.general_agent import fixed_tokens, message_tokens
    assert message_tokens('调研一下 杭州方舟智创 这个公司') == 10
    assert message_tokens('') == 0
    assert fixed_tokens('中' * 10 + 'a' * 10) == 9
    assert fixed_tokens('，。：') == 2  # 全角/CJK 标点按中文计


def test_context_usage_measures_exactly_what_the_agent_sends(client, monkeypatch):
    """用量预估与实际请求走同一份组装：逐段字符数必须等于真正发给模型的内容。"""
    configure(client)
    repo = client.app.state.repo
    conversation_id = repo.create_conversation(dict(kind='global'), mode='general')
    history = [dict(role='assistant', kind='compaction', content='### 上下文压缩摘要' + '早前结论。' * 3000)]
    history += [dict(role='user' if index % 2 == 0 else 'assistant',
                     content='历史正文' * 1000 if index == 1 else f'近期消息{index}') for index in range(7)]
    history[3]['compacted'] = True  # 已折叠的不进窗口
    repo.append_messages(conversation_id, history)
    usage = client.get('/api/chat/context-usage', params=dict(scope='global', conversation_id=conversation_id)).json()
    # 摘要截到 8000 字；单条历史截到 3000 字；已折叠的 m2 被跳过，窗口仍是 6 条。
    assert usage['history_messages'] == 6 and usage['checkpoint_characters'] == 8000
    assert usage['history_characters'] == 8000 + 3000 + 5 * 5
    assert usage['budget_characters'] == 160000 and usage['chars_per_token'] == 1.6
    assert usage['base_tokens'] > usage['fixed_tokens'] > 0

    calls = scripted(monkeypatch, [dict(choices=[{'message': {'content': '完成'}}],
                                        usage=dict(prompt_tokens=4321, completion_tokens=12, total_tokens=4333))])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'conversation_id': conversation_id, 'message': '继续'})
    sent = calls[0]
    assert len(sent['messages'][0]['content']) == usage['system_characters']
    assert len(sent['tools']) == usage['tools']
    # 请求体里每个工具再包一层 type/function（开销已折进校准系数）；计量的文本 ≡ 实际发出的工具定义本体。
    assert len(json.dumps([item['function'] for item in sent['tools']], ensure_ascii=False)) == usage['tools_characters']
    carried = sent['messages'][1:-1]
    assert len(carried[0]['content']) == 8000
    assert [len(item['content']) for item in carried[1:]] == [5, 3000, 5, 5, 5, 5]
    assert sum(len(item['content']) for item in carried) == usage['history_characters']
    # 前端「生成中显示实测」依赖：模型轮回传的 usage 原样出现在事件流里。
    model_events = [event for event in result.json()['trace']['events'] if event['tool'] == 'agent_model']
    assert model_events[0]['usage']['prompt_tokens'] == 4321


def test_context_usage_counts_system_prompt_and_tool_declarations(client):
    """全新会话的固定开销必须计入系统提示 + 工具声明（旧前端固定记 600，实测 ≈6400）。"""
    configure(client)
    usage = client.get('/api/chat/context-usage', params=dict(scope='global')).json()
    assert usage['history_messages'] == 0 and usage['base_tokens'] == usage['fixed_tokens']
    assert usage['tools'] >= 20 and usage['system_characters'] >= 1000
    assert usage['fixed_tokens'] > 3000
    # 权限档位改写系统提示，计量随之变化。
    strict = client.get('/api/chat/context-usage', params=dict(scope='global', permission_mode='full')).json()
    assert strict['system_characters'] != usage['system_characters']


def test_context_usage_resolves_window_like_a_run_and_validates_input(client):
    configure(client)
    assert client.get('/api/chat/context-usage', params=dict(conversation_id='C-missing')).status_code == 404
    assert client.get('/api/chat/context-usage', params=dict(scope='global', permission_mode='nope')).status_code == 400
    # 未登记窗口 → null，由前端回落到自己的推导。
    assert client.get('/api/chat/context-usage', params=dict(scope='global')).json()['context_tokens'] is None
    channel = client.post('/api/settings/llm-channels', json=dict(
        name='窗口渠道', channel='custom', protocol='openai',
        url='https://window.example/v1', model='m', key='k', context_tokens=200000)).json()['channel']
    conversation_id = client.app.state.repo.create_conversation(dict(kind='global'), mode='general', llm_channel=channel['id'])
    # 会话级渠道覆盖：窗口取渠道登记值，与发起对话时的解析一致。
    scoped = client.get('/api/chat/context-usage', params=dict(conversation_id=conversation_id)).json()
    assert scoped['context_tokens'] == 200000


def test_tool_result_truncation_is_visible_and_budget_aligned(client):
    # 2026-12-05 回归：工具结果封顶从静默硬切改为带可见标记；封顶提到 24000 并与
    # retrieve 的正文预算（18000 + 元数据开销）对齐，满预算检索不再被腰斩在 12000。
    from jobscope.general_agent import GeneralAgent, TOOL_RESULT_CAP
    from jobscope.research.retrieval import retrieve
    import inspect
    agent = GeneralAgent(client.app.state.repo)
    state = dict(messages=[], limits=dict(context_characters=160000), context_chars=0)
    big = dict(note='口径说明', evidence=[dict(text='x' * 5000, id=f'E-{i}') for i in range(8)])
    agent._append_result(state, {'id': 'call1'}, big)
    content = state['messages'][-1]['content']
    assert '结果超长已截断' in content and '末尾字段缺失不代表工具没有返回' in content
    assert len(content) <= TOOL_RESULT_CAP + 200
    assert state['context_chars'] == len(content)
    # 预算耗尽的桩语义保持不变
    exhausted = dict(messages=[], limits=dict(context_characters=1000), context_chars=1000)
    agent._append_result(exhausted, {'id': 'call2'}, dict(ok=True))
    assert exhausted['messages'][-1]['content'] == '工具上下文额度已用完，请总结已得到的结果。'
    # 检索正文预算 + 元数据开销（实测 ~22%）要整体装进工具结果封顶
    budget = inspect.signature(retrieve).parameters['budget'].default
    assert budget < TOOL_RESULT_CAP and budget * 1.3 <= TOOL_RESULT_CAP


def test_tool_error_event_carries_reason(client, monkeypatch):
    # 2026-12-05 回归：tool_error 事件必须带失败原因——trace 是事后排障的唯一现场，
    # 生产库 15 次 tool_error 无一能查到原因。
    from jobscope.general_agent import GeneralAgent

    def boom(self, state, name, args):
        raise ValueError('证据不存在，请先检索获取真实ID')

    monkeypatch.setattr(GeneralAgent, '_builtin', boom)
    configure(client)
    scripted(monkeypatch, [tool('project_read', {'evidence_id': 'E-missing'}, 'c1'), final('失败后继续')])
    result = client.post('/api/chat', json={'scope': 'global', 'agent_mode': 'general', 'message': '读一下这份证据'})
    assert result.status_code == 200
    events = result.json()['trace']['events']
    error_event = next(item for item in events if item['tool'] == 'tool_error')
    assert '证据不存在' in error_event.get('note', '')


def test_agent_passes_should_stop_into_long_builtin_tools(client, monkeypatch):
    # 接线回归：hooks.should_stop 经 state 到达 import_applied/run_batch 的合作式取消检查点。
    from jobscope import boss_import, job_details
    captured = {}
    configure(client)

    def fake_applied(repo, task, data_dir=None, max_pages=10, should_stop=None, wait=None):
        captured['applied_should_stop'] = should_stop
        return {'status': 'ok', 'message': '同步完成（桩）'}

    def fake_batch(repo, task, limit=500, ids=None, collector=None, pause=None, message=None, should_stop=None, wait=None):
        captured['batch_should_stop'] = should_stop
        task.update(status='completed', message='ok（桩）', count=0)
        return task

    monkeypatch.setattr(boss_import, 'import_applied', fake_applied)
    monkeypatch.setattr(job_details, 'run_batch', fake_batch)
    # 走后台 run 端点：同步适配路径（/api/chat）hooks 本来就是 None，测不到接线。
    # 后台 run 走流式（stream_turn），用 stream_scripted 拦 httpx.Client.stream。
    from test_chat_runs import await_run, stream_scripted, stream_final, stream_tool
    stream_scripted(monkeypatch, [stream_tool('applied_sync', {}, call_id='c1'), stream_final('已同步')])
    resp = client.post('/api/chat/runs', json=dict(message='同步一下投递记录', agent_mode='general',
                                                   permission_mode='autonomous', company=''))
    assert resp.status_code == 200
    await_run(client, resp.json()['run_id'])
    assert captured['applied_should_stop'] is not None  # hooks 存在时必须把停止检查点传下去


def test_vault_root_must_come_from_user_turn(client, monkeypatch, tmp_path):
    # 2026-12-05 审计 P1：笔记库根目录此前只受提示词约束——被注入的 Agent 可指定任意
    # 目录读走磁盘上的 .md。守卫后：路径必须字面出自用户轮；UNC/设备路径一律拒绝。
    from test_chat_runs import await_run, stream_scripted, stream_final, stream_tool
    configure(client)
    vault = tmp_path / '自述笔记'
    vault.mkdir()
    (vault / 'a.md').write_text('# A', encoding='utf-8')
    # 正例：用户消息里带路径 → 正常列出
    stream_scripted(monkeypatch, [stream_tool('vault_list', {'path': str(vault)}), stream_final('已列出。')])
    resp = client.post('/api/chat/runs', json=dict(message=f'帮我整理这个笔记库 {vault}', agent_mode='general',
                                                   permission_mode='autonomous', company=''))
    await_run(client, resp.json()['run_id'])
    conv = client.get(f"/api/conversations/{resp.json()['conversation_id']}").json()['messages'][-1]
    steps = [seg['event'] for seg in conv.get('timeline', []) if seg['kind'] == 'step']
    assert any(e.get('tool') == 'vault_list' and e.get('status') == 'completed' for e in steps)
    # 反例：注入路径不在任何用户轮 → 工具报错回给模型，不做任何读取
    stream_scripted(monkeypatch, [stream_tool('vault_list', {'path': str(tmp_path / '自述笔记')}), stream_final('路径未提供。')])
    resp2 = client.post('/api/chat/runs', json=dict(message='看看有什么笔记（不提供路径）', agent_mode='general',
                                                    permission_mode='autonomous', company=''))
    await_run(client, resp2.json()['run_id'])
    conv2 = client.get(f"/api/conversations/{resp2.json()['conversation_id']}").json()['messages'][-1]
    steps2 = [seg['event'] for seg in conv2.get('timeline', []) if seg['kind'] == 'step']
    error_events = [e for e in steps2 if e.get('tool') == 'tool_error']
    assert error_events and '必须由你在消息里写明完整路径' in error_events[0].get('note', '')
    # UNC/设备路径直接拒绝（无论是否出自用户轮）。r-string 写双反斜杠：真实 UNC 形态。
    unc = '\\' + '\\host' + '\\share' + '\\notes'  # 运行期拼出 \\host\share\notes，规避源码层转义歧义
    stream_scripted(monkeypatch, [stream_tool('vault_list', {'path': unc}), stream_final('已拒绝。')])
    resp3 = client.post('/api/chat/runs', json=dict(message='读取 ' + unc + ' 里的笔记', agent_mode='general',
                                                    permission_mode='autonomous', company=''))
    await_run(client, resp3.json()['run_id'])
    conv3 = client.get(f"/api/conversations/{resp3.json()['conversation_id']}").json()['messages'][-1]
    steps3 = [seg['event'] for seg in conv3.get('timeline', []) if seg['kind'] == 'step']
    error3 = [e for e in steps3 if e.get('tool') == 'tool_error']
    assert error3 and 'UNC' in error3[0].get('note', '')


def test_mcp_result_scrubs_token_env_and_headers():
    # 2026-12-05 审计 P2：headers 值此前不在脱敏清单——服务方回显请求头时密钥会
    # 进模型上下文并随 trace 落库。
    from jobscope.general_agent import GeneralAgent
    server = dict(token='sk-token-abcdef', env={'BRAVE_KEY': 'env-key-123456'},
                  headers={'X-Api-Key': 'hdr-key-987654'})
    result = dict(text='调用完成：token=sk-token-abcdef key=env-key-123456 header=hdr-key-987654',
                  is_error=False)
    GeneralAgent._scrub_secrets(server, result)
    assert 'sk-token-abcdef' not in result['text']
    assert 'env-key-123456' not in result['text']
    assert 'hdr-key-987654' not in result['text']
    assert result['text'].count('[已隐藏凭证]') == 3
