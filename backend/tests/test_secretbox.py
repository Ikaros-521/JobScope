"""密钥静态加密（2026-12-05 审计 P1）：四个 store 落库即密文，加载边界解密，业务层见明文。"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app
from jobscope.repository import Repository
from jobscope.secretbox import MARKER, protect, reveal


@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def _raw_payload(db_path, table, column, value):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(f'SELECT payload FROM {table} WHERE {column}=?', (value,)).fetchone()
    finally:
        conn.close()
    return json.loads(row[0]) if row else None


def test_secretbox_roundtrip_idempotent_and_legacy_passthrough():
    plain = 'sk-live-audit-987654'
    encrypted = protect(plain)
    assert encrypted.startswith(MARKER) and plain not in encrypted
    assert reveal(encrypted) == plain
    assert protect(encrypted) == encrypted          # 幂等：读写往返不二次加密
    assert reveal(plain) == plain                   # 历史明文原样放行（惰性迁移）
    assert reveal('') == '' and protect('') == ''
    assert reveal(MARKER + 'not-valid-base64!') == ''  # 解不开按空密钥，绝不吐密文


def test_llm_channel_key_encrypted_at_rest(client):
    saved = client.post('/api/settings/llm-channels', json=dict(
        name='加密渠道', channel='deepseek', protocol='openai', url='https://api.deepseek.com/v1',
        model='deepseek-chat', key='sk-channel-secret'))
    assert saved.status_code == 200
    channel_id = saved.json()['channel']['id']
    assert 'sk-channel-secret' not in saved.text  # 响应永不回明文
    repo = client.app.state.repo
    raw = _raw_payload(repo.path, 'llm_channels', 'id', channel_id)
    assert raw['key'].startswith(MARKER) and 'sk-channel-secret' not in json.dumps(raw)
    # 加载边界解密：业务层拿到的还是明文
    from jobscope.settings import LlmChannelStore
    assert LlmChannelStore(repo).get(channel_id)['key'] == 'sk-channel-secret'
    # 连接测试写回 last_test 后密钥仍是密文（读改写路径不退化为明文）
    client.post(f'/api/settings/llm-channels/{channel_id}/test')
    raw2 = _raw_payload(repo.path, 'llm_channels', 'id', channel_id)
    assert raw2['key'].startswith(MARKER)


def test_model_settings_key_encrypted_at_rest(client):
    assert client.put('/api/settings/models', json={
        'llm': dict(mode='remote', url='https://fixture.example/v1', model='fixture', key='sk-model-secret')}).status_code == 200
    repo = client.app.state.repo
    raw = _raw_payload(repo.path, 'model_settings', 'target', 'llm')
    assert raw['key'].startswith(MARKER) and 'sk-model-secret' not in json.dumps(raw)
    from jobscope.settings import ModelSettings
    assert ModelSettings(repo).effective()['llm']['key'] == 'sk-model-secret'  # effective 边界解密
    status = client.get('/api/settings/models').json()
    assert 'sk-model-secret' not in status['llm'].get('key', '') + str(status['llm'])


def test_mcp_secrets_encrypted_at_rest(client):
    from jobscope.extensions import ExtensionStore
    saved = client.post('/api/agent/mcp', json=dict(
        name='加密MCP', transport='http', url='https://mcp.example/mcp',
        token='sk-mcp-token-secret', env={'API_KEY': 'sk-env-secret'}, headers={'X-Key': 'sk-header-secret'}))
    assert saved.status_code == 200
    server_id = saved.json()['id']
    repo = client.app.state.repo
    raw = _raw_payload(repo.path, 'agent_mcp', 'id', server_id)
    blob = json.dumps(raw)
    for secret in ('sk-mcp-token-secret', 'sk-env-secret', 'sk-header-secret'):
        assert secret not in blob
    assert raw['token'].startswith(MARKER)
    store = ExtensionStore(repo)
    revealed = store.mcp(server_id)
    assert revealed['token'] == 'sk-mcp-token-secret'
    assert revealed['env']['API_KEY'] == 'sk-env-secret'
    assert revealed['headers']['X-Key'] == 'sk-header-secret'
    assert 'sk-mcp-token-secret' not in json.dumps(store.public_server(revealed))


def test_signal_source_key_encrypted_at_rest(client, monkeypatch):
    from jobscope.reliability.sources import SignalSourceStore, SIGNAL_SOURCES
    paid = next(item for item, spec in SIGNAL_SOURCES.items() if spec['tier'] == 'paid' and spec['implemented'])
    response = client.put(f'/api/reliability/sources/{paid}', json=dict(
        mode='enabled', url='https://paid.example/api', key='sk-source-secret'))
    assert response.status_code == 200
    repo = client.app.state.repo
    raw = _raw_payload(repo.path, 'signal_sources', 'id', paid)
    assert raw['key'].startswith(MARKER) and 'sk-source-secret' not in json.dumps(raw)
    store = SignalSourceStore(repo)
    assert store.stored(paid)['key'] == 'sk-source-secret'
    assert client.get('/api/signals/sources').text.count('sk-source-secret') == 0
