import json
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope import company_merge
from jobscope.main import create_app
from jobscope.repository import Repository


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def save_job(repo, company, index, salary='15-20K'):
    repo.save_job(dict(company=company, title=f'后端工程师{index}', location='杭州', salary=salary,
                       description_status='listing', description='负责服务端开发 经验：3-5年 学历：本科',
                       source='boss', url=f'https://jobs.example.com/m{index}'), 'boss')


def test_merge_companies_unions_aliases_and_migrates_children(tmp_path):
    """合并 = 别名并集 + signals/报告迁移 + 删被并方实体行。"""
    repo = Repository(tmp_path)
    save_job(repo, '甲公司', 1)
    save_job(repo, '甲公司', 2)
    repo.resolve_company('甲公司', aliases=['甲旧称'])
    save_job(repo, '乙公司', 3)
    save_job(repo, '乙别称', 4)
    repo.resolve_company('乙公司', aliases=['乙别称'])
    a = repo.find_company('甲公司')
    b = repo.find_company('乙公司')
    # 信号 id 与 identity 都是全表唯一，双方不可能持有同键行；INSERT OR IGNORE 只是并发时序的保险。
    # 这里验证正常迁移：B 名下的信号与报告搬家到 A，一条不丢。
    with repo.connection() as conn:
        def add_signal(row_id, company_id, identity, owner):
            conn.execute('''INSERT INTO company_signals
                (id, company_id, identity, rule, dimension, source_class, evidence_id, observed_at, payload, created_at)
                VALUES (?, ?, ?, 'salary_quote_coverage', 'pay', 'platform', 'E-1', '', ?, '2026-11-13T00:00:00Z')''',
                (row_id, company_id, identity, json.dumps({'owner': owner})))
        add_signal('S-keep', a['id'], 'I1', '甲')
        add_signal('S-move', b['id'], 'I2', '乙')
        add_signal('S-move2', b['id'], 'I3', '乙2')
        conn.execute('INSERT INTO company_reliability VALUES (?, ?, ?, ?)',
                     (b['id'], 'HASH-1', '2026-11-13T00:00:00Z', json.dumps({'score': 50})))

    merged = repo.merge_companies(a['id'], b['id'])
    assert merged['aliases'] == sorted(['乙公司', '乙别称', '甲旧称'])
    assert repo.find_company('乙公司') is None, '被并方实体行应删除'
    with repo.connection() as conn:
        rows = conn.execute("SELECT id, json_extract(payload,'$.owner') FROM company_signals WHERE company_id=? "
                            'ORDER BY id', (a['id'],)).fetchall()
        assert [tuple(row) for row in rows] == [('S-keep', '甲'), ('S-move', '乙'), ('S-move2', '乙2')], '被并方信号一条不丢地搬家'
        reports = conn.execute('SELECT count(*) FROM company_reliability WHERE company_id=?', (a['id'],)).fetchone()[0]
        assert reports == 1, '被并方报告迁移到主名'
        assert conn.execute('SELECT count(*) FROM company_signals WHERE company_id=?', (b['id'],)).fetchone()[0] == 0
    # 实体口径的岗位数在合并后立即聚合（别名名下的岗位计入主名）：甲 2 条 + 乙系 2 条。
    entities = {item['name']: item for item in repo.list_merge_entities()}
    assert entities['甲公司']['jobs_count'] == 4
    with pytest.raises(ValueError):
        repo.merge_companies(a['id'], a['id'])


def test_split_alias_rebuilds_independent_entity(tmp_path):
    repo = Repository(tmp_path)
    save_job(repo, '甲公司', 1)
    save_job(repo, '甲别称', 2)
    repo.resolve_company('甲公司', aliases=['甲别称'])
    host = repo.find_company('甲公司')
    reborn = repo.split_alias(host['id'], '甲别称')
    assert reborn['name'] == '甲别称' and reborn['aliases'] == []
    host_after = repo.find_company('甲公司')
    assert '甲别称' not in host_after['aliases']
    with pytest.raises(ValueError):
        repo.split_alias(host['id'], '不存在的别名')


