"""批次 3 留提案项 D9 主体（公司优先）后端半边：来源类型分组筛选/计数、公司索引排序。

全部 create_app(tmp_path) / Repository(tmp_path) 隔离。
"""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app
from jobscope.repository import Repository


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBSCOPE_LLM_URL", raising=False)
    with TestClient(create_app(tmp_path)) as test_client:
        yield test_client


def seed(repo):
    repo.save_evidence(dict(title='甲 公告正文', company='甲公司', kind='disclosure',
                            text='营收说明'), 'cninfo')
    repo.save_evidence(dict(title='甲 公告索引', company='甲公司', kind='disclosure_metadata',
                            text='元数据'), 'cninfo')
    repo.save_evidence(dict(title='甲 网页企业信息', company='甲公司', kind='web_company_profile',
                            text='工商快照'), 'qcc_web')
    repo.save_evidence(dict(title='甲 平台自述', company='甲公司', kind='company_statement',
                            text='规模自述'), 'boss_detail')
    repo.save_evidence(dict(title='甲 薪资与城中位对比', company='甲公司', kind='local_computation',
                            text='本机计算口径'), 'jobscope_jobs')
    repo.save_evidence(dict(title='甲 模型判断', company='甲公司', kind='llm_judgment',
                            text='行业研判'), 'llm_industry')
    repo.save_evidence(dict(title='乙 公告正文', company='乙公司', kind='disclosure',
                            text='营收说明'), 'cninfo')


def test_evidence_kind_group_filter(client, tmp_path):
    seed(Repository(tmp_path))
    data = client.get('/api/evidence?kind_group=disclosure&page_size=50').json()
    assert {item['kind'] for item in data['evidence']} <= {'disclosure', 'disclosure_metadata'}
    assert all(item['company'] == '乙公司' or item['company'] == '甲公司' for item in data['evidence'])
    data = client.get('/api/evidence?kind_group=derived&page_size=50').json()
    assert {item['kind'] for item in data['evidence']} == {'local_computation'}
    # 组合：公司作用域 + kind 分组
    data = client.get('/api/evidence?company=甲公司&kind_group=web&page_size=50').json()
    assert {item['kind'] for item in data['evidence']} == {'web_company_profile'}
    # 非法分组值回退全量
    data = client.get('/api/evidence?kind_group=bogus&page_size=50').json()
    assert data['total'] == 7


def test_evidence_kind_counts_scoped_by_company(client, tmp_path):
    seed(Repository(tmp_path))
    counts = client.get('/api/evidence?company=甲公司&page_size=50').json()['kind_counts']
    assert counts == {'disclosure': 2, 'web': 1, 'statement': 1, 'derived': 1, 'other': 1}
    counts_all = client.get('/api/evidence?page_size=50').json()['kind_counts']
    assert counts_all['disclosure'] == 3  # 甲 2 + 乙 1
    assert counts_all['derived'] == 1


def test_evidence_kind_counts_match_group_filter_totals(client, tmp_path):
    """回归：每个来源类型 chip 的计数必须等于点它筛出的条数，五个 chip 相加等于总数。
    筛选与计数曾各写一份分组而漂移——web_review 归自述组后计数没跟上（评价原文被计进
    「其他」）；岗位快照被计进「其他」却筛不出来。"""
    repo = Repository(tmp_path)
    seed(repo)
    repo.save_evidence(dict(title='甲 员工评价', company='甲公司', kind='web_review',
                            text='匿名评价原文'), 'douyin_web')
    repo.save_evidence(dict(title='甲 岗位快照', company='甲公司', kind='job_posting',
                            text='岗位原文'), 'boss')

    everything = client.get('/api/evidence?page_size=50').json()
    assert everything['kind_counts'] == {
        'disclosure': 3, 'web': 1, 'statement': 2, 'derived': 1, 'other': 2}
    assert sum(everything['kind_counts'].values()) == everything['total'] == 9

    for scope in ('', '&company=甲公司'):
        counts = client.get(f'/api/evidence?page_size=50{scope}').json()['kind_counts']
        assert sum(counts.values()) == client.get(f'/api/evidence?page_size=50{scope}').json()['total']
        for group, expected in counts.items():
            data = client.get(f'/api/evidence?kind_group={group}&page_size=50{scope}').json()
            assert data['total'] == expected, (scope, group, data['total'], expected)

    # 口径落点：社交评价原文在「平台自述」里，岗位快照在「其他」里。
    statement = client.get('/api/evidence?kind_group=statement&page_size=50').json()
    assert {item['kind'] for item in statement['evidence']} == {'company_statement', 'web_review'}
    other = client.get('/api/evidence?kind_group=other&page_size=50').json()
    assert 'job_posting' in {item['kind'] for item in other['evidence']}


def test_evidence_groups_scoped_by_company(client, tmp_path):
    """回归：页头三组口径计数随公司筛选——此前选了公司仍显示全库数字，与下方列表对不上；
    不筛公司时保持全库口径（与今日概览的「公司证据」对账）。"""
    repo = Repository(tmp_path)
    seed(repo)
    repo.save_evidence(dict(title='甲 岗位快照', company='甲公司', kind='job_posting',
                            text='岗位原文'), 'boss')

    everything = client.get('/api/evidence?page_size=50').json()
    assert everything['groups'] == {'job_posting': 1, 'company': 6, 'derived': 1, 'total': 8}
    assert everything['groups']['total'] == everything['total']

    # 甲：6 条公司证据类 + 1 本机派生 + 1 岗位快照；乙：1 条公告。
    jia = client.get('/api/evidence?company=甲公司&page_size=50').json()
    assert jia['groups'] == {'job_posting': 1, 'company': 5, 'derived': 1, 'total': 7}
    assert jia['groups']['total'] == jia['total'] == sum(jia['kind_counts'].values())
    yi = client.get('/api/evidence?company=乙公司&page_size=50').json()
    assert yi['groups'] == {'job_posting': 0, 'company': 1, 'derived': 0, 'total': 1}

    # 库里没有的公司：三组全 0，不能回落成全库数字。
    none = client.get('/api/evidence?company=丙公司&page_size=50').json()
    assert none['groups']['total'] == none['total'] == 0


def test_companies_order_by_count_for_rail(client, tmp_path):
    repo = Repository(tmp_path)
    seed(repo)
    data = client.get('/api/companies?order=count&page_size=20').json()
    rows = data['companies']
    assert rows[0]['company'] == '甲公司'  # 6 条资料排最前
    assert rows[0]['evidence_count'] == 6
    assert rows[1]['company'] == '乙公司'
    # 公司索引主面板的两列（2026-12-12 批次 7D）：最后采集时间（payload 里的入库时间）与
    # 参考分（未评分照实 None，不猜分）。
    assert rows[0]['last_evidence_at'] == max(
        item['collected_at'] for item in repo.evidence() if item['company'] == '甲公司')
    assert all(row['score'] is None for row in rows)
    repo.resolve_company('甲公司')
    with repo.connection() as conn:
        conn.execute('INSERT INTO company_reliability (company_id, input_hash, created_at, payload) '
                     'SELECT id, ?, ?, ? FROM companies WHERE name=?',
                     ('h1', '2026-12-12T00:00:00+00:00', json.dumps(dict(score=7.5)), '甲公司'))
    rows = client.get('/api/companies?order=count&page_size=20').json()['companies']
    assert next(row for row in rows if row['company'] == '甲公司')['score'] == 7.5
    # 默认仍按名称排序
    data = client.get('/api/companies?page_size=20').json()
    assert [row['company'] for row in data['companies']] == sorted(
        row['company'] for row in data['companies'])
