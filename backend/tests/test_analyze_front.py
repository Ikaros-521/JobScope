"""批次 2 D2 评估前置：标星即评估（自动 run 钩子）与批量评估端点。

四道闸（设置开关 / 分析模型 / 完整 JD / 每日 20 份）与跳过计数；
无模型环境的桩走不到 run 线程，测闸门与计数即可。全部 tmp_path 隔离。
"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app
from jobscope.repository import Repository


@pytest.fixture
def repo(tmp_path):
    return Repository(tmp_path)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBSCOPE_LLM_URL", raising=False)
    with TestClient(create_app(tmp_path)) as test_client:
        yield test_client


def make_job(repo, title='甲岗', company='甲公司', status='complete', starred=None):
    payload = dict(title=title, company=company, description='职责原文', salary='20-30K',
                   location='杭州', description_status=status)
    if starred is not None:
        payload['starred'] = starred
    return repo.save_job(payload, 'test')


def test_star_without_model_does_not_start_runs(client, tmp_path):
    """未绑定分析模型：标星钩子静默跳过（不落规则报告制造噪声），响应计数为 0。"""
    repo = Repository(tmp_path)
    job = make_job(repo)
    data = client.patch('/api/jobs', json={'ids': [job['id']], 'starred': True}).json()
    assert data['updated'] == 1
    assert data['auto_analysis_started'] == 0
    # 没有报告落库：自动评估只在分析模型就绪时发生
    assert repo.list_reports(job['id'])[0] == []


def test_batch_requires_analysis_model(client, tmp_path):
    repo = Repository(tmp_path)
    job = make_job(repo)
    data = client.post('/api/analyze/batch', json={'job_ids': [job['id']]}).json()
    assert '未绑定分析模型' in data['detail']


def test_batch_counts_skips_with_model_stubbed(client, tmp_path, monkeypatch):
    """绑了模型（stub 不真跑）：批量端点按闸门分项计数，不炸不误计。

    purpose_configured 桩成 True 模拟已绑分析模型；AnalyzeManager.start 桩掉
    不真起线程——这里只验证闸门与计数路径。"""
    repo = Repository(tmp_path)
    good = make_job(repo, '甲岗', status='complete')
    listing = make_job(repo, '乙岗', status='listing')
    done = make_job(repo, '丙岗', status='complete')
    repo.save_report(dict(job_id=done['id'], score=66, method='semantic_assisted'))
    nosr = make_job(repo, '丁岗', status='complete')
    # 全局简历（评估前置：有存档存档用，无存档走全局简历）——四个岗位都能过简历闸。
    repo.save_resume('# 简历\nPython 后端，六年经验', 'text')

    class _FakeHandle:
        id = 'R-fake'

    monkeypatch.setattr('jobscope.main.purpose_configured', lambda purpose: True)
    monkeypatch.setattr(
        'jobscope.analyze_runs.AnalyzeManager.start',
        lambda self, job, resume, company_evidence: (_FakeHandle(), False),
    )
    data = client.post('/api/analyze/batch', json={
        'job_ids': [good['id'], listing['id'], done['id'], nosr['id']],
    }).json()
    assert data['started'] == 2  # 甲岗 + 丁岗（简历闸是全局的，丁岗同样通过）
    assert data['skipped_no_jd'] == 1
    assert data['skipped_has_report'] == 1
    assert data['skipped_no_resume'] == 0
    assert data['skipped_cap'] == 0


def test_batch_caps_at_daily_limit(client, tmp_path, monkeypatch):
    repo = Repository(tmp_path)
    filler = make_job(repo, '填充岗')
    jobs = [make_job(repo, f'岗{i}', status='complete') for i in range(3)]
    repo.save_resume('# 简历\nPython 后端，六年经验', 'text')
    # 预灌 19 份今日报告（save_report 落 created_at=now()=UTC 今天；外键要求挂真岗位）：
    # 上限 20 只放行 1 个
    for _ in range(19):
        repo.save_report(dict(job_id=filler['id'], score=None, method='rule_assisted'))

    class _FakeHandle:
        id = 'R-fake'

    monkeypatch.setattr('jobscope.main.purpose_configured', lambda purpose: True)
    monkeypatch.setattr(
        'jobscope.analyze_runs.AnalyzeManager.start',
        lambda self, job, resume, company_evidence: (_FakeHandle(), False),
    )
    data = client.post('/api/analyze/batch', json={
        'job_ids': [job['id'] for job in jobs],
    }).json()
    assert data['started'] == 1
    assert data['skipped_cap'] == 2
