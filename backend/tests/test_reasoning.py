"""推理档位（2026-12-05）：渠道上的「档位 → 请求体片段」映射，经会话级选择并入模型请求。

三条底线钉在这里：
(1) 没配映射的渠道请求体一字不变——存量用户升级后行为完全相同；
(2) 传输层不猜任何一家的参数，只并入渠道映射里写明的片段；
(3) 会话级档位是 conversations 的一列，走版本化迁移，所有位置式 INSERT 已改显式列名。
"""
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope import model_transport
from jobscope import reasoning
from jobscope.chat_runs import RunManager
from jobscope.main import create_app
from jobscope.repository import Repository
from jobscope.settings import LlmChannelInput, ModelSettings

from test_chat_runs import await_run, join_worker, stream_final, stream_scripted
from test_model_transport import OPENAI_CONFIG

MESSAGES = [dict(role='system', content='系统'), dict(role='user', content='问题')]
TOOLS = [dict(name='lookup', description='查一下', parameters=dict(type='object', properties={}))]
THINKING = dict(off={'thinking': {'type': 'disabled'}}, on={'thinking': {'type': 'enabled'}})
EFFORT = reasoning.PRESETS['openai_effort']['levels']


def test_validate_mapping_rejects_bad_shapes_and_returns_clean_copy():
    assert reasoning.validate_mapping(None) is None and reasoning.validate_mapping({}) is None
    with pytest.raises(ValueError, match='JSON 对象'):
        reasoning.validate_mapping(['low'])
    with pytest.raises(ValueError, match='小写字母'):
        reasoning.validate_mapping({'High': {'reasoning_effort': 'high'}})
    with pytest.raises(ValueError, match='非空 JSON 对象'):
        reasoning.validate_mapping({'low': []})
        reasoning.validate_mapping({'low': {}})
    with pytest.raises(ValueError, match='最多'):
        reasoning.validate_mapping({f'l{i}': {'a': 1} for i in range(9)})
    with pytest.raises(ValueError, match='过长'):
        reasoning.validate_mapping({'low': {'prompt': 'x' * 2001}})
    source = {'low': {'reasoning_effort': 'low'}, 'xhigh': {'reasoning_effort': 'xhigh'}}
    cleaned = reasoning.validate_mapping(source)
    assert list(cleaned) == ['low', 'xhigh'] and cleaned is not source
    assert reasoning.levels(cleaned) == [('low', '低', {'reasoning_effort': 'low'}), ('xhigh', '极高', {'reasoning_effort': 'xhigh'})]


def test_builtin_presets_are_themselves_valid_mappings():
    for preset in reasoning.PRESETS.values():
        mapping = reasoning.validate_mapping(preset['levels'])
        assert mapping == preset['levels'] and len(mapping) >= 2
    # 预设之外的档位键不会凭空生效：落回渠道默认。
    assert reasoning.default_level(THINKING, 'high') == 'off' and reasoning.default_level(THINKING, 'on') == 'on'
    assert reasoning.default_level(None, 'on') == ''
    # 纯函数只认传入档位；「空 → 渠道默认」的回落在传输层的并入处完成。
    assert reasoning.body_for(THINKING, '') == {} and reasoning.body_for(THINKING, 'gone') == {}
    fallback = {}
    model_transport._apply_reasoning(fallback, dict(reasoning=THINKING, reasoning_default='off', reasoning_level='gone'))
    assert fallback == THINKING['off']
    options = reasoning.options(dict(reasoning=THINKING, reasoning_default='on', reasoning_level='gone'))
    assert options == dict(channel_id='', model='', levels=[dict(key='off', label='关'), dict(key='on', label='开')], default_level='on', level='on')


def test_turn_body_merges_only_the_configured_level():
    plain = model_transport._turn_body(OPENAI_CONFIG, MESSAGES, TOOLS, stream=True)
    assert 'thinking' not in plain and 'reasoning_effort' not in plain  # 没配映射：请求体一字不变
    off = model_transport._turn_body({**OPENAI_CONFIG, 'reasoning': THINKING, 'reasoning_level': 'off'}, MESSAGES, TOOLS, stream=True)
    assert off['thinking'] == {'type': 'disabled'}
    # 会话档位为空 → 渠道默认；存量会话的失效档位键同样不拦对话。
    assert model_transport._turn_body({**OPENAI_CONFIG, 'reasoning': EFFORT, 'reasoning_default': 'high'}, MESSAGES, TOOLS, stream=False)['reasoning_effort'] == 'high'
    assert model_transport._turn_body({**OPENAI_CONFIG, 'reasoning': EFFORT, 'reasoning_level': 'ultra', 'reasoning_default': 'low'}, MESSAGES, TOOLS, stream=False)['reasoning_effort'] == 'low'