def test_merge_proposals_lifecycle_and_dedup(tmp_path):
    repo = Repository(tmp_path)
    assert repo.add_merge_proposal('甲公司', '乙公司', 'rule:form 测试') is not None
    assert repo.add_merge_proposal('乙公司', '甲公司', '反方向同对') is None, '任一方向已有 pending 则跳过'
    assert repo.add_merge_proposal('甲公司', '甲公司', '自合并') is None
    proposal = repo.list_merge_proposals()[0]
    accepted = repo.resolve_merge_proposal(proposal['id'], 'accepted')
    assert accepted['status'] == 'accepted' and accepted['resolved_at']
    with pytest.raises(ValueError):
        repo.resolve_merge_proposal(proposal['id'], 'dismissed')  # 已处理的建议不能二次流转
    # accepted 之后同对不再重提；dismissed 的另一对也不再进候选。
    assert repo.add_merge_proposal('甲公司', '乙公司', '再来') is None
    other = repo.add_merge_proposal('丙公司', '丁公司', 'rule:substring')
    dismissed = repo.resolve_merge_proposal(other['id'], 'dismissed')
    assert dismissed['status'] == 'dismissed'
    assert repo.add_merge_proposal('丙公司', '丁公司', '重提') is None


def entity(name, jobs=1, code='', aliases=(), id=None):
    return dict(id=id or name, name=name, jobs_count=jobs, credit_code=code, aliases=list(aliases))


def tiers_of(entities):
    """{档位: {（无序名字对）}} 与完整分类结果。"""
    result = company_merge.classify(entities)
    return {tier: {frozenset((pair['a'], pair['b'])) for pair in result[tier]} for tier in company_merge.TIERS}, result


def stub_model(monkeypatch, verdict_for):
    """把抽取模型换成按名字对给判定的桩，并记录送进模型的名单。返回记录列表。"""
    calls = []

    def fake_complete(config, system, user, **kwargs):
        calls.append(json.loads(user))
        verdicts = [dict(index=index, **dict(zip(('verdict', 'confidence', 'reason'), verdict_for(pair))))
                    for index, pair in enumerate(calls[-1])]
        return json.dumps({'verdicts': verdicts}, ensure_ascii=False), {}

    monkeypatch.setattr('jobscope.settings.purpose_configured', lambda purpose: True)
    monkeypatch.setattr('jobscope.settings.get_purpose_config', lambda purpose: {'url': 'x', 'model': 'm'})
    monkeypatch.setattr('jobscope.model_transport.complete', fake_complete)
    return calls


def wait_task(client, task_id):
    for _ in range(50):
        task = client.get(f'/api/tasks/{task_id}').json()['task']
        if task['status'] not in ('running', 'pending'):
            return task
        time.sleep(0.2)
    raise AssertionError('任务没有结束')


def test_rule_tiers_confident_and_review():
    """分层（2026-12-11 批次 6）：只差组织形式后缀 / 括号地名前移 → 规则确信；
    字号相同、开头、包含关系 → 需要你判断。名字不像的不提也不计入排除。"""
    entities = [
        entity('北京字节跳动科技有限公司', 5), entity('字节跳动科技', 2),               # 字号相同，一边带城市
        entity('蚂蚁科技集团股份有限公司', 1), entity('杭州蚂蚁科技有限公司', 4),         # 后缀叠加 + 城市前缀差异
        entity('阿里云计算有限公司', 3), entity('阿里', 1),                             # 2 字开头，都不带城市
        entity('得力', 9), entity('得力集团', 1),                                       # 只差后缀
        entity('万宝盛华信息科技(上海)有限公司', 0), entity('上海万宝盛华信息科技', 12),  # 括号地名前移
        entity('杭州捷配', 31), entity('杭州捷配智能科技股份有限公司', 38),              # 2 字开头，同城
        entity('无关公司', 9),
    ]
    tiers, result = tiers_of(entities)
    assert tiers['confident'] == {frozenset(('得力', '得力集团')),
                                  frozenset(('上海万宝盛华信息科技', '万宝盛华信息科技(上海)有限公司'))}
    assert tiers['review'] == {frozenset(('北京字节跳动科技有限公司', '字节跳动科技')),
                               frozenset(('杭州蚂蚁科技有限公司', '蚂蚁科技集团股份有限公司')),
                               frozenset(('阿里', '阿里云计算有限公司')),
                               frozenset(('杭州捷配', '杭州捷配智能科技股份有限公司'))}
    assert not any('无关公司' in pair for pairs in tiers.values() for pair in pairs)
    assert result['excluded'] == {}, '不像的对不算排除'
    assert {pair['tier'] for pair in company_merge.candidates(entities)} == {'confident', 'review'}
    notes = {pair['rule']: pair['note'] for pair in company_merge.candidates(entities)}
    assert notes['suffix'] and notes['bracket'] and notes['prefix'] and notes['city-form']


