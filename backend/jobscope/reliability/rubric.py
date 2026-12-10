"""The only place a number is produced. Pure functions, no clock, no network, no model."""
from dataclasses import dataclass, field

from .limits import MIN_CITY_JOBS, MIN_COMPANY_JOBS, MIN_SENTIMENT_SAMPLES
from .models import Dimension, RuleFinding, SignalInput, can_stand_alone

RUBRIC_VERSION = 'rubric-11'

# assessment 才允许产生维度分。material 衡量的只是本项目手上有多少材料：
# 把「9/10 条岗位能解析出月薪」算成薪资待遇 90 分，用户读到的是「薪资给得好」，这是静默的谎言。
ASSESSMENT = 'assessment'
MATERIAL = 'material'


@dataclass(frozen=True)
class DimensionSpec:
    label: str
    weight: float


DIMENSIONS: dict[str, DimensionSpec] = {
    # 标签写明「公司」：这里评的是公司主体的经营稳定（成立年限/参保趋势/涉诉），
    # 不是这份工作或岗位的稳定——2026-11-15 用户反馈单写「稳定性」会被误读成后者。
    'stability': DimensionSpec('公司稳定性', 0.22),
    'pay': DimensionSpec('薪资待遇', 0.20),
    'operations': DimensionSpec('实际经营', 0.18),
    'people': DimensionSpec('人员情况', 0.16),
    'professional': DimensionSpec('专业性', 0.12),
    'industry': DimensionSpec('行业前景', 0.12),
}


@dataclass(frozen=True)
class RuleSpec:
    dimension: Dimension
    unit: str
    ttl_days: int
    template: str
    weight: float = 1.0
    max_points: float = 1.0
    kind: str = ASSESSMENT
    # scorer 返回 None 时 missing 里的缺口文案：要说清缺了什么，而不是笼统一句「数字不足」。
    gate_note: str = ''
    # 只给 extract 的规则清单用：声明该规则 value 里的字段名与取数约束，加规则不用改提示词。
    extract_hint: str = ''
    scorer: object = field(default=None, compare=False)


def band(value, table, fallback):
    for minimum, points in table:
        if value >= minimum:
            return points
    return fallback


def _pay_points(value):
    """报价中位数分层比值。比值由统计层按「同城+同职类+同经验档+同学历档」分层加权得出；
    付费接口只给聚合中位数时退回未分层比值（口径不同，出处说明里写明来源）。
    同城对照两个来源都认：报价池 ≥5 条，或该层用了官方工资基线兜底（city_baseline_layers>0，
    口径差异由统计层在口径正文写明）。公司侧 1 条报价的闸门不变。闸门不满足就返回 None，
    靠 gate_note 说清缺什么，绝不硬算。"""
    ratio = value.get('ratio')
    if not ratio:
        company_median, city_median = value.get('company_median'), value.get('city_median')
        ratio = company_median / city_median if company_median and city_median and city_median > 0 else None
    if not ratio or ratio <= 0:
        return None
    if (value.get('company_jobs') or 0) < MIN_COMPANY_JOBS:
        return None
    baseline_ok = (value.get('city_baseline_layers') or 0) > 0
    if not baseline_ok and (value.get('city_jobs') or 0) < MIN_CITY_JOBS:
        return None
    return band(ratio, [(1.2, 0.95), (1.0, 0.8), (0.85, 0.6), (0.7, 0.45)], 0.3)


def _jd_points(value):
    """岗位描述具体程度。归一上限写在这里：600 字 / 8 条职责 / 8 项技术栈是「把要做什么讲清楚」的常见量级，
    权重 0.25/0.30/0.25/0.20 合计 1.0；量的是描述具体与否，不是技术实力。
    2026-11-15 起单条完整 JD 也出分：评的就是「这份描述写得多清楚」（岗位级评价），
    样本条数随句子展示，不再用 ≥3 把单岗位研究挡在门外。"""
    if (value.get('jobs') or 0) < 1:
        return None
    chars = min(1.0, (value.get('chars_mean') or 0) / 600)
    items = min(1.0, (value.get('items_mean') or 0) / 8)
    skills = min(1.0, (value.get('skills_mean') or 0) / 8)
    share = min(1.0, max(0.0, value.get('quantified_share') or 0))
    return 0.25 * chars + 0.30 * items + 0.25 * skills + 0.20 * share


