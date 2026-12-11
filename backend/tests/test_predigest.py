"""事件驱动预消化（2026-12-11 易用性批次 4，杠杆 C + D）。

C 模板意图走确定性管线：求职参考面板的缺口入口不再把整份缺口交给全局对话的 Agent 编排
（5 次同模板指令各 4~9 分钟），改为直接跑岗位页那条「一键完备」后台管线（守卫在
tests/test_frontend_style.py：面板里不许再出现那条模板指令）。
D 标星 / 已投递即补齐参考：岗位进入管理篮子时，后台为这家公司把求职参考备好（本地层先算、
浏览器步骤排队），带四道闸：开关 / 在途去重 / 新鲜度 / 限速；放不下的和篮子里的存量由补位
循环（AutoResearch.drain，同一时刻只放一批）按节奏补齐。

会话级总闸 JOBSCOPE_DISABLE_AUTO_RESEARCH 在 conftest 里恒为 1（既有加星用例不起管线），
这里的用例逐个摘掉它。渠道 / 浏览器 / 快查全部走 test_company_research 的桩，不碰网络。
"""
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_company_research import client, stub_channels, wait_task  # noqa: F401
from jobscope import boss_import, predigest

GATE = 'JOBSCOPE_DISABLE_AUTO_RESEARCH'


@pytest.fixture
def enabled(monkeypatch):
    """打开自动预消化的会话总闸（产品开关默认就是开）。client 在本夹具之前建好，所以补位循环
    不会随这个应用启动——补位由用例直接调 drain()。"""
    monkeypatch.delenv(GATE, raising=False)


def seed(repo, company, title='后端工程师', external='x1'):
    return repo.save_job(dict(title=title, company=company, description='负责服务端开发', external_id=external),
                         'user_import')


def star(client, job_id, **patch):
    return client.patch('/api/jobs', json=dict(ids=[job_id], starred=True, **patch)).json()


def tasks_for(repo, company):
    return [task for task in repo.tasks() if task['query'] == company]


