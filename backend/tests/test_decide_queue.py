"""待决策队列（2026-12-12 易用性方案批次 7B）。

钉住四件事：队列的成员判定只有一处定义（完整 JD、没出过报告、未收藏、不在管线、没判不投、
不在稍后期内）；排序只排不滤、与偏好硬冲突的沉底；三个动作（去投 / 不投 / 稍后）与撤销都落在
岗位字段上，且重采集不丢；偏好粗排抽出来之后 Agent 工具 match_jobs 的理由文案不变。
时间敏感断言直接改 payload 里的日期（同 test_pipeline_hygiene 的直插范式）。
"""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope import decide_queue
from jobscope.main import create_app
from jobscope.repository import business_today

PREFERENCE = '期望薪资20-25k。不接受外包'


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def seed(repo, title, source='boss', **fields):
    extra = dict(company=title + '公司', description='岗位职责：做事情', salary='20-30K',
                location='杭州', external_id='x-' + source + '-' + title, description_status='complete')
    extra.update(fields)
    return repo.save_job(dict(title=title, **extra), source)


def prepare(repo, preference=PREFERENCE, resume='熟悉 Python、FastAPI 与 RAG'):
    if preference:
        repo.save_profile_entry(dict(category='preference', title='方向', content=preference, tags=[], enabled=True))
    if resume:
        repo.save_resume(resume, 'text')


def queue(client, **params):
    response = client.get('/api/jobs/decide', params=params)
    assert response.status_code == 200, response.text
    return response.json()


def titles(payload):
    return [item['title'] for item in payload['items']]


def decide(client, job_id, value, **extra):
    response = client.patch('/api/jobs', json=dict(ids=[job_id], decide=value, **extra))
    assert response.status_code == 200, response.text
    return response.json()


# ---- 纯函数 ----

def test_profile_reads_salary_terms_and_negatives():
    profile = decide_queue.preference_profile([dict(statement='只接受双休。期望薪资20k-30k。不接受外包')])
    assert profile['salary_lo'] == 20000 and profile['salary_hi'] == 30000
    assert profile['negatives'] == {'外包': '不接受外包'}
    # 中文词元是标点切出的整段（原有口径），负向词单列——所以「外包」能单独拿来查冲突
    assert profile['content_terms'] == {'只接受双休', '期望薪资', '不接受外包'}
    assert '双休' in profile['location_terms']  # 两字片段一律进地点词（只做正向命中）
    empty = decide_queue.preference_profile([dict(statement='希望团队氛围好')])
    assert empty['salary_lo'] is None and empty['negatives'] == {}


def test_negated_mention_is_not_a_hit():
    assert decide_queue.mentions('外包', '本公司是外包服务商')
    assert not decide_queue.mentions('外包', '自有项目，非外包')
    assert not decide_queue.mentions('外包', '我们不是外包团队')
    assert not decide_queue.mentions('外包', '没有外包经验也可以')


def test_assess_states_facts_without_filtering():
    profile = decide_queue.preference_profile([dict(statement=PREFERENCE)])
    below = decide_queue.assess(dict(title='A', company='甲', description='Python', salary='10-15K',
                                     salary_monthly_min=10000, salary_monthly_max=15000), profile, rule=(1, 1))
    assert below['blockers'] == ['薪资 10-15K 低于期望下限 20k']
    assert below['matches'] == ['JD 技能词 1 个，简历可确认 1 个']
    unknown = decide_queue.assess(dict(title='B', company='乙', description='接待客户', salary='面议'), profile, rule=(0, 0))
    assert unknown['blockers'] == [] and unknown['matches'] == []
    assert unknown['cautions'] == ['薪资未披露或无法解析，核对不了期望', 'JD 里没有出现常见技能词，可能不是目标职能']
    outsourced = decide_queue.assess(dict(title='C', company='丙', description='非外包，自有产品', salary='20-30K',
                                          salary_monthly_min=20000, salary_monthly_max=30000), profile, rule=(1, 1))
    assert outsourced['blockers'] == []  # 「非外包」说的是相反的事
    outsourced['description'] = '客户现场外包驻场'
    assert decide_queue.assess(outsourced, profile, rule=(1, 1))['blockers'] == [
        '岗位描述里出现「外包」（你的偏好：不接受外包）']


def test_snooze_date_is_business_day_plus_days():
    assert decide_queue.snooze_until('2026-12-12', 7) == '2026-12-19'


