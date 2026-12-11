"""管线卫生（2026-12-11 批次 6，杠杆 E）：已投递岗位超过 14 天没变化 → 「大概无回音」。

钉住三件事：判断是纯函数且边界清楚；被收起的岗位不进待跟进 / 行动处方；「继续跟进」复用既有的
截止日（设一个几天后的截止日就离开无回音栏、到期进待办，清掉截止日就回到无回音），不加字段。
时间敏感断言直接改 payload 里的时间戳（同 test_job_favorites 的直插范式）。
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope import pipeline_hygiene
from jobscope.main import create_app
from jobscope.prescription import build

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def applied(days, **fields):
    return dict(id='J-1', title='后端工程师', company='甲公司', pipeline_status='applied',
                pipeline_status_changed_at=(NOW - timedelta(days=days)).isoformat(), **fields)


def make_job(title='Python工程师', company='甲公司', **extra):
    return {'title': title, 'company': company, 'description': '岗位原文', 'salary': '20-30K', 'location': '杭州', **extra}


def in_days(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def stale_job(repo, title='旧投递', days=30, **patch):
    """一条状态变化时间拨到 N 天前的管线岗位（缺省已投递）。"""
    job = repo.save_job(make_job(title, external_id=title), 'boss')
    repo.update_jobs([job['id']], {'pipeline_status': 'applied', **patch})
    with repo.connection() as conn:
        row = conn.execute('SELECT payload FROM jobs WHERE id=?', (job['id'],)).fetchone()
        item = {**json.loads(row['payload']),
                'pipeline_status_changed_at': (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()}
        conn.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(item, ensure_ascii=False), job['id']))
    return repo.job(job['id'])


def review(client):
    return client.get('/api/jobs/pipeline/review').json()


def test_quiet_rule_is_pure_and_has_clear_boundaries():
    assert pipeline_hygiene.quiet_days(applied(15), NOW) == 15
    assert pipeline_hygiene.quiet_days(applied(400), NOW) == 400
    # 刚好 14 天不算：阈值与收藏页「超 14 天未跟进」同一口径。
    assert pipeline_hygiene.quiet_days(applied(14), NOW) is None
    assert pipeline_hygiene.quiet_days(applied(3), NOW) is None
    # 只有已投递会收起：意向 / 面试中超期照旧是待跟进。
    assert pipeline_hygiene.quiet_days({**applied(40), 'pipeline_status': 'interested'}, NOW) is None
    assert pipeline_hygiene.quiet_days({**applied(40), 'pipeline_status': 'interviewing'}, NOW) is None
    assert pipeline_hygiene.quiet_days({**applied(40), 'pipeline_status': 'archived'}, NOW) is None
    # 设了截止日 = 明确在等某一天，是可行动项，不收——哪怕截止日已经过了（那是逾期待办）。
    assert pipeline_hygiene.quiet_days(applied(40, pipeline_due='2026-12-20'), NOW) is None
    assert pipeline_hygiene.quiet_days(applied(40, pipeline_due='2026-12-01'), NOW) is None
    # 时间缺失不收：宁可多提醒，不静默吞掉。
    assert pipeline_hygiene.quiet_days({'pipeline_status': 'applied'}, NOW) is None
    job = applied(40)
    pipeline_hygiene.quiet_days(job, NOW)
    assert job == applied(40), '判断不改入参'


def test_thresholds_are_shared_with_follow_up_review():
    """同一阈值只有一处定义：处方 / 收藏页「超 N 天未跟进」与无回音的降级点必须一致。"""
    from jobscope.prescription import FOLLOW_UP_STALE_DAYS
    assert FOLLOW_UP_STALE_DAYS == pipeline_hygiene.QUIET_AFTER_DAYS == 14
    assert pipeline_hygiene.FOLLOW_UP_REMIND_DAYS < pipeline_hygiene.QUIET_AFTER_DAYS


def test_annotate_marks_only_quiet_jobs():
    quiet, loud = applied(40), applied(2)
    pipeline_hygiene.annotate([quiet, loud, {'id': 'J-3', 'pipeline_status': 'interested'}], NOW)
    assert quiet['quiet_days'] == 40
    assert 'quiet_days' not in loud and 'quiet_days' not in {'id': 'J-3', 'pipeline_status': 'interested'}


def test_stale_applied_leaves_follow_ups_and_prescriptions(client):
    """超期已投递：不进待跟进、不开处方卡，进「大概无回音」栏；超期意向不受影响。"""
    repo = client.app.state.repo
    quiet = stale_job(repo, '旧投递')
    stalled = stale_job(repo, '旧意向', pipeline_status='interested')
    data = review(client)
    assert [item['id'] for item in data['follow_ups']] == [stalled['id']]
    assert data['quiet'] == {'days': 14, 'count': 1, 'remind_days': 3,
                             'items': [dict(id=quiet['id'], title='旧投递', company='甲公司', status='applied',
                                            changed_at=quiet['pipeline_status_changed_at'], starred_at=quiet['starred_at'],
                                            quiet_days=30)]}
    cards = {card['id']: card for card in data['prescriptions']['prescriptions']}
    assert '旧意向' in cards['followup']['evidence'] and '旧投递' not in cards['followup']['evidence'], \
        '跟进积压卡只数该行动的那条'
    # 只剩「大概无回音」时，跟进积压卡不该开：它们不是每天的行动项。
    client.patch('/api/jobs', json={'ids': [stalled['id']], 'pipeline_status': 'archived'})
    assert 'followup' not in {card['id'] for card in build(repo)['prescriptions']}
    assert review(client)['quiet']['count'] == 1, '归档别的岗位不影响无回音栏'


def test_quiet_list_is_capped_but_count_is_total(client):
    repo = client.app.state.repo
    for index in range(pipeline_hygiene.QUIET_LIST_CAP + 2):
        stale_job(repo, f'旧投递{index:02d}')
    assert not [card for card in build(repo)['prescriptions'] if card['id'] == 'followup']
    quiet = review(client)['quiet']
    assert quiet['count'] == pipeline_hygiene.QUIET_LIST_CAP + 2
    assert len(quiet['items']) == pipeline_hygiene.QUIET_LIST_CAP
    assert quiet['items'] == sorted(quiet['items'], key=lambda item: -item['quiet_days']), '最久的排前'


def test_continue_following_is_just_a_due_date(client):
    """「继续跟进」= 设一个几天后的截止日（既有字段、既有端点）：立刻离开无回音栏，到期进待办，
    可以推进状态；清掉截止日就回到无回音栏（一键撤销，走同一个「跟进」弹窗）。"""
    repo = client.app.state.repo
    job = stale_job(repo)
    assert review(client)['quiet']['count'] == 1 and repo.pipeline_due_items() == []

    assert client.patch('/api/jobs', json={'ids': [job['id']], 'pipeline_due': in_days(3)}).json()['updated'] == 1
    data = review(client)
    assert data['quiet']['count'] == 0 and data['follow_ups'] == [], '有截止日的岗位既不收起、也不算超期提醒'
    due = repo.pipeline_due_items()
    assert [(item['id'], item['overdue']) for item in due] == [(job['id'], False)]
    assert 'quiet_days' not in client.get(f"/api/jobs/{job['id']}").json()['job']

    # 推进状态照常可用；截止日随状态变化一起被处理（既有行为，不在这里重复钉）。
    assert client.patch('/api/jobs', json={'ids': [job['id']], 'pipeline_status': 'interviewing'}).json()['updated'] == 1

    # 撤销：清掉截止日 → 回到无回音栏。
    other = stale_job(repo, '旧投递二')
    client.patch('/api/jobs', json={'ids': [other['id']], 'pipeline_due': in_days(3)})
    client.patch('/api/jobs', json={'ids': [other['id']], 'pipeline_due': ''})
    assert [item['id'] for item in review(client)['quiet']['items']] == [other['id']]


def test_synced_application_ages_from_the_real_applied_time(client):
    """平台投递记录回填后按真实投递时刻算天数（既有口径）：投了 20 天的岗位同步进来即收起。"""
    repo = client.app.state.repo
    job = repo.save_job(make_job('平台投递', external_id='sync'), 'boss')
    repo.sync_applied([(job['id'], (datetime.now(timezone.utc) - timedelta(days=20)).isoformat())])
    assert pipeline_hygiene.quiet_days(repo.job(job['id'])) == 20
    assert [item['id'] for item in review(client)['quiet']['items']] == [job['id']]


def test_job_list_and_detail_carry_the_mark(client):
    """标记随列表 / 详情下发（读路径现算），收藏夹卡片据此显示；不落库。"""
    repo = client.app.state.repo
    quiet = stale_job(repo, '旧投递')
    fresh = stale_job(repo, '新投递', days=2)
    marks = {item['id']: item.get('quiet_days') for item in
             client.get('/api/jobs', params={'starred': 'true', 'page_size': 50}).json()['jobs']}
    assert marks == {quiet['id']: 30, fresh['id']: None}
    assert client.get(f"/api/jobs/{quiet['id']}").json()['job']['quiet_days'] == 30
    assert 'quiet_days' in client.get(f"/api/jobs/{quiet['id']}").json()['job']
    assert 'quiet_days' not in repo.job(quiet['id'])
    assert client.get('/api/jobs', params={'starred': 'true', 'page_size': 50}).json()['jobs'], '列表端点不报错'


def test_setting_a_due_date_does_not_trigger_auto_research(client, monkeypatch):
    """只设截止日不该被当成「岗位进入管理篮子」：不自动起评估 / 补齐参考。"""
    monkeypatch.delenv('JOBSCOPE_DISABLE_AUTO_RESEARCH', raising=False)
    monkeypatch.setattr('jobscope.main.digest_tracked_jobs',
                        lambda repo, ids: (_ for _ in ()).throw(AssertionError('设截止日不该触发后台作业')))
    job = stale_job(client.app.state.repo)
    result = client.patch('/api/jobs', json={'ids': [job['id']], 'pipeline_due': in_days(3)}).json()
    assert result['updated'] == 1 and result['auto_analysis_started'] == 0 and result['research_tasks'] == []