def test_review_layer_requires_jobs_on_both_sides_but_confident_does_not():
    """只有一侧有岗位的相似对不提——生产实测几乎都是企业名录里的各地同名公司；
    规则确信层不看岗位数：0 岗位的全称行并进有岗位的简称行是纯清理。"""
    assert company_merge.candidates([entity('源诚科技', 10), entity('东莞源诚科技有限公司', 0)]) == []
    assert company_merge.classify([entity('源诚科技', 10), entity('东莞源诚科技有限公司', 0)])['excluded'] == {'nojobs': 1}
    kept = company_merge.candidates([entity('杭州有朋咨询服务', 1), entity('杭州有朋咨询服务有限公司', 0)])
    assert [(pair['tier'], pair['rule']) for pair in kept] == [('confident', 'suffix')]


def test_never_proposed_placeholder_branch_city_conflict_or_code_mismatch():
    """四类排除（只报数量、不出建议）：岗位匿名写法 / 分公司 / 同名不同城 / 信用代码不同。
    码互斥（2026-12-04）与城市冲突（2026-12-04）沿用——城市只用来排除，不用来认定同一家。"""
    entities = [
        entity('某大型互联网公司', 7), entity('北京某大型互联网公司', 1),
        entity('华星控股集团', 2), entity('华星控股集团杭州分公司', 1),
        entity('深圳甲科技有限公司', 5), entity('武汉甲科技有限公司', 2),
        entity('乙科技有限公司', 5, code='91440300MA5E2C2CXC'),
        entity('深圳乙科技有限公司', 2, code='91420100MA5E2D2DXD'),
    ]
    assert company_merge.candidates(entities) == []
    assert company_merge.classify(entities)['excluded'] == {'placeholder': 1, 'branch': 1, 'city': 1, 'code': 1}


def test_same_name_rows_and_registered_alias_are_identity_facts():
    """同名双行（主体确认前的裸名行 + 确认后的代码行）与登记过的别名是身份事实：规则确信，
    不受分公司排除与岗位数条件影响。"""
    entities = [
        entity('万宝盛华信息科技(上海)有限公司', 0, id='bare'),
        entity('万宝盛华信息科技(上海)有限公司', 0, code='913101083121949754', id='coded'),
        entity('浙江优尼家杭州分公司', 1, id='alias-row'),
        entity('浙江优尼家智能科技有限公司杭州分公司', 4, code='91330110MAEJ1PYC8E', aliases=['浙江优尼家杭州分公司'], id='host'),
        entity('吉林壹码通网络科技有限公司杭州分公司', 3, id='other-branch'),
    ]
    tiers, result = tiers_of(entities)
    assert tiers['confident'] == {frozenset(('万宝盛华信息科技(上海)有限公司',) * 2),
                                  frozenset(('浙江优尼家杭州分公司', '浙江优尼家智能科技有限公司杭州分公司'))}
    assert tiers['review'] == set() and result['excluded'] == {}


