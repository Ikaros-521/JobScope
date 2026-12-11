"""岗位去重（2026-11-19）：候选扫描、标记上提、列表/统计排除、拆开与删除晋升。

全部 tmp_path 隔离。
"""
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    with TestClient(create_app(tmp_path)) as client:
        yield client


def save(client, title, company='甲公司', **extra):
    body = dict(title=title, company=company, description='职责描述', salary='20-30K', location='北京', **extra)
    return client.post('/api/import/job', json=body).json()['job']


def set_updated(repo, job_id, value):
    """直接改岗位的更新时间（接口不收这个字段）：用来钉死「同名组成员新的在前」的排序。"""
    with repo.connection() as conn:
        item = json.loads(conn.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()[0])
        item['updated_at'] = value
        conn.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(item, ensure_ascii=False), job_id))


def test_scan_groups_same_title_and_keeps_other_companies_out(client):
    repo = client.app.state.repo
    a = save(client, 'Python后端工程师')
    b = save(client, 'Python 后端工程师（急聘）')  # 括号装饰 + 空格：归一后相等
    c = save(client, 'Go开发工程师', company='乙公司')  # 不同公司：不进候选
    set_updated(repo, a['id'], '2026-12-01T00:00:00Z')
    set_updated(repo, b['id'], '2026-12-05T00:00:00Z')
    data = client.get('/api/jobs/duplicates/scan').json()
    # 同名整组返回（2026-12-11 批次 6）：成员新的在前，组名取最常写的标题（并列取最短）。
    assert len(data['exact_groups']) == 1
    group = data['exact_groups'][0]
    assert group['company'] == '甲公司' and group['title'] == 'Python后端工程师'
    assert [member['id'] for member in group['members']] == [b['id'], a['id']]
    assert data['candidates'] == [] and data['truncated'] is False
    assert not any({pair['a']['id'], pair['b']['id']} == {a['id'], c['id']} for pair in data['candidates'])


def test_scan_title_containment_counts_as_candidate(client):
    save(client, '数据分析师')
    save(client, '高级数据分析师')  # 不带括号的字面包含：进候选对
    data = client.get('/api/jobs/duplicates/scan').json()
    assert [(pair['match'], pair['a']['title'], pair['b']['title']) for pair in data['candidates']] == [
        ('contains', '数据分析师', '高级数据分析师')], '包含关系应出候选，且不再混进同名对'
    assert data['exact_groups'] == []


def test_pair_cap_never_hides_same_title_groups(client):
    """弱候选不得挡住强候选（2026-12-11 批次 6）：「互相包含」的对触顶截断后，
    排在后面的公司的同名组照常收全。修前两类混在一份配对里按对数截断，生产库 37 个同名组只看得到 14 个。"""
    repo = client.app.state.repo
    for index in range(4):  # 公司名排在「同名组」之前，各贡献一对互相包含
        save(client, f'测试工程师{index}', company=f'A{index}公司')
        save(client, f'高级测试工程师{index}', company=f'A{index}公司')
    a = save(client, '算法工程师', company='Z公司')
    b = save(client, '算法工程师（NLP）', company='Z公司')
    c = save(client, '算法工程师（CV）', company='Z公司')  # 三条同名：整组都在，不再拆成三对去占名额
    result = repo.duplicate_candidates(max_pairs=3)
    assert result['truncated'] is True and len(result['candidates']) == 3
    assert all(pair['match'] == 'contains' for pair in result['candidates'])
    assert len(result['exact_groups']) == 1 and result['exact_groups'][0]['company'] == 'Z公司'
    assert {member['id'] for member in result['exact_groups'][0]['members']} == {a['id'], b['id'], c['id']}


def test_mark_carries_intent_and_excludes_from_lists(client):
    repo = client.app.state.repo
    primary = save(client, 'Python后端工程师')
    dup = save(client, 'Python 后端工程师（急聘）')
    # 重复项带收藏与管线：标记时上提给主记录
    client.patch('/api/jobs', json={'ids': [dup['id']], 'starred': True, 'pipeline_status': 'applied',
                                    'pipeline_note': '周三投', 'pipeline_due': '2026-11-25'})
    result = client.post('/api/jobs/duplicates/mark', json={'primary_id': primary['id'], 'duplicate_ids': [dup['id']]})
    assert result.status_code == 200
    assert result.json()['carried'].get('starred') and result.json()['carried'].get('pipeline')

    kept = repo.job(primary['id'])
    assert kept['starred'] is True
    assert kept['pipeline_status'] == 'applied'
    assert kept['pipeline_note'] == '周三投'
    dup_after = repo.job(dup['id'])
    assert dup_after['duplicate_of'] == primary['id']
    assert 'starred' not in dup_after and 'pipeline_status' not in dup_after

    # 列表与统计口径：只剩主记录；收藏/管线计数不双算
    listed = client.get('/api/jobs').json()
    assert listed['total'] == 1 and listed['jobs'][0]['id'] == primary['id']
    ids = client.get('/api/jobs/ids?starred=true').json()
    assert ids['ids'] == [primary['id']]
    review = client.get('/api/jobs/pipeline/review').json()
    assert review['totals'].get('applied') == 1
    # 全量底座（reliability/compare 用）同样排除重复项
    assert [job['id'] for job in repo.jobs()] == [primary['id']]
    # 详情仍可直读（那里能看到「与 X 视为同一岗位」）
    assert client.get(f"/api/jobs/{dup['id']}").json()['job']['duplicate_of'] == primary['id']