def _team_size_points(value):
    """团队规模自述的一致性。分数与规模大小完全无关：大公司写 5000-10000 人不是矛盾。
    compatible 是聚合层算出的「最大相互兼容自述子集」条数，share 只衡量自述之间说不说得拢。
    2026-11-15 起单条自述按中性 60 参考（用户要求维度可出分）：一致性无从校验就不按
    「矛盾」打分，句子会写明仅 1 条、中性计入；多条时仍按兼容比例评分。"""
    statements, compatible = value.get('statements') or 0, value.get('compatible') or 0
    if not value.get('median_size'):
        size = value.get('size')
        if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
            return 0.6
        return None
    if statements < 2:
        return 0.6
    share = compatible / statements
    return 0.9 if share >= 1 else (0.6 if share >= 0.66 else 0.3)


def _same_material_trend_points(value):
    """同一份公告里本期与上期的同比。上期缺失或非正就不出分——同比没有分母就是没有口径。"""
    current, previous = value.get('current'), value.get('previous')
    if current is None or previous is None or previous <= 0:
        return None
    return band((current - previous) / previous,
                [(0.2, 0.95), (0.05, 0.8), (-0.05, 0.65), (-0.2, 0.45)], 0.25)


def _patent_points(value):
    """专利申请活动两轴折算（rubric-10，国知局公布公告源配套）。规模轴看发明口径（公布加授权）：
    实用新型与外观的申请门槛低，不作为正面依据；发明分项取不到时按总命中数兜底，口径差异由
    证据文本写明。活跃轴看近三年命中总数——历史存量大但近年停摆不该拿满规模分。检索零命中
    不出分：申请人按公司名文本匹配，对不上也会零命中，不构成负面结论（服务/贸易类公司常见）。"""
    if (value.get('total') or 0) <= 0:
        return None
    invention = value.get('invention')
    scale = invention if isinstance(invention, (int, float)) and invention >= 0 else (value.get('total') or 0)
    scale_points = band(scale, [(100, 0.9), (30, 0.78), (10, 0.62), (3, 0.48)], 0.38)
    activity = value.get('recent_3y')
    if not isinstance(activity, (int, float)) or activity < 0:
        # 近三年口径未取到时只按规模轴出分，句子切换到「仅规模口径」变体，不报取不到的数字。
        return scale_points
    return 0.6 * scale_points + 0.4 * band(activity, [(20, 0.9), (8, 0.75), (3, 0.55), (1, 0.42)], 0.3)


