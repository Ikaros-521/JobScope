"""全库回填（2026-12-09 决策队列 B2）：可靠度免费层 + 评估 LLM 慢层的编排与闸门。

回填骨架的硬约束在这里钉死：同类并发拒绝、合作式取消在条目边界生效、评估闸与
标星即评估同口径（完整 JD + 未重复 + 没报告）、单公司失败不中断全量。
"""
import sys
import threading
import time
from pathlib import Path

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
    assert client.put('/api/settings/models', json={'llm': dict(
        mode='remote', url='https://fixture.example/v1', model='fixture', protocol='openai')}).status_code == 200


def make_job(title='Python工程师', company='甲公司', **extra):
    return dict(title=title, company=company, description='熟悉 Python 与 SQL',
                salary='20-30K', location='北京', **extra)


def poll_task(repo, task_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = repo.task(task_id)
        if task and task['status'] not in ('running', 'pending'):
            return task
        time.sleep(0.05)
    raise AssertionError(f'任务未在 {timeout}s 内收尾：{repo.task(task_id)}')


def test_reliability_backfill_fills_all_then_skips_fresh(client):
    repo = client.app.state.repo
    repo.save_job(make_job(company='甲公司', external_id='bf-1'), 'boss')
    repo.save_job(make_job(title='Go工程师', company='乙公司', external_id='bf-2'), 'boss')

    started = client.post('/api/backfill/reliability')
    assert started.status_code == 200
    task = poll_task(repo, started.json()['task_id'])
    assert task['status'] == 'completed', task
    # 两家公司都有参考报告了。
    for name in ('甲公司', '乙公司'):
        assert repo.latest_reliability(repo.resolve_company(name)['id']) is not None

    # 再跑一轮：TTL 内全是「已是最新」，零重算（幂等，不刷历史快照）。
    before = {name: len(repo.reliability_history(repo.resolve_company(name)['id']))
              for name in ('甲公司', '乙公司')}
    second = client.post('/api/backfill/reliability')
    task2 = poll_task(repo, second.json()['task_id'])
    assert task2['status'] == 'completed' and '跳过 2' in task2['message'], task2
    after = {name: len(repo.reliability_history(repo.resolve_company(name)['id']))
             for name in ('甲公司', '乙公司')}
    assert after == before, 'TTL 内重算不该产生新历史快照'


def test_reliability_backfill_rejects_concurrent_and_cancels(client, monkeypatch):
    from jobscope.reliability.service import ReliabilityService
    repo = client.app.state.repo
    for index in range(4):
        repo.save_job(make_job(company=f'公司{index}', external_id=f'bf-c{index}'), 'boss')

    first_seen = threading.Event()
    calls = []

    def slow_recompute(self, name, credit_code='', *, refresh_local=True):
        calls.append(name)
        first_seen.set()
        time.sleep(0.08)
        return {}

    monkeypatch.setattr(ReliabilityService, 'recompute', slow_recompute)
    started = client.post('/api/backfill/reliability')
    assert started.status_code == 200
    assert first_seen.wait(5), '回填线程没有开始重算'

    # 同类并发发起拒绝（占位不排队）。
    assert client.post('/api/backfill/reliability').status_code == 409

    # 合作式取消在条目边界生效：第一家之后不再继续。
    assert client.post('/api/backfill/reliability/cancel').status_code == 200
    task = poll_task(repo, started.json()['task_id'])
    assert task['status'] == 'cancelled', task
    assert len(calls) == 1, f'取消后仍在重算：{calls}'
    # 再取消：没有活动回填 → 404。
    assert client.post('/api/backfill/reliability/cancel').status_code == 404


def test_reliability_backfill_empty_library(client):
    assert client.post('/api/backfill/reliability').status_code == 409


def test_analyze_backfill_gates(client, monkeypatch):
    repo = client.app.state.repo
    # 闸 1：未绑分析模型。
    assert client.post('/api/backfill/analyze').status_code == 409
    configure(client)
    # 闸 2：没有简历。
    assert client.post('/api/backfill/analyze').status_code == 409
    repo.save_resume('五年 Python 后端，做过 Agent 平台。', 'text')
    # 闸门齐了但库里没有可评岗位：正常完成、处理 0。
    from jobscope import semantic
    ran = []

    def stub_pipeline(job, resume, company_evidence, on_event=None, should_stop=None,
                      extra_facts=None, overrides=None):
        ran.append(job['id'])
        return {'job_id': job['id'], 'score': 70, 'requirements': [], 'mode': 'model',
                'title': job.get('title', ''), 'company': job.get('company', '')}

    monkeypatch.setattr(semantic, 'analyze_pipeline', stub_pipeline)
    started = client.post('/api/backfill/analyze', json=dict(limit=0))
    assert started.status_code == 200
    task = poll_task(repo, started.json()['task_id'])
    assert task['status'] == 'completed' and task['count'] == 0, task
    assert ran == []


def test_analyze_backfill_gate_matches_star_auto_analyze(client, monkeypatch):
    """评估闸与标星即评估同口径：listing / boss 非完整 / 重复项 / 已有报告全部跳过。"""
    from jobscope import semantic
    from jobscope.analysis import analyze as rule_analyze
    repo = client.app.state.repo
    configure(client)
    repo.save_resume('五年 Python 后端，做过 Agent 平台。', 'text')

    with_report = repo.save_job(make_job(company='甲公司', external_id='bf-a'), 'boss')['id']
    job = repo.job(with_report)
    repo.save_report(rule_analyze(job, repo.resume(), repo.evidence(company='甲公司', include_job_postings=False)))
    repo.save_job(make_job(title='JD不完整岗', company='乙公司', external_id='bf-b',
                           description_status='listing'), 'boss')
    repo.save_job(make_job(title='Boss不完整岗', company='丙公司', external_id='bf-c',
                           description_status='summary'), 'boss')
    duplicate = repo.save_job(make_job(company='甲公司', external_id='bf-d'), 'boss')
    repo.update_jobs([duplicate['id']], {'duplicate_of': with_report})
    eligible_a = repo.save_job(make_job(title='可评岗一', company='丁公司', external_id='bf-e',
                                        description_status='complete'), 'boss')['id']
    eligible_b = repo.save_job(make_job(title='可评岗二', company='戊公司', external_id='bf-f',
                                        description_status='complete'), 'boss')['id']

    ran = []

    def stub_pipeline(job, resume, company_evidence, on_event=None, should_stop=None,
                      extra_facts=None, overrides=None):
        ran.append(job['id'])
        return {'job_id': job['id'], 'score': 70, 'requirements': [], 'mode': 'model',
                'title': job.get('title', ''), 'company': job.get('company', '')}

    monkeypatch.setattr(semantic, 'analyze_pipeline', stub_pipeline)
    # limit=1：只处理扫描序的第一条，其余闸外岗位留在库里等下一轮。
    started = client.post('/api/backfill/analyze', json=dict(limit=1))
    assert started.status_code == 200
    task = poll_task(repo, started.json()['task_id'])
    assert task['status'] == 'completed' and task['count'] == 1, task
    assert len(ran) == 1 and ran[0] in (eligible_a, eligible_b)

    # 全量收尾：只剩另一条可评岗（已评的跳过，闸外岗位照旧不进管线）。
    started2 = client.post('/api/backfill/analyze', json=dict(limit=0))
    task2 = poll_task(repo, started2.json()['task_id'])
    assert task2['status'] == 'completed' and task2['count'] == 1, task2
    assert sorted(ran) == sorted([eligible_a, eligible_b]), f'闸门口径错误：跑了 {ran}'