def test_mark_several_duplicates_in_one_request(client):
    """一次请求标多条（2026-12-12 修）：同名组的「标记 N 条重复」就是这么调的。修前 BEGIN 写在循环里，
    第二条就报「cannot start a transaction within a transaction」→ 500；整批单事务后全标上。"""
    repo = client.app.state.repo
    primary = save(client, '运维工程师')
    dups = [save(client, '运维工程师（外包勿投）'), save(client, '运维工程师（双休）'), save(client, '运维工程师（15薪）')]
    result = client.post('/api/jobs/duplicates/mark', json={
        'primary_id': primary['id'], 'duplicate_ids': [dup['id'] for dup in dups]})
    assert result.status_code == 200, result.text
    assert result.json()['marked'] == 3
    assert all(repo.job(dup['id'])['duplicate_of'] == primary['id'] for dup in dups)
    assert client.get('/api/jobs').json()['total'] == 1
    assert len(client.get('/api/jobs/duplicates/scan').json()['groups'][0]['duplicates']) == 3


def test_mark_preserves_primary_intent_and_skips_already_marked(client):
    repo = client.app.state.repo
    primary = save(client, '测试开发工程师')
    client.patch('/api/jobs', json={'ids': [primary['id']], 'pipeline_status': 'interviewing'})
    dup_a = save(client, '测试开发工程师（双休）')
    dup_b = save(client, '测试开发工程师（15薪）')
    client.post('/api/jobs/duplicates/mark', json={'primary_id': primary['id'], 'duplicate_ids': [dup_a['id']]})
    # dup_b 再次标记不影响已有成员；主记录管线不被覆盖
    client.post('/api/jobs/duplicates/mark', json={'primary_id': primary['id'], 'duplicate_ids': [dup_b['id']]})
    kept = repo.job(primary['id'])
    assert kept['pipeline_status'] == 'interviewing'
    assert repo.job(dup_a['id'])['duplicate_of'] == primary['id']
    assert repo.job(dup_b['id'])['duplicate_of'] == primary['id']


def test_release_restores_listing(client):
    repo = client.app.state.repo
    primary = save(client, '产品经理')
    dup = save(client, '产品经理（AI方向）')
    client.post('/api/jobs/duplicates/mark', json={'primary_id': primary['id'], 'duplicate_ids': [dup['id']]})
    result = client.post('/api/jobs/duplicates/release', json={'ids': [dup['id']]})
    assert result.json()['released'] == 1
    assert client.get('/api/jobs').json()['total'] == 2
    assert 'duplicate_of' not in repo.job(dup['id'])
    groups = client.get('/api/jobs/duplicates/scan').json()['groups']
    assert groups == []


def test_deleting_primary_promotes_duplicates(client):
    repo = client.app.state.repo
    primary = save(client, '运维工程师')
    dup = save(client, '运维工程师（外包勿投）')
    client.post('/api/jobs/duplicates/mark', json={'primary_id': primary['id'], 'duplicate_ids': [dup['id']]})
    client.post('/api/jobs/batch-delete', json={'ids': [primary['id']]})
    # 主记录没了：重复项自动晋升回独立岗位，不悬空
    assert 'duplicate_of' not in repo.job(dup['id'])
    assert client.get('/api/jobs').json()['total'] == 1


def test_mark_missing_primary_rejected(client):
    dup = save(client, '前端工程师')
    result = client.post('/api/jobs/duplicates/mark', json={'primary_id': 'J-nonexistent', 'duplicate_ids': [dup['id']]})
    assert result.status_code == 422


def test_recollection_preserves_duplicate_mark(client):
    repo = client.app.state.repo
    primary = save(client, '算法工程师')
    dup = save(client, '算法工程师（NLP）')
    client.post('/api/jobs/duplicates/mark', json={'primary_id': primary['id'], 'duplicate_ids': [dup['id']]})
    repo.save_job(dict(title='算法工程师（NLP）', company='甲公司', description='职责描述', salary='20-30K', location='北京'), 'boss')
    assert repo.job(dup['id'])['duplicate_of'] == primary['id']