RULES: dict[str, RuleSpec] = {
    # 2026-11-15 由线性（年数÷10）改分段：线性会让未满一年的公司落到 8 分这类极端值，
    # 档位与同日用户确认——不满 2 年 20、2-5 年 45、5-10 年 70、10 年以上满分。
    'company_age': RuleSpec('stability', '年', 365, 'company_age',
                            scorer=lambda v: band(v.get('years') or 0, [(10, 1.0), (5, 0.7), (2, 0.45)], 0.2)),
    'insured_headcount_trend': RuleSpec('stability', '人', 400, 'headcount_trend',
                                        scorer=lambda v: max(0.0, min(1.0, 0.5 + ((v.get('after', 0) - v.get('before', 0)) / max(v.get('before', 1), 1)) / 2))),
    # 检索不到案件可能是覆盖面不够，不是正面结论；ratio 为 0 时不产出分数。
    'judicial_case_ratio': RuleSpec('stability', '件/万人', 180, 'judicial_cases',
                                    gate_note='检索不到案件数可能是检索覆盖不足，案件数为 0 不作为正面结论',
                                    scorer=lambda v: band(v['ratio'], [(25, 0.3), (10, 0.55), (3, 0.75)], 0.9) if v.get('ratio') else None),
    # 2026-11-15 新增：工商登记企业类型指向的国企/非国企性质。flag 由采集端从公开页
    # 「企业类型」字段确定性判定（国有独资/控股等=1，明确非国有=0，未取到字段不出信号）；
    # 权重刻意低于同维度其他规则（0.6）：性质只是稳定性的一个侧面，不与年限/参保/涉诉等量齐观。
    'soe_status': RuleSpec('stability', '类', 365, 'soe_status', weight=0.6,
                           gate_note='需要先从商业站点公开页采集到「企业类型」字段才能判定',
                           extract_hint='材料明确写明企业类型为国有独资/国有控股/全民所有制/国家出资等时 value 填 {"flag": 1}；'
                                        '明确为自然人投资/私营/外商投资等非国有类型填 {"flag": 0}；材料没写或拿不准就不要输出',
                           scorer=lambda v: 0.85 if v.get('flag') else 0.55),
    # 2026-11-17 新增（qcc 实测校准配套，rubric-9）：官方信用风险名单。flag 由采集端从企查查
    # 风险区格确定性判定——失信被执行人/被执行人/经营异常/严重违法四行**全部显式可见**才产出
    # （任一 >0 → 1，全部为 0 → 0；行缺失＝覆盖不全，不出信号）。命中名单是重度负面；
    # 全零是「该来源未列记录」的中性偏正，与 soe_status 的良性档一致。
    'credit_risk': RuleSpec('stability', '条', 180, 'credit_risk', weight=0.8,
                            gate_note='需要企查查公开页风险区格里失信被执行人/被执行人/经营异常/严重违法四行全部显式可见才能判定',
                            scorer=lambda v: 0.1 if v.get('flag') else 0.85),
    # 行政处罚计数（历史口径行不参与）：处罚成因与严重程度差异很大，计数分档刻意保守、权重最低。
    'admin_penalty': RuleSpec('stability', '条', 365, 'admin_penalty', weight=0.5,
                              gate_note='需要企查查公开页风险区格里显式的「行政处罚」行（历史口径行不参与）',
                              scorer=lambda v: band(v.get('count') or 0, [(10, 0.25), (4, 0.45), (1, 0.6)], 0.8)),
    # 登记状态（存续/在业 vs 注销/吊销/清算）：确定性词表判定，终止状态是重度负面。
    'registration_status': RuleSpec('stability', '类', 180, 'registration_status', weight=0.5,
                                    gate_note='需要企查查公开页「登记状态」字段（存续/在业等为正常，注销/吊销/清算等为终止）',
                                    scorer=lambda v: 0.9 if v.get('flag') else 0.1),
    'salary_quote_coverage': RuleSpec('pay', '%', 120, 'salary_quote_coverage', kind=MATERIAL,
                                      scorer=lambda v: (v.get('known') or 0) / max(v.get('total') or 1, 1)),
    # R1：同城同层（职类/经验档/学历档一致）的报价中位数分层比值。样本闸门分两层：统计层
    # 每层本公司 ≥3 条、同层 ≥10 条，scorer 合计 ≥3/≥20；分层凑不齐就不出分——混层中位数
    # 是拿低层级岗位对标高层级基线，比不出分更误导。
    'pay_vs_city_median': RuleSpec('pay', '元', 90, 'pay_vs_city_median',
                                   gate_note=f'出分需要可比分层：同城、同职类、同经验与学历要求下本公司 ≥{MIN_COMPANY_JOBS} 条、同层 ≥{MIN_CITY_JOBS} 条；同层样本不足时可导入人社局工资基线兜底（数据与采集 → 工资基线），分层凑不齐就不比，缺口会写明缺哪一层',
                                   scorer=_pay_points),
    # R2：只统计完整 JD（description_status=complete），列表摘要不参与——半截描述评不了「讲清楚没有」。
    'jd_specificity': RuleSpec('professional', '条', 180, 'jd_specificity',
                               gate_note='出分需要至少 1 条完整岗位描述（完整职责未采集、只有列表摘要的岗位不参与）；有几条评几条，样本量随句子展示',
                               scorer=_jd_points),
    # 2026-12-09 新增（rubric-10，国知局公布公告源配套）：按申请人检索的专利命中计数。挂
    # 「专业性」维度、低权重：计数只是研发活动的代理指标，且申请人文本匹配可能含关联主体。
    # 仅浏览器采集产出，不设 extract_hint——材料里的自述专利数不进这条口径。
    'patent_activity': RuleSpec('professional', '件', 180, 'patent_activity', weight=0.5,
                                gate_note='国知局检索命中 0 条时不出分：申请人按公司名文本匹配，'
                                          '口径对不上也会零命中，不构成正面或负面结论',
                                scorer=_patent_points),
    # R3：公司口径的规模自述一致程度。value 由抽取端把多条自述聚合成一条（median_size/statements/compatible）；
    # 原始形态（仅 size）是公开页人员规模或单条 JD 自述，按中性 60 参考计入（rubric-7 起）。
    'team_size_statement': RuleSpec('people', '人', 240, 'team_size_statement',
                                    gate_note='需要至少 1 条公司口径的规模自述（招聘平台公司自述、登记人员规模、JD 团队自述均可）；仅 1 条时按中性参考计入，多条按一致性评分',
                                    extract_hint='每条材料单独一条，value 只填 {"size": 数字}；材料写的是区间（如 5000-10000 人）时另加 "size_max"；聚合由本项目代码完成，不要自己算中位数',
                                    scorer=_team_size_points),
    # R4/R5 刻意拆成两条而不是用 metric 字符串参数区分：_for_signal() 只保留数字字段，字符串塞不进去。
    'disclosure_revenue_trend': RuleSpec('operations', '元', 365, 'disclosure_revenue_trend',
                                         gate_note='需要本期与上期营收数字（同一份公告，或同一来源的相邻年度报告，如爱企查年报序列），且上期大于 0，才能算同比',
                                         extract_hint='value 填 {"current": 本期数字, "previous": 上期数字}，两个数字必须来自同一份公告，禁止跨材料或跨年份拼接',
                                         scorer=_same_material_trend_points),
    'disclosure_headcount_trend': RuleSpec('operations', '人', 365, 'disclosure_headcount_trend',
                                           gate_note='需要本期与上期在职人数（同一份公告，或同一来源的相邻年度报告，如爱企查年报序列），且上期大于 0，才能算同比',
                                           extract_hint='value 填 {"current": 本期数字, "previous": 上期数字}，两个数字必须来自同一份公告，禁止跨材料或跨年份拼接',
                                           scorer=_same_material_trend_points),
    'employee_review_sample': RuleSpec('people', '条', 180, 'employee_review_sample', kind=MATERIAL,
                                       scorer=lambda v: min(1.0, (v.get('samples') or 0) / 10)),
    # 2026-12-10 新增（rubric-11，社交舆情信号源配套）：AI 舆情提炼。模型只读已存的匿名评价
    # 原文（web_review 证据）产出三档方向（正面 1 / 中性 0 / 负面 -1），分数由本表固定映射
    # （80/60/40）——与 industry_trend_llm 同一套「模型判断、rubric 打分」纪律。三档比行业
    # 趋势的 85/60/35 压得更平：匿名评价噪声大、水军难辨，方向判断的置信度天然更低。样本闸门
    # MIN_SENTIMENT_SAMPLES=5 写进 scorer，低于门槛不出分（采集端快路径同用该值不起模型调用）。
    # 权重 0.6：people 维度的从属侧面，不与规模自述等量齐观。
    'employee_sentiment_llm': RuleSpec('people', '档', 7, 'employee_sentiment_llm', weight=0.6,
                                       gate_note=f'出分需要先从社交渠道收集到至少 {MIN_SENTIMENT_SAMPLES} 条员工评价材料，'
                                                 '再在「按来源补数据」手动发起 AI 舆情提炼（消耗模型额度）',
                                       scorer=lambda v: ({1: 0.8, 0: 0.6, -1: 0.4}.get(v.get('direction'))
                                                         if (v.get('samples') or 0) >= MIN_SENTIMENT_SAMPLES else None)),
    'disclosure_available': RuleSpec('operations', '份', 365, 'disclosure_available', kind=MATERIAL,
                                     scorer=lambda v: min(1.0, (v.get('count') or 0) / 4)),
    # R6：industry 维度 P1 不出分，只登记手上有几条行业与媒体材料，让缺口从「什么都没有」变成「有材料但无可评价依据」。
    'industry_media_count': RuleSpec('industry', '条', 365, 'industry_media_count', kind=MATERIAL,
                                     scorer=lambda v: min(1.0, (v.get('count') or 0) / 4)),
    # 2026-11-15 新增：AI 行业趋势判断（industry 维度第一条评估规则）。direction 由 LLM 结构化
    # 判断折算（上行 1 / 平稳 0 / 下行 -1），分数由本表固定映射（85/60/35）——模型只判断，
    # 不产生分数。TTL 7 天：模型知识非实时，过期就该重判而不是沿用旧判断。
    'industry_trend_llm': RuleSpec('industry', '档', 7, 'industry_trend_llm',
                                   gate_note='尚未发起 AI 行业判断（需在「按来源补数据」手动选择，消耗模型额度）',
                                   scorer=lambda v: {1: 0.85, 0: 0.6, -1: 0.35}.get(v.get('direction'))),
}

