"""Agent 今日/投递同步工具（2026-12-04）：today_brief 只读聚合 + applied_sync 单次同步。

不碰网络、不开浏览器：直接以 _builtin 层验证
- today_brief 聚合 dashboard 同源数据（简报/计数/到期/处方/备战今日任务/新岗位），只读；
- applied_sync 与 boss_import.import_applied 同一条通路：任务记录落库、outcome 原样透传、
  needs_browser/backoff/ok 各状态的转述纪律。
"""
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.extensions import fingerprint
from jobscope.general_agent import BUILTINS, GeneralAgent, READ_CLASS_BUILTINS
from jobscope.repository import Repository


@pytest.fixture
def agent(tmp_path):
    return GeneralAgent(Repository(tmp_path))


def state_for(scope):
    return dict(scope=dict(scope), scope_binding=fingerprint(scope),
                run=dict(id='R-t', status='running', scope=dict(scope), events=[], degraded=[],
                         created_at='2026-12-04T00:00:00'),
                evidence={}, metrics=None, actions=[], context_chars=0,
                conversation_id='C-t', permission_mode='autonomous', started=time.time())


def test_tool_registry_covers_new_tools():
    names = {item['name'] for item in BUILTINS}
    assert {'today_brief', 'applied_sync', 'interview_job'} <= names
    # today_brief 只读进并行读批；applied_sync 是副作用工具，不得进读批
    assert 'today_brief' in READ_CLASS_BUILTINS
    assert 'applied_sync' not in READ_CLASS_BUILTINS


def test_today_brief_aggregates_dashboard_sources(agent):
    agent.repo.save_job(dict(title='Java 后端', company='甲公司', description='微服务',
                             salary='25-35K', location='杭州', external_id='own'), 'user_import')
    state = state_for(dict(kind='global'))
    result = agent._builtin(state, 'today_brief', {})
    # 与 /api/dashboard 同一批数据源：字段齐全、口径是真实本机数据
    for key in ('date', 'briefing', 'counts', 'due', 'prescriptions', 'new_jobs'):
        assert key in result
    assert result['counts']['jobs'] >= 1
    assert isinstance(result['new_jobs'], list) and len(result['new_jobs']) >= 1
    assert '不要凭印象估计' in result['note']
    # 无备战计划时不硬造今日任务
    assert result['prep_plan_today'] is None


def test_applied_sync_records_task_and_passes_outcome(agent, monkeypatch):
    calls = {}

    def fake_import(repo, task, data_dir=None, should_stop=None, wait=None):
        calls['task_id'] = task['id']
        return {'status': 'ok', 'message': '回填 3 条投递记录', 'added': 0, 'updated': 3}

    import jobscope.boss_import as boss_import
    monkeypatch.setattr(boss_import, 'import_applied', fake_import)
    state = state_for(dict(kind='global'))
    result = agent._builtin(state, 'applied_sync', {})
    assert result['status'] == 'ok' and result['message'] == '回填 3 条投递记录'
    assert result['task_id'] == calls['task_id']
    assert 'pipeline_funnel' in result['note']
    # 任务记录收口：kind/status/message 与 outcome 一致
    tasks = agent.repo.tasks()
    saved = next(t for t in tasks if t['id'] == calls['task_id'])
    assert saved['kind'] == 'boss_import' and saved['status'] == 'ok'


def test_applied_sync_needs_browser_and_backoff_notes(agent, monkeypatch):
    import jobscope.boss_import as boss_import
    state = state_for(dict(kind='global'))
    monkeypatch.setattr(boss_import, 'import_applied',
                        lambda repo, task, data_dir=None, should_stop=None, **options: {'status': 'needs_browser', 'message': '项目浏览器未运行'})
    result = agent._builtin(state, 'applied_sync', {})
    assert result['status'] == 'needs_browser'
    assert '不重试' in result['note'] or '不绕过' in result['note']
    monkeypatch.setattr(boss_import, 'import_applied',
                        lambda repo, task, data_dir=None, should_stop=None, **options: {'status': 'backoff', 'message': '浏览器任务正在运行'})
    again = agent._builtin(state_for(dict(kind='global')), 'applied_sync', {})
    assert again['status'] == 'backoff' and '不要连续调用' in again['note']


def test_applied_sync_failure_still_records_task(agent, monkeypatch):
    import jobscope.boss_import as boss_import

    def boom(repo, task, data_dir=None, **options):
        raise RuntimeError('浏览器崩了')

    monkeypatch.setattr(boss_import, 'import_applied', boom)
    result = agent._builtin(state_for(dict(kind='global')), 'applied_sync', {})
    assert result['status'] == 'failed' and '不受影响' in result['message']
    assert any(t['status'] == 'failed' for t in agent.repo.tasks())