def wait_until(predicate, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    return predicate()


def test_star_starts_auto_research_and_local_report_lands_first(client, stub_channels, enabled):
    """标星即补齐：管线在后台起跑并带 auto 标记；本地层先算——渠道还卡着时参考已经能读到。"""
    release = threading.Event()
    connectors = sys.modules['jobscope.connectors']

    def slow_collect(source, query, location='', limit=20, cache_dir=None):
        if source == 'cninfo':
            release.wait(timeout=15)  # 一个还没做完的渠道，把整批任务按在「在途」
        return {'status': 'completed', 'message': f'{source} 检索完成', 'jobs': [], 'evidence': []}
    connectors.collect = slow_collect

    repo = client.app.state.repo
    company = '杭州预消化科技有限公司'
    job = seed(repo, company)
    started = star(client, job['id'])
    assert started['auto_research_started'] == 1 and started['auto_analysis_started'] == 0  # 没配模型：评估闸如实拦下

    tasks = tasks_for(repo, company)
    sources = {task['source'] for task in tasks}
    # 自动路径不追加 AI 行业判断（manual_only 来源，额度成本由用户显式选择）；材料抽取保留。
    assert 'signal_llm_industry' not in sources and 'reliability_extract' in sources
    assert tasks and all(task.get('auto') for task in tasks)
    assert all(task['status'] == 'running' for task in tasks)
    # 补齐任务随响应回给前端：参考面板据此跟进度（不用再去采集记录里翻）。
    assert sorted(task['id'] for task in started['research_tasks']) == sorted(task['id'] for task in tasks)

    report = wait_until(lambda: client.get(f'/api/companies/{company}/reliability').json()['report'])
    assert report['company'] == company
    release.set()
    compute = next(task for task in tasks if task['source'] == 'reliability_compute')
    assert wait_task(client, compute['id'])['status'] == 'completed'


def test_auto_research_gates(client, stub_channels, enabled, monkeypatch):
    """在途去重 / 新鲜度 / 限速：任一闸不过就跳过，不报错、不排队。"""
    repo = client.app.state.repo
    connectors = sys.modules['jobscope.connectors']
    immediate = connectors.collect
    hold = threading.Event()

    def held(source, query, location='', limit=20, cache_dir=None):
        hold.wait(timeout=15)
        return immediate(source, query, location, limit, cache_dir)
    connectors.collect = held

    company = '杭州在途去重有限公司'
    assert star(client, seed(repo, company, external='g1')['id'])['auto_research_started'] == 1
    batch = len(tasks_for(repo, company))
    # 同公司第二个岗位：第一批还在途 → 不起第二批。
    assert star(client, seed(repo, company, title='测试工程师', external='g2')['id'])['auto_research_started'] == 0
    assert len(tasks_for(repo, company)) == batch

    # 限速：小时上限调成 1，第一家已占额，另一家公司排不进。
    monkeypatch.setattr(predigest, 'AUTO_RESEARCH_HOURLY_CAP', 1)
    assert star(client, seed(repo, '杭州限速科技有限公司', external='g3')['id'])['auto_research_started'] == 0
    assert not tasks_for(repo, '杭州限速科技有限公司')

    hold.set()
    compute = next(task for task in tasks_for(repo, company) if task['source'] == 'reliability_compute')
    assert wait_task(client, compute['id'])['status'] == 'completed'
    # 新鲜度：刚算过报告的公司，再加星另一岗位也不重复访问外部站点（限速已放开，只剩这道闸）。
    monkeypatch.setattr(predigest, 'AUTO_RESEARCH_HOURLY_CAP', 6)
    assert star(client, seed(repo, company, title='运维工程师', external='g4')['id'])['auto_research_started'] == 0
    assert len(tasks_for(repo, company)) == batch
    assert client.get(f'/api/companies/{company}/reliability').json()['report']


def test_auto_research_respects_the_setting_switch(client, stub_channels, enabled):
    settings = client.get('/api/settings/system').json()
    saved = client.put('/api/settings/system', json={**settings, 'auto_research_on_star': False})
    assert saved.status_code == 200 and saved.json()['auto_research_on_star'] is False
    repo = client.app.state.repo
    job = seed(repo, '杭州关着开关有限公司')
    assert star(client, job['id']) == dict(updated=1, auto_analysis_started=0, auto_research_started=0,
                                            research_tasks=[])
    assert not tasks_for(repo, '杭州关着开关有限公司')


def test_route_digests_new_stars_and_new_statuses_only(client, monkeypatch):
    """路由层的触发条件：新标星、给了管线状态（设状态会自动收藏）才进副作用；取消收藏、
    清状态、归档都不算「进入管理篮子」。"""
    calls = []
    monkeypatch.setattr('jobscope.main.digest_tracked_jobs',
                        lambda repo, ids: calls.append(list(ids)) or dict(analysis=0, research=0, research_tasks=[]))
    repo = client.app.state.repo
    plain = seed(repo, '甲', external='r1')
    starred = seed(repo, '乙', external='r2')
    repo.update_jobs([starred['id']], {'starred': True})

    def patch(job_id, **fields):
        return client.patch('/api/jobs', json=dict(ids=[job_id], **fields)).json()

    assert patch(plain['id'], starred=True)['updated'] == 1 and len(calls) == 1
    assert patch(starred['id'], starred=False)['updated'] == 1 and len(calls) == 1
    assert patch(plain['id'], starred=False)['updated'] == 1 and len(calls) == 1
    assert patch(seed(repo, '丙', external='r3')['id'], pipeline_status='applied') and len(calls) == 2
    assert patch(starred['id'], pipeline_status='archived') and len(calls) == 2
    repo.update_jobs([starred['id']], {'pipeline_status': 'interested'})
    assert patch(starred['id'], pipeline_status='') and len(calls) == 2


def test_marking_applied_runs_the_research(client, stub_channels, enabled):
    repo = client.app.state.repo
    job = seed(repo, '杭州投递消化有限公司')
    assert client.patch('/api/jobs', json=dict(ids=[job['id']], pipeline_status='applied')).json()[
        'auto_research_started'] == 1
    compute = next(task for task in tasks_for(repo, '杭州投递消化有限公司') if task['source'] == 'reliability_compute')
    assert wait_task(client, compute['id'])['status'] == 'completed'


def test_hook_failure_never_fails_the_star(client, enabled, monkeypatch):
    def broken(self, job_ids):
        raise RuntimeError('预消化炸了')
    monkeypatch.setattr(predigest.AutoResearch, 'research_for_jobs', broken)
    repo = client.app.state.repo
    job = seed(repo, '杭州钩子异常有限公司')
    assert star(client, job['id']) == dict(updated=1, auto_analysis_started=0, auto_research_started=0,
                                            research_tasks=[])
    assert client.get(f"/api/jobs/{job['id']}").json()['job']['starred'] is True


def test_session_gate_keeps_existing_tests_off(client, stub_channels, monkeypatch):
    monkeypatch.setenv(GATE, '1')
    repo = client.app.state.repo
    company = '杭州会话总闸有限公司'
    assert star(client, seed(repo, company)['id'])['auto_research_started'] == 0
    assert not tasks_for(repo, company)


def test_sync_applied_reports_only_newly_applied(client):
    repo = client.app.state.repo
    job = seed(repo, '杭州回填有限公司')
    stamp = '2026-12-01T10:00:00+00:00'
    assert repo.sync_applied([(job['id'], stamp)])['changed_ids'] == [job['id']]
    assert repo.sync_applied([(job['id'], stamp)])['changed_ids'] == []


def test_basket_confirm_digests_applied_only_entries_too(client, tmp_path, stub_channels, enabled):
    """只走投递记录通道入库（不勾加星）的岗位此前连评估钩子都没有——入库即已投递，同样要预消化。"""
    from test_boss_import import _complete_basket_item
    company = '杭州投递通道有限公司'
    boss_import.basket_add([_complete_basket_item('pdap00000001')
                            | dict(company=company, applied_at='2026-12-10T08:00:00+00:00')], data_dir=tmp_path)
    confirmed = client.post('/api/import/confirm', json={'auto_star': False}).json()
    assert confirmed['status'] == 'ok' and confirmed['auto_research_started'] == 1
    assert '求职参考正在后台补齐' in confirmed['message']
    assert client.get(f"/api/jobs/{confirmed['jobs'][0]['id']}").json()['job']['pipeline_status'] == 'applied'
    compute = next(task for task in tasks_for(client.app.state.repo, company)
                   if task['source'] == 'reliability_compute')
    assert wait_task(client, compute['id'])['status'] == 'completed'


# ---- 补位循环：事件那一刻放不下的（限速）、改造前就在篮子里的存量，按节奏一家一家补 ----


def hold_channels():
    """把接口渠道按住直到 set()：让一批任务停在「在途」。返回放行闸。"""
    connectors = sys.modules['jobscope.connectors']
    immediate = connectors.collect
    gate = threading.Event()

    def held(source, query, location='', limit=20, cache_dir=None):
        gate.wait(timeout=15)
        return immediate(source, query, location, limit, cache_dir)
    connectors.collect = held
    return gate


def compute_of(repo, company):
    return next(task for task in tasks_for(repo, company) if task['source'] == 'reliability_compute')


def mark_researched(repo, company, status='completed', age_hours=0):
    task = repo.create_task('reliability_compute', company)
    task.update(status=status,
                created_at=(datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat())
    repo.update_task(task)
    return task


def test_drain_catches_up_the_basket_one_company_at_a_time(client, stub_channels, enabled):
    """改造前就在篮子里的存量没有任何事件会再触发：补位按最近更新在前、同一时刻只放一批。"""
    repo = client.app.state.repo
    manager = repo.auto_research
    gate = hold_channels()
    older, done, newer = '杭州存量较早有限公司', '杭州存量已备有限公司', '杭州存量最近有限公司'
    repo.update_jobs([seed(repo, older, external='d1')['id']], {'starred': True})
    repo.update_jobs([seed(repo, done, external='d2')['id']], {'starred': True})
    repo.update_jobs([seed(repo, newer, external='d3')['id']], {'starred': True})  # 最后收藏：排最前
    mark_researched(repo, done)

    assert manager.drain() == 1 and tasks_for(repo, newer) and not tasks_for(repo, older)
    assert manager.drain() == 0 and not tasks_for(repo, older)  # 已有一批自动任务在途：不放第二批
    gate.set()
    assert wait_task(client, compute_of(repo, newer)['id'])['status'] == 'completed'

    assert manager.drain() == 1 and tasks_for(repo, older)
    assert wait_task(client, compute_of(repo, older)['id'])['status'] == 'completed'
    assert manager.drain() == 0  # 篮子里的都备齐了
    assert len(tasks_for(repo, done)) == 1  # 7 天内检索过的：只剩那条标记，没有为它再起一批


def test_drain_waits_for_rate_headroom(client, stub_channels, enabled, monkeypatch):
    repo = client.app.state.repo
    company = '杭州补位限速有限公司'
    repo.update_jobs([seed(repo, company)['id']], {'starred': True})
    monkeypatch.setattr(predigest, 'AUTO_RESEARCH_HOURLY_CAP', 0)
    assert repo.auto_research.drain() == 0 and not tasks_for(repo, company)
    monkeypatch.setattr(predigest, 'AUTO_RESEARCH_HOURLY_CAP', 6)
    assert repo.auto_research.drain() == 1 and tasks_for(repo, company)


def test_drain_skips_a_company_with_manual_research_in_flight(client, stub_channels, enabled):
    """这家公司有手动发起的在途：不叠第二批，换下一家。"""
    repo = client.app.state.repo
    gate = hold_channels()
    other, manual = '杭州补位换下一家有限公司', '杭州手动在途有限公司'
    repo.update_jobs([seed(repo, other, external='m1')['id']], {'starred': True})
    repo.update_jobs([seed(repo, manual, external='m2')['id']], {'starred': True})  # 排最前，必须被跳过
    assert client.post('/api/company-research', json={'company': manual}).status_code == 200

    assert repo.auto_research.drain() == 1
    assert all(not task.get('auto') for task in tasks_for(repo, manual))
    assert tasks_for(repo, other) and all(task.get('auto') for task in tasks_for(repo, other))
    gate.set()
    for company in (manual, other):
        assert wait_task(client, compute_of(repo, company)['id'])['status'] == 'completed'


def test_freshness_follows_research_not_report_age(client, stub_channels, enabled):
    """报告刚被本地重算过 ≠ 外部检索做过：只有 7 天内跑完过一键完备才算新鲜。"""
    from jobscope.reliability.service import ReliabilityService
    repo = client.app.state.repo
    company = '杭州只有本地报告有限公司'
    repo.update_jobs([seed(repo, company, external='f1')['id']], {'starred': True})
    service = ReliabilityService(repo)
    service.recompute(company)
    assert service.peek(company)  # 报告是新的，但从没检索过
    assert star(client, seed(repo, company, title='测试工程师', external='f2')['id'])['auto_research_started'] == 1


def test_researched_companies_and_the_failure_cooldown(client):
    """新鲜 = 7 天内跑完；失败只给 1 小时冷却（注定失败的公司不至于每个周期都被重试）；
    还在跑的不算新鲜（在途去重由 active_task_count 另管）。"""
    repo = client.app.state.repo
    cutoff = predigest._cutoff
    week, hour = cutoff(timedelta(days=predigest.AUTO_RESEARCH_TTL_DAYS)), cutoff(predigest.FAILED_COOLDOWN)
    mark_researched(repo, '一周内跑完', age_hours=24)
    mark_researched(repo, '八天前跑完', age_hours=8 * 24)
    mark_researched(repo, '半小时前失败', status='failed', age_hours=0.5)
    mark_researched(repo, '三小时前失败', status='failed', age_hours=3)
    mark_researched(repo, '还在跑', status='running')
    assert repo.researched_companies_since(week, hour) == {'一周内跑完', '半小时前失败'}
    # 篮子里只剩没备好的；去重标记的重复项、没收藏的都不算。
    for company, external in (('一周内跑完', 'c1'), ('八天前跑完', 'c2'), ('还在跑', 'c3'), ('没收藏', 'c4')):
        job = seed(repo, company, external=external)
        if company != '没收藏':
            repo.update_jobs([job['id']], {'starred': True})
    assert repo.starred_companies(skip={'一周内跑完', '还在跑'}) == ['八天前跑完']


def test_drain_loop_starts_stops_and_survives_a_failing_round(tmp_path, enabled, monkeypatch):
    from jobscope.repository import Repository
    manager = predigest.AutoResearch(Repository(tmp_path), tmp_path, interval=0.03, first_delay=0.01)
    rounds = []

    def flaky():
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError('这一轮炸了')
    monkeypatch.setattr(manager, 'drain', flaky)
    manager.start()
    manager.start()  # 已在跑：不重复起
    assert wait_until(lambda: len(rounds) >= 3)
    manager.stop()
    assert not manager.thread.is_alive()
    settled = len(rounds)
    time.sleep(0.2)
    assert len(rounds) == settled


def test_drain_loop_wiring_follows_the_session_gate(tmp_path, monkeypatch):
    """补位循环随应用启停；会话总闸关着时压根不挂（conftest 恒为 1，既有用例不起这个线程）。"""
    from fastapi.testclient import TestClient
    from jobscope.main import create_app
    monkeypatch.delenv(GATE, raising=False)
    with TestClient(create_app(tmp_path)) as running:
        manager = running.app.state.repo.auto_research
        assert manager.thread is not None and manager.thread.is_alive()
    assert not manager.thread.is_alive()
    monkeypatch.setenv(GATE, '1')
    with TestClient(create_app(tmp_path / 'gated')) as gated:
        assert gated.app.state.repo.auto_research.thread is None