ASSESSING_BY_DIMENSION = {name: [rule for rule, spec in RULES.items() if spec.dimension == name and spec.kind == ASSESSMENT] for name in DIMENSIONS}

# 措辞变体表：键是规则模板名，值是该规则在特定数据形态下切换到的变体模板（wording.TEMPLATES
# 必须全量收录两套，test_reliability_wording 的一致性测试按 RULES + 本表双侧校验）。
# pay_vs_city_median 在对照来自官方工资基线时必须换句法，不许让「对照岗位」冒充招聘报价样本。
# patent_activity 在近三年口径未取到（第二段检索未完成）时切换到仅规模口径句法，不报取不到的数字。
TEMPLATE_VARIANTS = {'pay_vs_city_median': ('pay_vs_city_median_baseline',),
                     'patent_activity': ('patent_activity_scale_only',)}


@dataclass(frozen=True)
class DimensionOutcome:
    dimension: str
    label: str
    score: float | None
    confidence: float
    findings: list[RuleFinding]
    evidence_ids: list[str]
    missing: list[str]


@dataclass(frozen=True)
class RubricResult:
    score: float | None
    confidence: float
    dimensions: list[DimensionOutcome]
    findings: list[RuleFinding]
    stability_score: float | None = None
    pay_score: float | None = None
    operations_score: float | None = None
    people_score: float | None = None
    professional_score: float | None = None
    industry_score: float | None = None