def test_two_char_prefix_needs_a_consistent_region():
    """2 字字号的开头关系最弱：两个名字对「带不带城市前缀」说法不一致时不提（「凯捷」×「青岛凯捷重工机械」）；
    说法一致时照提，交给「需要你判断」——「杭州捷配」×「杭州捷配智能科技」正是靠它扫出来的。"""
    assert company_merge.candidates([entity('凯捷', 2), entity('青岛凯捷重工机械有限公司', 1)]) == []
    for pair in ([entity('云途', 3), entity('云途航空', 3)], [entity('杭州捷配', 31), entity('杭州捷配智能科技股份有限公司', 38)]):
        assert [(item['tier'], item['rule']) for item in company_merge.candidates(pair)] == [('review', 'prefix')]


def test_merge_order_prefers_the_coded_side():
    """有码方固定做主名：合并只保留主名那一行，被并方的代码随之丢弃，所以 auto / a / b 结果一致
    （面板的对调对它同样禁用）。都没绑码时 auto 按岗位数、显式指定优先。"""
    coded, jobs = entity('万宝盛华信息科技(上海)有限公司', 0, code='9131'), entity('上海万宝盛华信息科技', 12)
    for choice in ('auto', 'a', 'b'):
        assert company_merge.merge_order(coded, jobs, choice) == (coded, jobs)
        assert company_merge.merge_order(jobs, coded, choice) == (coded, jobs)
    left, right = entity('甲', 3), entity('乙', 5)
    assert company_merge.merge_order(left, right, 'auto') == (right, left)
    assert company_merge.merge_order(left, right, 'a') == (left, right) and company_merge.merge_order(left, right, 'b') == (right, left)
    tied = entity('丙', 5)
    assert company_merge.merge_order(left := entity('丁', 5), tied, 'auto')[0] is left, '岗位数并列取 a'


def test_merging_never_drops_a_confirmed_identity(client, tmp_path):
    """连带修（2026-12-11）：合并只保留主名那一行，被并方的信用代码随之丢弃。修前手动合并（左边
    为主）与「对调」都能把有码方并进裸名——用户确认过的主体静默丢失；两边绑了不同代码（子公司 /
    关联公司）也能合并成功。现在有码方固定做主名，不同代码在唯一的落库入口拒绝。"""
    repo = Repository(tmp_path)
    for index in range(12):
        save_job(repo, '上海万宝盛华信息科技', index)
    repo.confirm_identity('万宝盛华信息科技(上海)有限公司', '913101083121949754')
    # 手动合并：裸名（岗位多）填在主名位，照样由代码行做主名。
    response = client.post('/api/companies/merge', json=dict(company_a='上海万宝盛华信息科技', company_b='万宝盛华信息科技(上海)有限公司'))
    assert response.status_code == 200, response.text
    survivor = response.json()['company']
    assert survivor['name'] == '万宝盛华信息科技(上海)有限公司' and survivor['credit_code'] == '913101083121949754'
    assert '上海万宝盛华信息科技' in survivor['aliases'] and survivor['aliases'].count(survivor['name']) == 0
    assert repo.find_company('上海万宝盛华信息科技')['credit_code'] == '913101083121949754'
    # 建议合并把方向对调到裸名：同样拦不住代码行做主名。
    save_job(repo, '得力', 30)
    repo.confirm_identity('得力集团有限公司', '913300007042033004')
    task = wait_task(client, client.post('/api/companies/merge/scan').json()['task']['id'])
    assert task['status'] == 'completed'
    proposal = next(item for item in client.get('/api/companies/merge/overview').json()['proposals']
                    if item['company_a'] == '得力' and item['status'] == 'pending')
    assert proposal['primary'] == 'b', '面板显示的默认方向 = 已绑信用代码的一方'
    flipped = client.post(f"/api/companies/merge/proposals/{proposal['id']}/accept", json=dict(primary='a'))
    assert flipped.status_code == 200, flipped.text
    assert flipped.json()['company']['credit_code'] == '913300007042033004'
    # 绕过路由直接把有码方当被并方：落库入口自己拒绝，两家都原样。
    bare = repo.resolve_company('丙公司')
    with pytest.raises(ValueError, match='必须由它做主名'):
        repo.merge_companies(bare['id'], repo.find_company('得力集团有限公司')['id'])
    assert repo.find_company('丙公司') is not None and repo.find_company('得力集团有限公司')['credit_code'] == '913300007042033004'
    # 两家各绑不同代码 = 两个法人：路由与落库入口都拒绝，谁也不动。
    repo.confirm_identity('甲科技有限公司', '91310000MA1FL00001')
    repo.confirm_identity('乙科技有限公司', '91310000MA1FL00002')
    refused = client.post('/api/companies/merge', json=dict(company_a='甲科技有限公司', company_b='乙科技有限公司'))
    assert refused.status_code == 422 and '不同的统一社会信用代码' in refused.json()['detail']
    with pytest.raises(ValueError, match='不同的统一社会信用代码'):
        repo.merge_companies(repo.find_company('甲科技有限公司')['id'], repo.find_company('乙科技有限公司')['id'])
    assert repo.find_company('乙科技有限公司') is not None and repo.find_company('甲科技有限公司') is not None


