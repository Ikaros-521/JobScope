"""批次 2 D1：岗位列表决策信息（适配分/可靠度）与排序筛选。

适配分取该岗位最新一份报告的 score（规则报告 score=None 照实带 null）；可靠度按
「名称+别名」规范化归并到实体，取最新一份参考分。全部 create_app(tmp_path) 隔离。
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


def seed(repo):
    # 甲：高薪、有适配分（最新一份非空）、公司有可靠度
    a = repo.save_job(dict(title='甲岗', company='甲公司', description='职责', salary='30-40K',
                           location='杭州', description_status='complete'), 'test')
    b = repo.save_job(dict(title='乙岗', company='甲公司', description='职责', salary='10-20K',
                           location='杭州'), 'test')
    c = repo.save_job(dict(title='丙岗', company='乙公司', description='职责', salary='25-35K',
                           location='杭州', description_status='complete'), 'test')
    # 先写低分再写高分：确认取「最新一份」（最后写入）而不是最高分
    repo.save_report(dict(job_id=a['id'], score=58, method='semantic_assisted'))
    repo.save_report(dict(job_id=a['id'], score=72, method='semantic_assisted'))
    repo.save_report(dict(job_id=b['id'], score=None, method='rule_assisted'))
    identity = repo.find_company('甲公司')
    repo.save_reliability(dict(company_id=identity['id'], company='甲公司', score=74,
                               confidence=0.5, input_hash='h1', computed_at='2026-12-01T00:00:00'))
    return a, b, c


def by_title(payload, title):
    return next(job for job in payload['jobs'] if job['title'] == title)


def test_list_attaches_analysis_and_reliability_scores(client, tmp_path):
    seed(Repository(tmp_path))
    data = client.get('/api/jobs?page=1&page_size=20').json()
    a = by_title(data, '甲岗')
    b = by_title(data, '乙岗')
    c = by_title(data, '丙岗')
    # 最新一份非空报告的分数（不是旧低分）；规则报告 None 照实透传
    assert a['analysis_score'] == 72
    assert b['analysis_score'] is None
    assert c['analysis_score'] is None
    # 可靠度按实体归并：甲公司名下两个岗位都拿到同一份参考分，乙公司没有
    assert a['reliability_score'] == 74
    assert b['reliability_score'] == 74
    assert c['reliability_score'] is None


def test_list_order_score_and_salary(client, tmp_path):
    seed(Repository(tmp_path))
    data = client.get('/api/jobs?order=score&page_size=20').json()
    assert by_title(data, '甲岗')['title'] == data['jobs'][0]['title']
    data = client.get('/api/jobs?order=salary&page_size=20').json()
    # 月薪上限降：甲(40K) > 丙(35K) > 乙(20K)
    assert [job['title'] for job in data['jobs']] == ['甲岗', '丙岗', '乙岗']
    # 非法排序值退回默认更新序，不报错
    data = client.get('/api/jobs?order=bogus&page_size=20').json()
    assert data['total'] == 3


def test_list_filters_has_report_and_jd_complete(client, tmp_path):
    seed(Repository(tmp_path))
    data = client.get('/api/jobs?has_report=true&page_size=20').json()
    assert {job['title'] for job in data['jobs']} == {'甲岗', '乙岗'}
    data = client.get('/api/jobs?has_report=false&page_size=20').json()
    assert {job['title'] for job in data['jobs']} == {'丙岗'}
    data = client.get('/api/jobs?jd_complete=true&page_size=20').json()
    assert {job['title'] for job in data['jobs']} == {'甲岗', '丙岗'}
    # 筛选与排序叠加：未出分岗位按薪资排
    data = client.get('/api/jobs?has_report=false&order=salary&page_size=20').json()
    assert [job['title'] for job in data['jobs']] == ['丙岗']


def test_rule_terms_preview_attached_for_complete_jd_without_report(client, tmp_path):
    """批次 2 D1 尾项：无模型分 + 完整 JD → 附「词项 命中/总数」；有报告或仅列表摘要不附。"""
    repo = Repository(tmp_path)
    repo.save_resume('# 简历\n六年 Python 后端，熟悉 MySQL 与 Redis', 'text')
    # 丙岗：完整 JD、无报告 → 词项预览（Python/MySQL/Redis 命中，Kubernetes 不在简历）
    c = repo.save_job(dict(title='丙岗', company='乙公司', description='负责 Python 后端开发，维护 MySQL 与 Redis 集群，了解 Kubernetes',
                           salary='25-35K', location='杭州', description_status='complete'), 'test')
    listing = repo.save_job(dict(title='丁岗', company='乙公司', description='Python 开发',
                                 salary='10-20K', location='杭州', description_status='listing'), 'test')
    a = repo.save_job(dict(title='甲岗', company='乙公司', description='Python 后端',
                           salary='30-40K', location='杭州', description_status='complete'), 'test')
    repo.save_report(dict(job_id=a['id'], score=81, method='semantic_assisted'))
    data = client.get('/api/jobs?page=1&page_size=20').json()
    by = {job['title']: job for job in data['jobs']}
    assert by['丙岗']['rule_terms_total'] >= 3
    assert by['丙岗']['rule_terms_hit'] >= 2  # Python/MySQL/Redis 命中；K8s 未确认
    assert by['丙岗']['analysis_score'] is None
    # 有模型分的岗位不附词项（适配分优先）；仅列表摘要不附
    assert 'rule_terms_total' not in by['甲岗']
    assert 'rule_terms_total' not in by['丁岗']