def _for_signal(signal: SignalInput, spec: RuleSpec):
    """Returns a finding, or a gap sentence explaining why this signal cannot settle anything."""
    value = {key: number for key, number in signal.value.items() if isinstance(number, (int, float)) and not isinstance(number, bool)}
    if not value:
        return None, f'{signal.rule}（数值不完整，不计分）'
    points = spec.scorer(value)
    if points is None:
        # 缺口文案必须说清缺了什么：gate_note 按规则写死阈值，不再笼统一句「数字不足」。
        return None, f'{signal.rule}（{spec.gate_note or "现有数字不足以判断"}）'
    # 团队规模的原始形态（仅 size，来自公开页登记或单条 JD 自述）在展示层归一成
    # statements=1 的形状，模板一句话覆盖单条与多条两种口径，存储值保持原样不迁移。
    data = value
    if spec.template == 'team_size_statement' and 'median_size' not in value and 'size' in value:
        data = {'median_size': value['size'], 'statements': 1, 'compatible': 1,
                **{key: number for key, number in value.items() if key != 'size'}}
    # pay 维度的基线兜底必须换句法：对照是官方指导价位而不是同城报价池，模板不换就是口径说谎。
    template = spec.template
    if data.get('city_baseline_layers') and template in TEMPLATE_VARIANTS:
        template = TEMPLATE_VARIANTS[template][0]
    # 近三年口径缺失时专利句切换到「仅规模口径」变体：句子不许报出取不到的数字。
    if template == 'patent_activity' and 'recent_3y' not in data:
        template = TEMPLATE_VARIANTS['patent_activity'][0]
    return RuleFinding(rule=signal.rule, dimension=spec.dimension, score=round(100 * max(0.0, min(1.0, points)), 1),
                       template=template, data=data, evidence_id=signal.evidence_id,
                       source_class=signal.source_class, weight=spec.weight,
                       collected_at=signal.collected_at), ''