def test_anthropic_thinking_budget_fits_inside_the_output_limit():
    anthropic = dict(protocol='anthropic', reasoning=reasoning.PRESETS['anthropic_budget']['levels'], reasoning_level='medium')
    body = dict(max_tokens=1800)
    model_transport._apply_reasoning(body, anthropic)
    assert body['max_tokens'] == 4096 + 1024 and body['thinking']['budget_tokens'] == 4096
    # 渠道输出上限放不下预算：提前说清楚，不丢给上游报一个看不懂的 400。
    with pytest.raises(ValueError, match='推理档位'):
        model_transport._apply_reasoning(dict(max_tokens=1800), {**anthropic, 'max_output_tokens': 3000})
    # 预算已经在输出上限之内时不动 max_tokens；OpenAI 协议下的 thinking.type 没有这条约束。
    body = dict(max_tokens=9000)
    model_transport._apply_reasoning(body, anthropic)
    assert body['max_tokens'] == 9000
    body = dict(max_tokens=100)
    model_transport._apply_reasoning(body, {**OPENAI_CONFIG, 'reasoning': THINKING, 'reasoning_level': 'on'})
    assert body['max_tokens'] == 100 and body['thinking'] == {'type': 'enabled'}


@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def save(client, **extra):
    response = client.post('/api/settings/llm-channels', json=dict(
        name='推理渠道', channel='zhipu', protocol='openai', url='https://open.bigmodel.cn/api/paas/v4', model='glm-x',
        models=['glm-x'], key='sk-test', **extra))
    assert response.status_code == 200, response.text
    return response.json()['channel']


def test_channel_persists_reasoning_and_quota_with_clear_errors(client):
    channel = save(client, reasoning=THINKING, reasoning_default='on', quota=dict(five_hour=120, weekly=600))
    assert channel['reasoning'] == THINKING and channel['reasoning_default'] == 'on'
    assert channel['quota'] == dict(five_hour=120, weekly=600, unit='requests')
    # 坏映射在保存处拦下，文案直接给表单；密钥照旧不回读。
    bad = client.post('/api/settings/llm-channels', json=dict(
        name='坏渠道', channel='custom', url='https://relay.example/v1', model='m', key='k', reasoning={'Low': {'a': 1}}))
    assert bad.status_code == 422 and '小写字母' in bad.json()['detail'] and 'key' not in bad.json()
    # 老客户端不带这两个字段：原值保留，默认档位不被抹掉。
    kept = client.post('/api/settings/llm-channels', json=dict(
        name='推理渠道', channel='zhipu', url='https://open.bigmodel.cn/api/paas/v4', model='glm-x')).json()['channel']
    assert kept['reasoning'] == THINKING and kept['reasoning_default'] == 'on' and kept['quota']['five_hour'] == 120
    # 显式清空：映射与配额移除，默认档位随之归零。
    cleared = save(client, reasoning=None, quota=None)
    assert cleared['reasoning'] is None and cleared['reasoning_default'] == '' and cleared['quota'] is None
    # 默认档位不在映射里时落到第一档。
    assert save(client, reasoning=EFFORT, reasoning_default='nope')['reasoning_default'] == 'minimal'


def test_effective_config_carries_channel_reasoning(client):
    channel = save(client, reasoning=EFFORT, reasoning_default='high')
    bound = client.put('/api/settings/bindings', json=dict(purpose='agent', kind='channel', channel_id=channel['id'], model='glm-x'))
    assert bound.status_code == 200, bound.text
    configs = ModelSettings(client.app.state.repo).effective()
    assert configs['llm']['reasoning'] == EFFORT and configs['llm']['reasoning_default'] == 'high' and configs['llm']['reasoning_level'] == ''
    # 渠道身份跟会话所选渠道走：此前沿用全局绑定的 saved_channel_id，台账会把调用记错渠道。
    manager = RunManager(client.app.state.repo)
    override = manager.resolve_llm_config(dict(llm_channel=channel['id'], model='', reasoning_level='low'))['llm']
    assert override['saved_channel_id'] == channel['id'] and override['reasoning_level'] == 'low'
    assert manager.resolve_llm_config(dict(llm_channel=channel['id'], model='', reasoning_level='gone'))['llm']['reasoning_level'] == 'gone'
    with pytest.raises(ValueError, match='推理档位'):
        manager.check_reasoning_level(dict(llm_channel=channel['id']), 'ultra')
    manager.check_reasoning_level(dict(llm_channel=channel['id']), '')  # 跟随渠道默认永远合法
    manager.check_reasoning_level(dict(llm_channel=channel['id']), 'high')