def test_scan_city_conflict_is_not_proposed_even_with_a_confident_model(tmp_path, monkeypatch):
    """同名不同城连建议都不提：模型犯糊涂判 same 0.95 也轮不到它——排除层不进模型，谁也复活不了。"""
    repo = Repository(tmp_path)
    save_job(repo, '深圳甲科技有限公司', 1)
    save_job(repo, '武汉甲科技有限公司', 2)
    calls = stub_model(monkeypatch, lambda pair: ('same', 0.95, '写法形式差异'))
    summary = company_merge.scan(repo)
    assert calls == [] and summary['proposed'] == 0
    assert summary['excluded'] == {'city': 1} and '同名不同城 1 对' in summary['message']
    assert repo.list_merge_proposals() == []
    # 两家实体各自独立存活。
    assert repo.find_company('深圳甲科技有限公司') and repo.find_company('武汉甲科技有限公司')


def test_scan_never_auto_merges_and_sends_only_review_pairs_to_the_model(tmp_path, monkeypatch):
    """自动合并数为 0：模型判 same 高置信也只落待审；模型只看「需要你判断」那层，分公司那对不进模型。"""
    repo = Repository(tmp_path)
    for index in range(3):
        save_job(repo, '北京字节跳动科技有限公司', index)
    save_job(repo, '字节跳动科技', 9)
    save_job(repo, '得力', 10)
    save_job(repo, '得力集团', 11)
    save_job(repo, '华星控股集团', 12)
    save_job(repo, '华星控股集团杭州分公司', 13)

    calls = stub_model(monkeypatch, lambda pair: ('same', 0.95, '全称与简称'))
    summary = company_merge.scan(repo)
    assert 'merged' not in summary and '未自动合并任何一对' in summary['message']
    assert (summary['confident'], summary['review'], summary['proposed'], summary['excluded']) == (1, 1, 2, {'branch': 1})
    assert [sorted((pair['a'], pair['b'])) for pair in calls[0]] == [['北京字节跳动科技有限公司', '字节跳动科技']], \
        '规则确信层不过模型，排除层不进模型'
    # 谁都没被并：两个实体各自独立存活。
    assert repo.find_company('字节跳动科技') is not None and repo.find_company('得力集团') is not None
    pending = repo.list_merge_proposals()
    assert len(pending) == 2 and all(item['status'] == 'pending' for item in pending)
    hinted = next(item for item in pending if '字节' in item['company_a'] + item['company_b'])
    assert 'rule:city-form' in hinted['reason'] and 'llm:same(0.95)' in hinted['reason']
    assert all('llm:' not in item['reason'] for item in pending if '得力' in item['company_a'] + item['company_b'])


def test_scan_without_model_falls_back_to_rule_proposals(tmp_path, monkeypatch):
    """模型未配置：候选照常分层落待审（reason 标规则来源），扫描不失败。"""
    monkeypatch.setattr('jobscope.settings.purpose_configured', lambda purpose: False)
    repo = Repository(tmp_path)
    save_job(repo, '北京字节跳动科技有限公司', 1)
    save_job(repo, '字节跳动科技', 2)
    summary = company_merge.scan(repo)
    assert summary['proposed'] == 1 and summary['review'] == 1 and 'merged' not in summary
    assert '未配置抽取模型' in summary['message']
    assert repo.list_merge_proposals()[0]['reason'].startswith('rule:')