# ---- 队列成员：只有一处定义 ----

def test_queue_membership_has_one_definition(client):
    repo = client.app.state.repo
    prepare(repo)
    inside = seed(repo, '在队列里')
    seed(repo, '智联岗位', source='zhaopin')
    seed(repo, '只有摘要', description_status='listing')
    starred = seed(repo, '已收藏')
    repo.update_jobs([starred['id']], {'starred': True})
    tracked = seed(repo, '在管线')
    repo.update_jobs([tracked['id']], {'pipeline_status': 'interested'})
    reported = seed(repo, '出过报告')
    with repo.connection() as conn:
        conn.execute('INSERT INTO reports (id, job_id, created_at, payload) VALUES (?,?,?,?)',
                     ('R-1', reported['id'], '2026-12-12T00:00:00+00:00', json.dumps(dict(score=None))))
    duplicate = seed(repo, '重复项')
    with repo.connection() as conn:
        conn.execute("UPDATE jobs SET payload=json_set(payload,'$.duplicate_of',?) WHERE id=?", (inside['id'], duplicate['id']))
    rejected = seed(repo, '不投')
    decide(client, rejected['id'], 'no')
    later = seed(repo, '稍后')
    decide(client, later['id'], 'later')
    overdue = seed(repo, '到期回来')
    decide(client, overdue['id'], 'later')
    with repo.connection() as conn:
        yesterday = (datetime.fromisoformat(business_today()) - timedelta(days=1)).date().isoformat()
        conn.execute("UPDATE jobs SET payload=json_set(payload,'$.decide_until',?) WHERE id=?", (yesterday, overdue['id']))

    payload = queue(client, limit=50)
    assert set(titles(payload)) == {'在队列里', '到期回来'}  # 顺序另测，这里只看成员
    assert payload['total'] == 2
    assert payload['counts'] == {'boss': 2, 'zhaopin': 1}  # 各来源的待决策总数：不投 / 稍后 / 已收藏都不算
    assert payload['preference_count'] == 1 and payload['resume_saved'] is True
    assert payload['snooze_days'] == decide_queue.DECIDE_SNOOZE_DAYS
    everything = queue(client, sources='all', limit=50)
    assert '智联岗位' in titles(everything) and everything['total'] == 3
    assert queue(client, sources='zhaopin,51job', limit=50)['items'][0]['title'] == '智联岗位'
    # 卡片不带 JD 正文，全文走 /jobs/{id}
    assert 'description' not in payload['items'][0] and payload['items'][0]['url'] == inside['url']


def test_queue_orders_blockers_last_then_score(client):
    repo = client.app.state.repo
    prepare(repo)
    seed(repo, 'Python 后端', description='用 Python 和 FastAPI 做 RAG 应用')
    seed(repo, 'Java 后端', description='用 Java 写服务')
    seed(repo, '主播', salary='面议', description='出镜直播')
    seed(repo, '驻场开发', company='某某外包公司', salary='25-35K', description='Python 外包驻场')
    payload = queue(client, sources='all', limit=50)
    assert titles(payload) == ['Python 后端', 'Java 后端', '主播', '驻场开发']
    first, last = payload['items'][0], payload['items'][-1]
    assert first['brief']['matches'] == ['薪资 20-30K 与期望 20k 起相容', 'JD 技能词 3 个，简历可确认 3 个']
    assert first['brief']['blockers'] == [] and first['reliability_score'] is None
    assert last['brief']['blockers'] == ['公司名里出现「外包」（你的偏好：不接受外包）']
    assert last['brief']['score'] > payload['items'][1]['brief']['score']  # 硬冲突沉底看的是冲突，不是分


# ---- 三个动作 ----

def test_reject_snooze_and_undo(client):
    repo = client.app.state.repo
    job = seed(repo, '甲')
    decide(client, job['id'], 'no')
    assert queue(client)['total'] == 0
    stored = repo.job(job['id'])
    assert stored['decide'] == 'no' and 'decide_until' not in stored
    decide(client, job['id'], '')
    assert 'decide' not in repo.job(job['id']) and queue(client)['total'] == 1
    decide(client, job['id'], 'later')
    stored = repo.job(job['id'])
    assert stored['decide'] == 'later'
    assert stored['decide_until'] == decide_queue.snooze_until(business_today(), decide_queue.DECIDE_SNOOZE_DAYS)
    assert queue(client)['total'] == 0
    decide(client, job['id'], 'later', decide_days=3)
    assert repo.job(job['id'])['decide_until'] == decide_queue.snooze_until(business_today(), 3)
    decide(client, job['id'], 'no')
    assert 'decide_until' not in repo.job(job['id'])  # 改判不投时不留旧的「稍后」日期
    for bad in (0, 91, -1):
        assert client.patch('/api/jobs', json=dict(ids=[job['id']], decide='later', decide_days=bad)).status_code == 422
    assert client.patch('/api/jobs', json=dict(ids=[job['id']], decide='maybe')).status_code == 422