def test_migration_adds_the_column_once_and_positional_inserts_stay_aligned(tmp_path):
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    # 2026-11-28 之前的老库：10 列、user_version 从未写过。
    conn = sqlite3.connect(data_dir / 'jobscope.sqlite3')
    conn.executescript("""
        CREATE TABLE conversations (id TEXT PRIMARY KEY, scope TEXT NOT NULL, messages TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'research', model TEXT NOT NULL DEFAULT '', llm_channel TEXT NOT NULL DEFAULT '', permission_mode TEXT NOT NULL DEFAULT 'autonomous');
        CREATE TABLE tasks (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        INSERT INTO conversations VALUES ('C-old','{"kind": "global"}','[]','旧会话','2026-11-01','2026-11-01','general','m','','autonomous');
    """)
    conn.commit()
    conn.close()
    repo = Repository(data_dir)
    with repo.connection() as conn:
        columns = [row['name'] for row in conn.execute('PRAGMA table_info(conversations)')]
        assert conn.execute('PRAGMA user_version').fetchone()[0] >= 2  # v3 起随回收站迁移递增
    # v4 起表尾继续追加（回收站/任务归组）：ALTER 追加列恒在表尾，位置式老 INSERT 仍按前缀列对齐。
    assert columns[-2:] == ['reasoning_level', 'origin'] and repo.get_conversation('C-old')['reasoning_level'] == ''
    # 加列后三条建会话路径都还能写入，且新列不会串进别的列（位置式 INSERT 的历史事故）。
    legacy, _ = repo.conversation('', dict(kind='global'))
    fresh = repo.create_conversation(dict(kind='global'), mode='general', model='m', reasoning_level='high')
    repo.append_messages(fresh, [dict(role='user', content='问题'), dict(role='assistant', content='回答')])
    branch, _ = repo.branch_for_edit(fresh, dict(kind='global'), repo.get_conversation(fresh)['messages'][0]['id'])
    rows = {item['id']: item for item in repo.list_conversations(dict(kind='global'))}
    assert rows[fresh]['reasoning_level'] == 'high' and rows[branch]['reasoning_level'] == 'high'
    assert rows[legacy]['reasoning_level'] == '' and rows[legacy]['permission_mode'] == 'autonomous' and rows['C-old']['mode'] == 'general'
    repo.update_conversation(fresh, reasoning_level='')
    repo.update_conversation(fresh, title='只改标题')
    assert repo.get_conversation(fresh)['reasoning_level'] == '' and repo.get_conversation(fresh)['title'] == '只改标题'
    # 再启动一次不会重复加列。
    Repository(data_dir)
    # 列已被别的途径补上、版本号却没跟上：重复加列不算失败，其余错误照常抛出。
    conn = sqlite3.connect(data_dir / 'jobscope.sqlite3')
    conn.execute('PRAGMA user_version=1')
    conn.commit()
    conn.close()
    Repository(data_dir)
    with repo.connection() as conn:
        assert len([row for row in conn.execute('PRAGMA table_info(conversations)') if row['name'] == 'reasoning_level']) == 1


def test_presets_endpoint_serves_the_builtin_templates(client):
    """渠道表单的预设来自 reasoning.py 单一来源，前端不硬拷贝。"""
    presets = client.get('/api/chat/reasoning-presets').json()
    assert presets.keys() == reasoning.PRESETS.keys()
    for key, preset in presets.items():
        assert preset['name'] and preset['hint']
        assert reasoning.validate_mapping(preset['levels']) == preset['levels']