def test_same_name_proposal_needs_an_explicit_opt_in(tmp_path):
    """建议表默认拒收「两边同名」（防自合并）；同名双行的建议由扫描显式放开，忽略后不再重提。"""
    repo = Repository(tmp_path)
    assert repo.add_merge_proposal('甲公司', '甲公司', 'rule:same-name 测试') is None
    proposal = repo.add_merge_proposal('甲公司', '甲公司', 'rule:same-name 测试', allow_same_name=True)
    assert proposal and proposal['company_a'] == proposal['company_b'] == '甲公司'
    repo.resolve_merge_proposal(proposal['id'], 'dismissed')
    assert repo.add_merge_proposal('甲公司', '甲公司', '再来', allow_same_name=True) is None


def test_accept_confident_merges_only_that_tier_and_keeps_the_coded_identity(client, tmp_path):
    """一键全收：只收规则确信层；同名双行并回代码行、带岗位的搜索词实体并进代码行（身份不丢）；
    「需要你判断」的原样待审；再收一次是空操作。"""
    repo = Repository(tmp_path)
    for index in range(3):
        save_job(repo, '万宝盛华信息科技(上海)有限公司', index)  # 主体确认前落的裸名行
    for index in range(5):
        save_job(repo, '上海万宝盛华信息科技', 10 + index)
    repo.confirm_identity('万宝盛华信息科技(上海)有限公司', '913101083121949754')
    save_job(repo, '得力', 20)
    save_job(repo, '得力集团', 21)
    save_job(repo, '杭州捷配', 22)
    save_job(repo, '杭州捷配智能科技股份有限公司', 23)

    scan = client.post('/api/companies/merge/scan')
    task = wait_task(client, scan.json()['task']['id'])
    assert task['status'] == 'completed' and '规则确信 3 对' in task['message'] and '需要你判断 1 对' in task['message']
    overview = client.get('/api/companies/merge/overview').json()
    annotated = {(item['company_a'], item['company_b']): item for item in overview['proposals']}
    same = annotated[('万宝盛华信息科技(上海)有限公司', '万宝盛华信息科技(上海)有限公司')]
    assert same['tier'] == 'confident' and same['rule'] == 'same-name' and same['primary'] == 'a'
    bracket = annotated[('上海万宝盛华信息科技', '万宝盛华信息科技(上海)有限公司')]
    assert bracket['primary'] == 'b', '面板显示的默认方向 = 已绑信用代码的一方'
    assert annotated[('杭州捷配', '杭州捷配智能科技股份有限公司')]['tier'] == 'review'

    result = client.post('/api/companies/merge/accept-confident')
    assert result.status_code == 200, result.text
    body = result.json()
    assert body['failed'] == [] and len(body['merged']) == 3
    names = [item['name'] for item in body['entities']]
    assert names.count('万宝盛华信息科技(上海)有限公司') == 1, '同名双行并成一行'
    assert '上海万宝盛华信息科技' not in names and '得力集团' not in names
    survivor = next(item for item in body['entities'] if item['name'] == '万宝盛华信息科技(上海)有限公司')
    assert survivor['credit_code'] == '913101083121949754' and survivor['jobs_count'] == 8
    assert '上海万宝盛华信息科技' in survivor['aliases']
    assert repo.find_company('上海万宝盛华信息科技')['credit_code'] == '913101083121949754'
    statuses = {(item['company_a'], item['company_b']): item['status'] for item in body['proposals']}
    assert statuses[('杭州捷配', '杭州捷配智能科技股份有限公司')] == 'pending'
    assert [status for pair, status in statuses.items() if pair != ('杭州捷配', '杭州捷配智能科技股份有限公司')] == ['accepted'] * 3
    again = client.post('/api/companies/merge/accept-confident').json()
    assert again['merged'] == [] and again['failed'] == []


