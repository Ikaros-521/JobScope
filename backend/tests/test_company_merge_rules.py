"""主体归一分层规则的标注集回归（2026-12-11 批次 6，方案 §8）。

样本取自生产库 2026-12-11 的 622 个实体（只留公司名与岗位量级，不含任何别的数据），按当时的
逐对人工核对分成三组：

- SAME：同一主体的不同写法。必须被提出来（召回），且档位钉死——能一键全收的只有规则确信层；
- DIFFERENT：不同主体（各地同名公司、分公司、匿名写法、同名不同城）。任何一档都不许提；
- LOOK_ALIKE：名字像但多半是另一家（子公司 / 事业部）。提出来让人看一眼可以，绝不能进规则确信层。

改规则先过这里：确信层出现任何一条 DIFFERENT / LOOK_ALIKE 即零误报被破坏；SAME 掉出建议即召回回退。
城市只出现在排除项里（同名不同城不出建议），不作为「同一家」的依据。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope import company_merge

# (a, b, a 岗位, b 岗位, 预期规则, 预期档位)
SAME = [
    ('得力', '得力集团', 9, 1, 'suffix', 'confident'),
    ('北京瞬歌智能科技', '北京瞬歌智能科技有限公司', 1, 0, 'suffix', 'confident'),
    ('吉林壹码通网络科技', '吉林壹码通网络科技有限公司', 1, 0, 'suffix', 'confident'),
    ('杭州有朋咨询服务', '杭州有朋咨询服务有限公司', 1, 0, 'suffix', 'confident'),
    ('上海万宝盛华信息科技', '万宝盛华信息科技(上海)有限公司', 12, 0, 'bracket', 'confident'),
    ('浙江优尼家杭州分公司', '浙江优尼家智能科技有限公司杭州分公司', 1, 3, 'alias', 'confident'),
    ('源诚科技', '杭州源诚科技有限公司', 10, 8, 'city-form', 'review'),
    ('零跑科技', '浙江零跑科技股份有限公司', 45, 19, 'contain', 'review'),
    ('吉利控股集团', '浙江吉利控股集团', 4, 11, 'contain', 'review'),
    ('杭州捷配', '杭州捷配智能科技股份有限公司', 31, 38, 'prefix', 'review'),
    ('掌中云', '福州掌中云科技有限公司', 3, 8, 'prefix', 'review'),
    ('海康威视', '杭州海康威视数字技术股份有限公司', 3, 1, 'prefix', 'review'),
    ('杭州知沧', '杭州知沧科技有限公司', 2, 1, 'prefix', 'review'),
    ('星源未来', '星源未来科技', 1, 1, 'prefix', 'review'),
    ('云途', '云途航空', 3, 3, 'prefix', 'review'),
]

# (a, b, a 岗位, b 岗位)
DIFFERENT = [
    # 企业名录里的各地同名公司：只有一侧有岗位。
    ('源诚科技', '东莞源诚科技有限公司', 10, 0),
    ('零跑科技', '南京零跑科技有限公司', 45, 0),
    ('零跑科技', '上海智慧零跑科技有限公司', 45, 0),
    ('方舟智创', '北京方舟智创产业运营管理有限公司', 5, 0),
    ('常佰岁', '温州常佰岁健康科技有限公司', 7, 0),
    ('万卷智能科技', '万卷智能科技(宁波)有限公司', 1, 0),
    # 2 字字号 + 对「带不带城市」说法不一致：同字号的另一家公司。
    ('凯捷', '青岛凯捷重工机械有限公司', 2, 1),
    ('云象', '洛阳云象网络科技有限公司', 1, 1),
    ('华为', '上海华为技术有限公司', 16, 1),
    # 分公司是独立登记的主体。
    ('吉林壹码通网络科技有限公司', '吉林壹码通网络科技有限公司杭州分公司', 1, 3),
    # 同名不同城。
    ('洛阳源诚网络科技有限公司', '济南源诚网络科技有限公司', 0, 0),
    ('深圳零跑科技有限公司', '重庆零跑科技有限公司', 1, 1),
    # 岗位匿名写法。
    ('某大型互联网公司', '北京某大型互联网公司', 7, 1),
    ('杭州某大型互联网上市公司', '某大型互联网公司', 3, 3),
]

# (a, b, a 岗位, b 岗位)：名字像、多半是另一家（子公司 / 事业部）——可以提醒人看一眼，不能替人拍板。
LOOK_ALIKE = [
    ('华为', '华为终端有限公司', 16, 3),
    ('网易', '网易游戏', 1, 1),
    ('阿里巴巴集团', '阿里巴巴千问事业部', 21, 11),
]

CODED_NAME = '万宝盛华信息科技(上海)有限公司'


def entities():
    """标注集里的全部实体。生产库的两处身份事实一并还原：主体确认后的代码行、确认时登记的搜索词别名。"""
    rows = {}

    def add(name, jobs, code='', aliases=()):
        row = rows.setdefault(name, dict(id=name, name=name, jobs_count=jobs, credit_code='', aliases=[]))
        row['credit_code'] = row['credit_code'] or code
        row['aliases'] = sorted({*row['aliases'], *aliases})

    for a, b, a_jobs, b_jobs, *_ in [*SAME, *DIFFERENT, *LOOK_ALIKE]:
        add(a, a_jobs)
        add(b, b_jobs)
    add('浙江优尼家智能科技有限公司杭州分公司', 3, code='91330110MAEJ1PYC8E', aliases=['浙江优尼家杭州分公司'])
    add(CODED_NAME, 0, code='913101083121949754')
    return list(rows.values())


def tiers():
    """{档位: {无序名字对: 规则}}。"""
    result = company_merge.classify(entities())
    return {tier: {frozenset((pair['a'], pair['b'])): pair['rule'] for pair in result[tier]}
            for tier in company_merge.TIERS}


def test_same_subject_pairs_are_all_proposed_at_the_pinned_tier():
    """召回：每一对「同一主体」都要被提出来，且档位与规则钉死（确信层才允许一键全收）。"""
    found = tiers()
    for a, b, _a_jobs, _b_jobs, rule, tier in SAME:
        assert found[tier].get(frozenset((a, b))) == rule, f'同一主体「{a} × {b}」没被提出来，或档位 / 规则不对'


def test_different_subjects_are_never_proposed_in_any_tier():
    """零误报：不同主体在任何一档都不出现——这一条是「规则确信层可一键全收」的全部前提。"""
    found = tiers()
    for a, b, _a_jobs, _b_jobs in DIFFERENT:
        proposed = [tier for tier in company_merge.TIERS if frozenset((a, b)) in found[tier]]
        assert proposed == [], f'不同主体「{a} × {b}」被提成了建议：{proposed}'


def test_look_alikes_never_reach_the_confident_tier():
    """名字像但多半是另一家：至多进「需要你判断」，绝不进规则确信层。"""
    confident = tiers()['confident']
    for a, b, _a_jobs, _b_jobs in LOOK_ALIKE:
        assert frozenset((a, b)) not in confident, f'子公司 / 事业部「{a} × {b}」进了确信层'


def test_confident_tier_has_no_surprises():
    """反向也钉一遍：确信层恰好等于标注过的那几对——规则改动新增的确信对必须先人工核对再进标注集。"""
    assert set(tiers()['confident']) == {frozenset((a, b)) for a, b, _aj, _bj, _rule, tier in SAME if tier == 'confident'}


def test_same_name_rows_of_a_confirmed_subject_are_confident():
    """主体确认留下的「裸名行 + 代码行」是同一主体的两行：确信层，方向是并回代码行。"""
    rows = [*entities(), dict(id=f'{CODED_NAME}#bare', name=CODED_NAME, jobs_count=0, credit_code='', aliases=[])]
    result = company_merge.classify(rows)
    assert [(pair['rule'], pair['a'], pair['b']) for pair in result['confident'] if pair['rule'] == 'same-name'] == \
        [('same-name', CODED_NAME, CODED_NAME)]
    bare, coded = rows[-1], next(item for item in rows if item['name'] == CODED_NAME and item['credit_code'])
    assert company_merge.merge_order(bare, coded)[0] is coded and company_merge.merge_order(coded, bare)[0] is coded


def test_same_city_alone_never_makes_a_pair():
    """城市不参与认定同一家：同城但字号无关的两个名字，连建议都没有。"""
    assert company_merge.classify([
        dict(id='x', name='杭州甲科技有限公司', jobs_count=5, credit_code='', aliases=[]),
        dict(id='y', name='杭州乙科技有限公司', jobs_count=5, credit_code='', aliases=[]),
    ]) == dict(confident=[], review=[], excluded={}, scanned=2)


def test_exclusions_do_not_depend_on_job_counts():
    """排除项不看岗位量级：双方都有岗位的匿名写法 / 分公司 / 同名不同城照样不提。"""
    noisy = [dict(id=name, name=name, jobs_count=9, credit_code='', aliases=[])
             for name in ('某大型互联网公司', '北京某大型互联网公司', '华星控股集团', '华星控股集团杭州分公司',
                          '深圳甲科技有限公司', '武汉甲科技有限公司')]
    result = company_merge.classify(noisy)
    assert result['confident'] == [] and result['review'] == []
    assert result['excluded'] == {'placeholder': 1, 'branch': 1, 'city': 1}
