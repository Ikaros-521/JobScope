"""批次 1 缺陷与信任清零（2026-12-06 设计 docs/proposals/2026-12-06-ux-optimization-design.md）：
备战计划到期态、证据三口径统一、横评候选排序、处方卡 cta。

全部 create_app(tmp_path) / Repository(tmp_path) 隔离，不碰真实 .data。
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app
from jobscope.prep_plan import generate, snapshot
from jobscope.prescription import build as build_prescriptions
from jobscope.repository import Repository


@pytest.fixture
def repo(tmp_path):
    return Repository(tmp_path)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBSCOPE_LLM_URL", raising=False)
    with TestClient(create_app(tmp_path)) as test_client:
        yield test_client


# ── D4 备战计划到期态 ──


def test_expired_plan_zeroes_today_and_overdue(repo):
    plan = generate(repo)
    today = datetime.now().date()
    past_start = (today - timedelta(days=10)).isoformat()
    past_end = (today - timedelta(days=3)).isoformat()
    with repo.connection() as conn:
        conn.execute('UPDATE prep_plans SET start_date=?, end_date=? WHERE id=?',
                     (past_start, past_end, plan['id']))
    data = snapshot(repo)
    assert data['plan']['expired'] is True
    # 欠账清零展示：到期轮不再把往日 pending 摆成今天的负担。
    assert data['today']['tasks'] == []
    assert data['today']['overdue'] == []
    assert data['today']['required_total'] == 0
    # 历史与进度照常可回看。
    assert data['progress']['total'] > 0
    assert any(item['id'] == plan['id'] for item in data['history'])


def test_active_plan_still_surfaces_overdue(repo):
    plan = generate(repo, days=7)
    today = datetime.now().date()
    # 计划本身未到期，但把一条任务拨到昨天并保持 pending → 欠账照常出现。
    past = (today - timedelta(days=1)).isoformat()
    with repo.connection() as conn:
        conn.execute('UPDATE prep_tasks SET date=? WHERE plan_id=? AND kind="mock" AND date=?',
                     (past, plan['id'], today.isoformat()))
    data = snapshot(repo)
    assert data['plan']['expired'] is False
    assert data['today']['overdue']
    assert all(task['overdue'] for task in data['today']['overdue'])


# ── D5 证据口径：公司证据剔除派生记录，三组计数单列 ──


def seed_evidence(repo):
    repo.save_job(dict(title='工程师', company='杭州甲', description='职责', salary='20-30K',
                       location='杭州'), 'test')
    repo.save_evidence(dict(title='杭州甲 营收趋势', company='杭州甲', kind='disclosure',
                            text='公告正文'), 'cninfo')
    repo.save_evidence(dict(title='杭州甲 薪资与城中位对比', company='杭州甲',
                            kind='local_computation', text='本机计算口径'), 'jobscope_jobs')
    repo.save_evidence(dict(title='岗位快照', company='杭州甲', kind='job_posting',
                            text='列表原文'), 'boss')


def test_overview_counts_split_evidence_kinds(repo):
    seed_evidence(repo)
    counts = repo.overview_counts()
    assert counts['evidence'] == 1  # 只数外部材料（公告）
    assert counts['evidence_derived'] == 1  # 本机派生单列
    assert counts['jobs'] == 1


def test_evidence_endpoint_returns_groups(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBSCOPE_LLM_URL", raising=False)
    seed_evidence(Repository(tmp_path))
    with TestClient(create_app(tmp_path)) as client:
        data = client.get('/api/evidence?page=1&page_size=50').json()
    groups = data['groups']
    # save_job 自带一条岗位快照证据，加上 seed 里显式那条 = 2。
    assert groups['job_posting'] == 2
    assert groups['company'] == 1
    assert groups['derived'] == 1
    assert groups['total'] == 4
    assert data['total'] == 4


# ── 横评候选排序：数据完备度优先、前缀命中次之、同档按名称 ──


def test_compare_page_orders_by_data_completeness(repo):
    repo.save_job(dict(title='工程师', company='甲公司', description='职责', salary='20-30K',
                       location='杭州'), 'test')
    repo.save_evidence(dict(title='其他', company='甲乙公司', kind='disclosure',
                            text='x'), 'cninfo')  # 仅登记主体（无岗位）
    repo.save_evidence(dict(title='其他2', company='银行甲', kind='disclosure',
                            text='x'), 'cninfo')
    rows = repo.compare_page('甲', page_size=50)['companies']
    names = [item['company'] for item in rows]
    # 「甲公司」有岗位排最前；「甲乙公司」「银行甲」都无数据——前缀命中「甲乙」排在「银行甲」前。
    assert names[0] == '甲公司'
    assert names.index('甲乙公司') < names.index('银行甲')
    # 空查询时同档内仍按名称排序，不引入「榜单」语义。
    rows_all = repo.compare_page('', page_size=50)['companies']
    ranked = [(item['jobs_count'] > 0, item['company']) for item in rows_all]
    assert ranked == sorted(ranked, key=lambda pair: (not pair[0], pair[1]))


# ── 处方卡 cta：「去收藏夹」改为「筛选管线中」并真实筛选 ──


def test_followup_prescription_cta_filters_pipeline(repo):
    job = repo.save_job(dict(title='工程师', company='甲公司', description='职责',
                             salary='20-30K', location='杭州'), 'test')
    repo.update_jobs([job['id']], {'pipeline_status': 'interviewing',
                                   'pipeline_due': '2026-01-01'})
    payload = build_prescriptions(repo)
    followup = next(card for card in payload['prescriptions']
                    if card['id'] == 'followup')
    assert followup['target'] == 'favorites'
    assert followup['cta'] == '筛选管线中'