@pytest.mark.parametrize('error, expected', [
    (ValueError('模拟：扫描后被并发处理'), '并发处理'),   # 业务异常：原文回给用户
    (RuntimeError('模拟：磁盘错误'), 'RuntimeError'),    # 未预期异常：只坏一对，整批不中断
])
def test_accept_confident_keeps_going_when_one_pair_fails(client, tmp_path, monkeypatch, error, expected):
    """单对失败不中断其余（业务异常与未预期异常都一样）：失败明细随响应回去；合并在前、标记在后，
    失败的建议仍是待审、没被消耗。"""
    repo = Repository(tmp_path)
    save_job(repo, '得力', 1)
    save_job(repo, '得力集团', 2)
    save_job(repo, '杭州有朋咨询服务', 3)
    save_job(repo, '杭州有朋咨询服务有限公司', 4)
    task = wait_task(client, client.post('/api/companies/merge/scan').json()['task']['id'])
    assert task['status'] == 'completed'
    original = Repository.merge_companies
    doomed = repo.find_company('得力集团')['id']

    def flaky(self, primary_id, secondary_id):
        if secondary_id == doomed:
            raise error
        return original(self, primary_id, secondary_id)

    monkeypatch.setattr(Repository, 'merge_companies', flaky)
    result = client.post('/api/companies/merge/accept-confident')
    assert result.status_code == 200, result.text
    body = result.json()
    assert [(item['a'], item['b']) for item in body['merged']] == [('杭州有朋咨询服务', '杭州有朋咨询服务有限公司')]
    assert [(item['a'], item['b']) for item in body['failed']] == [('得力', '得力集团')]
    assert expected in body['failed'][0]['error']
    assert repo.find_company('得力集团') is not None and repo.find_company('杭州有朋咨询服务有限公司') is None
    statuses = {(item['company_a'], item['company_b']): item['status'] for item in body['proposals']}
    assert statuses[('得力', '得力集团')] == 'pending' and statuses[('杭州有朋咨询服务', '杭州有朋咨询服务有限公司')] == 'accepted'


def test_evidence_under_a_confirmed_name_no_longer_recreates_the_bare_row(tmp_path):
    """连带修（2026-12-11）：证据 / 岗位落库登记主体时，名字已是某个已绑码主体的名 / 别名就不另起裸名行。
    修前每存一条证据（包括报告重算落的本地信号）都按裸名 upsert——主体确认后同名裸名行被反复重建，
    合并多少次都会被下一次存证写回来（生产库 3 组同名双行即此因）。"""
    repo = Repository(tmp_path)
    save_job(repo, '杭州方舟智创网络科技有限公司', 1)  # 确认前落的裸名行
    repo.confirm_identity('杭州方舟智创网络科技有限公司', '91330109MAKE72TT1E', '方舟智创')
    bare = lambda: sorted(item['name'] for item in repo.list_merge_entities() if not item['credit_code'])
    assert bare() == ['杭州方舟智创网络科技有限公司']
    # 主名 / 搜索词别名 / 新岗位：都不再长出裸名行（别名名下的岗位照常计入该实体）。
    repo.save_evidence(dict(title='资料', company='杭州方舟智创网络科技有限公司', kind='user_material', text='x'), 'user_import')
    save_job(repo, '方舟智创', 2)
    repo.save_evidence(dict(title='资料2', company='方舟智创', kind='user_material', text='y'), 'user_import')
    assert bare() == ['杭州方舟智创网络科技有限公司']
    coded = next(item for item in repo.list_merge_entities() if item['credit_code'])
    assert coded['jobs_count'] == 2
    legacy = next(item for item in repo.list_merge_entities() if not item['credit_code'])
    assert repo.find_company('杭州方舟智创网络科技有限公司')['id'] == coded['id'], '按名读已指向代码行，裸名行只是残留'
    merged = repo.merge_companies(coded['id'], legacy['id'])
    assert bare() == [], '合并后裸名行消失'
    from jobscope.reliability.service import ReliabilityService
    ReliabilityService(repo).recompute(merged['name'])  # 报告重算会落本地信号证据——正是修前写回裸名行的路径
    repo.save_evidence(dict(title='资料3', company=merged['name'], kind='user_material', text='z'), 'user_import')
    assert [item['name'] for item in repo.list_merge_entities()] == ['杭州方舟智创网络科技有限公司']
    assert repo.find_company('方舟智创')['credit_code'] == '91330109MAKE72TT1E'