def test_applying_or_starring_clears_the_decision(client):
    repo = client.app.state.repo
    later = seed(repo, '稍后')
    decide(client, later['id'], 'later')
    response = client.patch('/api/jobs', json=dict(ids=[later['id']], pipeline_status='interested'))
    assert response.status_code == 200
    stored = repo.job(later['id'])
    assert stored['starred'] is True and stored['pipeline_status'] == 'interested'
    assert not any(key.startswith('decide') for key in stored)
    rejected = seed(repo, '不投')
    decide(client, rejected['id'], 'no')
    client.patch('/api/jobs', json=dict(ids=[rejected['id']], starred=True))
    assert 'decide' not in repo.job(rejected['id'])


def test_decisions_survive_recollection(client):
    repo = client.app.state.repo
    rejected = seed(repo, '不投', description='旧职责')
    decide(client, rejected['id'], 'no')
    later = seed(repo, '稍后')
    decide(client, later['id'], 'later')
    # 日常重采集：整包覆盖 payload
    for job, text in ((rejected, '新职责 A'), (later, '新职责 B')):
        seed(repo, job['title'], description=text)
    stored = repo.job(rejected['id'])
    assert stored['decide'] == 'no' and stored['description'] == '新职责 A'
    assert repo.job(later['id'])['decide'] == 'later'


def test_jobs_list_decide_open_matches_the_queue(client):
    repo = client.app.state.repo
    keep = seed(repo, '留下')
    drop = seed(repo, '不投')
    decide(client, drop['id'], 'no')
    seed(repo, '只有摘要', description_status='listing')
    duplicate = seed(repo, '重复项')
    with repo.connection() as conn:
        conn.execute("UPDATE jobs SET payload=json_set(payload,'$.duplicate_of',?) WHERE id=?", (keep['id'], duplicate['id']))
    listing = client.get('/api/jobs', params=dict(decide='open')).json()
    assert [item['title'] for item in listing['jobs']] == ['留下'] and listing['total'] == 1
    # 与今日概览的队列逐条对得上（同一个库、同一份口径）
    assert [item['id'] for item in queue(client, sources='all', limit=50)['items']] == [item['id'] for item in listing['jobs']]
    # 没有这个参数时列表照旧（不投的岗位仍在档案列表里，只是带着结论；重复项照旧不单列）
    plain = client.get('/api/jobs').json()
    assert {item['title'] for item in plain['jobs']} == {'留下', '不投', '只有摘要'}
    assert next(item for item in plain['jobs'] if item['id'] == drop['id'])['decide'] == 'no'


def test_queue_without_preferences_or_resume_still_answers(client):
    repo = client.app.state.repo
    prepare(repo, preference=None, resume=None)
    seed(repo, '甲', salary='面议')
    payload = queue(client)
    assert titles(payload) == ['甲']
    assert payload['preference_count'] == 0 and payload['resume_saved'] is False
    assert payload['items'][0]['brief'] == dict(score=0.0, matches=[], blockers=[], cautions=[])


def test_queue_limits_and_bad_values(client):
    repo = client.app.state.repo
    for index in range(3):
        seed(repo, f'岗位{index}')
    assert len(queue(client, limit=2)['items']) == 2
    assert len(queue(client, limit=2, offset=2)['items']) == 1
    assert client.get('/api/jobs/decide', params=dict(limit=0)).status_code == 422
    assert client.get('/api/jobs/decide', params=dict(limit=51)).status_code == 422
    assert client.get('/api/jobs/decide', params=dict(offset=-1)).status_code == 422
    # /api/jobs/decide 是字面路由，不会被 /api/jobs/{job_id} 当成岗位 id 吞掉
    assert client.get('/api/jobs/decide').status_code == 200