def test_conversation_level_api_round_trip(client, monkeypatch):
    channel = save(client, reasoning=THINKING, reasoning_default='on')
    # 新会话（尚未落库）：按传入的渠道解析档位表，并带回本次实际所用的渠道与模型（渠道默认模型）。
    options = client.get('/api/chat/reasoning-options', params=dict(llm_channel=channel['id'])).json()
    assert options == dict(channel_id=channel['id'], model='glm-x', levels=[dict(key='off', label='关'), dict(key='on', label='开')], default_level='on', level='on')
    assert client.get('/api/chat/reasoning-options').json()['levels'] == []  # 全局未配渠道：没有档位
    assert client.get('/api/chat/reasoning-options', params=dict(llm_channel='LC-missing')).status_code == 404
    # 起 run 只为读回会话上的档位：模型流打桩并等 worker 退出。不打桩的话这个后台线程会真的去连
    # 渠道地址，并带着重试窜进下一个用例——吞掉别人的假模型流、往别人的用量台账里写行。
    stream_scripted(monkeypatch, [stream_final('好的。')])
    started = client.post('/api/chat/runs', json=dict(
        message='你好', agent_mode='research', llm_channel=channel['id'], reasoning_level='off')).json()
    conversation = started['conversation_id']
    await_run(client, started['run_id'])
    join_worker(client, started['run_id'])
    detail = client.get(f'/api/conversations/{conversation}').json()
    assert detail['llm_channel'] == channel['id'] and detail['reasoning_level'] == 'off'
    assert client.get('/api/chat/reasoning-options', params=dict(conversation_id=conversation)).json()['level'] == 'off'
    # 改档：落库并回读；空串=跟随渠道默认；非法档位 400；不存在的会话 404。
    assert client.patch(f'/api/conversations/{conversation}', json=dict(reasoning_level='on')).json()['reasoning_level'] == 'on'
    assert client.get('/api/conversations').json()['conversations'][0]['reasoning_level'] == 'on'
    assert client.patch(f'/api/conversations/{conversation}', json=dict(reasoning_level='')).json()['reasoning_level'] == ''
    assert client.get('/api/chat/reasoning-options', params=dict(conversation_id=conversation)).json()['level'] == 'on'
    rejected = client.patch(f'/api/conversations/{conversation}', json=dict(reasoning_level='ultra'))
    assert rejected.status_code == 400 and '推理档位' in rejected.json()['detail']
    assert client.patch('/api/conversations/C-missing', json=dict(reasoning_level='on')).status_code == 404
    assert client.post('/api/chat/runs', json=dict(message='你好', agent_mode='research', reasoning_level='ultra')).status_code == 400


def test_run_sends_the_chosen_level_and_ledger_attributes_it(client, monkeypatch):
    channel = save(client, reasoning=THINKING, reasoning_default='off', quota=dict(five_hour=50))
    calls = stream_scripted(monkeypatch, [stream_final('这是一段不需要项目证据的回答。')])
    started = client.post('/api/chat/runs', json=dict(
        message='给我讲个笑话', agent_mode='general', llm_channel=channel['id'], reasoning_level='on')).json()
    status = await_run(client, started['run_id'])
    assert not status.get('awaiting_approval') and status.get('failed') is not True
    assert calls[0]['thinking'] == {'type': 'enabled'}  # 会话档位覆盖渠道默认的「关」
    conversation = client.get(f'/api/conversations/{started["conversation_id"]}').json()
    assert conversation['reasoning_level'] == 'on'
    ledger = client.app.state.usage_ledger
    with ledger.repo.connection() as conn:
        rows = [dict(row) for row in conn.execute('SELECT channel_id,conversation_id,purpose,total_tokens FROM model_usage_log')]
    assert rows and {row['channel_id'] for row in rows} == {channel['id']} and {row['conversation_id'] for row in rows} == {started['conversation_id']}
    quota = client.get('/api/usage/quota').json()['channels'][0]['five_hour']
    assert quota['used'] == len(rows) and quota['limit'] == 50
    # 下一轮不带 reasoning_level：沿用会话已存档位。
    calls.clear()
    second = client.post('/api/chat/runs', json=dict(message='再来一个', agent_mode='general', conversation_id=started['conversation_id'])).json()
    await_run(client, second['run_id'])
    assert calls[0]['thinking'] == {'type': 'enabled'}


def test_channel_input_bounds():
    with pytest.raises(ValueError):
        LlmChannelInput(name='x', quota=dict(five_hour=0))
    with pytest.raises(ValueError):
        LlmChannelInput(name='x', quota=dict(unit='calls'))
    with pytest.raises(ValueError):
        LlmChannelInput(name='x', reasoning='low')  # 映射的值必须是对象，进不了保存处的深度校验
    assert LlmChannelInput(name='x', reasoning={'low': {'reasoning_effort': 'low'}}).reasoning_default == ''
