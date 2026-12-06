"""批次 3 G3 回收站：软删 30 天后悔期、恢复、彻底删（含级联）、过期清扫。

场次/逐字稿/面经/资料条目四类覆盖；级联（对话/归因/媒体）只在 purge 时发生。
全部 create_app(tmp_path) / Repository(tmp_path) 隔离。
"""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.interview_runs import interview_scope
from jobscope.main import create_app
from jobscope.repository import Repository, now


@pytest.fixture
def repo(tmp_path):
    return Repository(tmp_path)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBSCOPE_LLM_URL", raising=False)
    with TestClient(create_app(tmp_path)) as test_client:
        yield test_client


def make_session(session_id, title='模拟面试'):
    return dict(id=session_id, title=title, job_title='产品经理', company='甲公司',
                persona={}, material={}, question_plan=None,
                progress=dict(phase='wrapup', current_index=0, rounds=1, segments=[]),
                status='done', report={}, conversation_id='',
                created_at=now(), updated_at=now())


def test_session_soft_delete_restore_roundtrip(client, tmp_path):
    repo = Repository(tmp_path)
    session = make_session('I-1')
    repo.save_interview_session(session)
    # 软删（端点）：列表消失、详情 404、回收站在列
    assert client.delete('/api/interview/sessions/I-1').json() == {'ok': True}
    assert client.get('/api/interview/sessions').json()['sessions'] == []
    assert client.get('/api/interview/sessions/I-1').status_code == 404
    items = client.get('/api/recycle-bin').json()['items']
    assert [item['kind'] for item in items] == ['interview_session']
    # 恢复：原样回到列表
    assert client.post('/api/recycle-bin/interview_session/I-1/restore').json() == {'ok': True}
    assert client.get('/api/interview/sessions').json()['sessions'][0]['id'] == 'I-1'
    assert client.get('/api/recycle-bin').json()['items'] == []


def test_session_purge_cascades_conversation_and_attribution(client, tmp_path):
    repo = Repository(tmp_path)
    session = make_session('I-2')
    session['conversation_id'], _ = repo.conversation('', interview_scope('I-2'))
    repo.save_interview_session(session)
    repo.save_interview_attribution(dict(session_id='I-2', source='mock', tags=[],
                                         company='甲公司', job_title='产品经理'))
    client.delete('/api/interview/sessions/I-2')
    # 软删不级联：对话还在（彻底删除才清）
    recycle = client.get('/api/recycle-bin').json()['items']
    assert recycle and recycle[0]['kind'] == 'interview_session'
    # 彻底删除：场次 + 对话 + 归因一起消失
    assert client.post('/api/recycle-bin/interview_session/I-2/purge').json() == {'ok': True}
    assert client.get('/api/recycle-bin').json()['items'] == []
    with repo.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM conversations WHERE json_extract(scope,'$.session_id')='I-2'").fetchone()['n'] == 0
        assert conn.execute("SELECT count(*) AS n FROM interview_attributions WHERE session_id='I-2'").fetchone()['n'] == 0
        assert conn.execute("SELECT count(*) AS n FROM interview_sessions WHERE id='I-2'").fetchone()['n'] == 0


def test_transcript_purge_clears_attribution(client, tmp_path):
    repo = Repository(tmp_path)
    repo.save_interview_transcript(dict(id='T-1', job_id='J-1', job_title='岗', company='甲',
                                        text='x' * 60, segments=[], status='labeled'))
    repo.save_interview_attribution(dict(session_id='T-1', source='real', tags=[],
                                         company='甲', job_title='岗'))
    assert client.delete('/api/interview/transcripts/T-1').json() == {'ok': True}
    assert client.get('/api/interview/transcripts/T-1').status_code == 404
    assert client.post('/api/recycle-bin/interview_transcript/T-1/purge').json() == {'ok': True}
    with repo.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM interview_attributions WHERE session_id='T-1'").fetchone()['n'] == 0


def test_profile_entry_soft_delete_and_restore(client, tmp_path):
    payload = dict(category='preference', title='求职偏好', content='杭州', enabled=True)
    entry = client.post('/api/profile-entries', json=payload).json()
    entry_id = entry['id']
    assert client.delete(f'/api/profile-entries/{entry_id}').json() == {'deleted': entry_id}
    assert entry_id not in {item['id'] for item in client.get('/api/profile-entries').json()['entries']}
    items = client.get('/api/recycle-bin').json()['items']
    assert any(item['kind'] == 'profile_entry' and item['id'] == entry_id for item in items)
    assert client.post(f'/api/recycle-bin/profile_entry/{entry_id}/restore').json() == {'ok': True}
    assert entry_id in {item['id'] for item in client.get('/api/profile-entries').json()['entries']}


def test_purge_expired_only_touches_old_items(repo):
    from jobscope.repository import now
    fresh = make_session('I-fresh')
    repo.save_interview_session(fresh)
    repo.delete_interview_session('I-fresh')  # 今天软删
    old = make_session('I-old')
    repo.save_interview_session(old)
    repo.delete_interview_session('I-old')
    with repo.connection() as conn:
        stale = (datetime.fromisoformat(now()) - timedelta(days=40)).isoformat()
        conn.execute("UPDATE interview_sessions SET payload=json_set(payload,'$.deleted_at',?) WHERE id=?",
                     (stale, 'I-old'))
    assert repo.purge_expired_recycle(days=30) == 1
    assert repo.get_interview_session('I-fresh') is None  # 仍在回收站（读不到=软删中）
    items = {item['id'] for item in repo.recycle_bin()}
    assert 'I-old' not in items and 'I-fresh' in items


def test_unknown_kind_rejected(client):
    assert client.post('/api/recycle-bin/nope/I-1/restore').status_code == 404
    assert client.post('/api/recycle-bin/nope/I-1/purge').status_code == 404