def score(signals, stale_rules=()):
    """Aggregate observed assessment rules only. Everything else is removed from both sides of the average."""
    findings, notes, sourced = [], {}, set()
    for signal in signals:
        spec = RULES.get(signal.rule)
        if spec is None:
            continue
        # 「尚无来源」只留给真的没有信号的规则：有信号但过期/闸门不满足的，缺口已有
        # 专属说明（已过期 / gate_note），不再叠加一句自相矛盾的「尚无来源」。
        sourced.add(signal.rule)
        if signal.rule in stale_rules:
            notes.setdefault(spec.dimension, []).append(f'{signal.rule}（已过期，超出 {spec.ttl_days} 天）')
            continue
        finding, note = _for_signal(signal, spec)
        if finding is None:
            notes.setdefault(spec.dimension, []).append(note)
            continue
        findings.append(finding)

    dimensions, per_dimension = [], {}
    for name, spec in DIMENSIONS.items():
        observed = [item for item in findings if item.dimension == name]
        usable = [item for item in observed if can_stand_alone(item.source_class)]
        blocked = [item for item in observed if item not in usable]
        rated = [item for item in usable if RULES[item.rule].kind == ASSESSMENT]
        # 自述与材料类依据照样展示文字和出处，只是不进加权。
        if blocked and not usable:
            notes.setdefault(name, []).append('仅有未经独立核实的自述材料，不计入分数')
        if rated:
            weight_sum = sum(item.weight for item in rated)
            value = round(sum(item.score * item.weight for item in rated) / weight_sum, 1)
            per_dimension[name] = value
            confidence = round(min(1.0, weight_sum / len(ASSESSING_BY_DIMENSION[name])), 3)
        else:
            value, confidence = None, 0.0
            if not ASSESSING_BY_DIMENSION[name]:
                # 没有可评价的规则时也要留下可行动的说明，否则用户看到一个空白维度。
                notes.setdefault(name, []).append('该维度还没有可评价的规则，下面只是已收集到的材料')
        gaps = [f'{rule}（尚无来源）' for rule in ASSESSING_BY_DIMENSION[name] if rule not in sourced]
        dimensions.append(DimensionOutcome(
            dimension=name, label=spec.label, score=value, confidence=confidence,
            findings=usable + blocked,
            evidence_ids=list(dict.fromkeys([item.evidence_id for item in usable + blocked])),
            missing=[*notes.get(name, []), *gaps]))
    weighted = sum(per_dimension[name] * DIMENSIONS[name].weight for name in per_dimension)
    denominator = sum(DIMENSIONS[name].weight for name in per_dimension)
    overall = round(weighted / denominator, 1) if denominator else None
    return RubricResult(score=overall, confidence=round(denominator, 3), dimensions=dimensions, findings=findings,
                        **{f'{name}_score': per_dimension.get(name) for name in DIMENSIONS})