def test_unregistering_still_creates_a_bare_entity(tmp_path):
    """修的只是「已绑码主体的名字」这一种：没登记过的公司照旧登记裸名实体（资料库随材料生长）。"""
    repo = Repository(tmp_path)
    repo.save_evidence(dict(title='资料', company='新公司', kind='user_material', text='x'), 'user_import')
    assert repo.find_company('新公司') is not None and repo.find_company('新公司')['credit_code'] == ''


def test_merge_api_manual_scan_accept_split(client, tmp_path):
    repo = Repository(tmp_path)
    for index in range(2):
        save_job(repo, '甲公司', index)
    save_job(repo, '乙公司', 7)
    # 两对可成候选的公司：丙（后缀/城市前缀差异）与丁（子串），扫描后进待审。
    save_job(repo, '丙科技', 20)
    save_job(repo, '杭州丙科技有限公司', 21)
    save_job(repo, '某某科技', 22)
    save_job(repo, '北京某某科技有限公司', 23)

    # 手动合并：甲吸收乙，报告重算不炸，overview 立即反映。
    merged = client.post('/api/companies/merge', json={'company_a': '甲公司', 'company_b': '乙公司'})
    assert merged.status_code == 200, merged.text
    assert merged.json()['company']['name'] == '甲公司'
    assert any(item['name'] == '乙公司' for item in merged.json()['entities']) is False
    # 合并不存在的主体 → 422。
    assert client.post('/api/companies/merge', json={'company_a': '甲公司', 'company_b': '没有这家'}).status_code == 422

    # 拆分：把别名拆回独立实体。
    host = repo.find_company('甲公司')
    split = client.post(f'/api/companies/{host["id"]}/split', json={'alias': '乙公司'})
    assert split.status_code == 200 and split.json()['company']['name'] == '乙公司'
    assert '乙公司' not in repo.find_company('甲公司')['aliases']

    # 扫描端点：模型未配置（默认 fixture 环境），后台线程跑完规则候选进待审。
    scan = client.post('/api/companies/merge/scan')
    assert scan.status_code == 200 and scan.json()['task']['id']
    task_id = scan.json()['task']['id']
    for _ in range(50):
        task = client.get(f'/api/tasks/{task_id}').json()['task']
        if task['status'] not in ('running', 'pending'):
            break
        time.sleep(0.2)
    assert task['status'] == 'completed', task['message']

    # 待审建议：接受（auto 方向按岗位数取主名）与忽略。
    proposals = client.get('/api/companies/merge/overview').json()['proposals']
    pending = [item for item in proposals if item['status'] == 'pending']
    assert pending
    accepted = client.post(f'/api/companies/merge/proposals/{pending[0]["id"]}/accept', json={'primary': 'auto'})
    assert accepted.status_code == 200, accepted.text
    again = client.post(f'/api/companies/merge/proposals/{pending[0]["id"]}/accept', json={'primary': 'auto'})
    assert again.status_code == 422, '已处理的建议不能重复接受'
    if len(pending) > 1:
        dismissed = client.post(f'/api/companies/merge/proposals/{pending[1]["id"]}/dismiss')
        assert dismissed.status_code == 200


def test_compare_layers_count_alias_jobs_after_merge(client, tmp_path):
    """compare 分层模式按实体口径（名称+别名）聚岗位：归并后别名名下的岗位立即计入分层。"""
    repo = Repository(tmp_path)
    save_job(repo, '甲公司', 1)
    save_job(repo, '甲公司', 2)
    save_job(repo, '甲别称', 3)
    repo.resolve_company('甲公司', aliases=['甲别称'])
    rows = client.get('/api/reliability/compare?companies=甲公司').json()['companies']
    assert rows[0]['total_jobs'] == 3, '别名名下的岗位计入分层概要'
    # 未登记实体的名字退回单名匹配（不 500）。
    unknown = client.get('/api/reliability/compare?companies=没登记过的公司').json()['companies']
    assert unknown[0]['total_jobs'] == 0
