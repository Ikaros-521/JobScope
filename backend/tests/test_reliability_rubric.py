import sys
from pathlib import Path

import pytest

from jobscope.reliability.wording import render

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope.reliability.rubric import ASSESSMENT, DIMENSIONS, MATERIAL, RULES, score


def sig(rule, value, source_class='official', evidence='E-1'):
    from jobscope.reliability.models import SignalInput
    return SignalInput(company_id='CO-1', dimension=RULES[rule].dimension, rule=rule, value=value,
                       unit=RULES[rule].unit, source_class=source_class, evidence_id=evidence,
                       observed_at='', collected_at='2026-11-09T00:00:00+00:00')


def test_every_rule_declares_a_dimension_ttl_and_kind():
    for name, rule in RULES.items():
        assert rule.dimension in DIMENSIONS
        assert rule.ttl_days > 0
        assert rule.template
        assert rule.kind in {ASSESSMENT, MATERIAL}


def test_missing_rules_leave_the_dimension_unknown_instead_of_mid_range():
    result = score([sig('company_age', {'years': 8})])
    pay = next(item for item in result.dimensions if item.dimension == 'pay')
    assert pay.score is None and pay.confidence == 0
    assert result.confidence < 1


def test_absence_of_negative_signals_does_not_raise_the_score():
    bare = score([])
    assert bare.score is None
    assert bare.confidence == 0


def test_overall_averages_only_dimensions_with_assessment_rules():
    result = score([sig('company_age', {'years': 8}), sig('insured_headcount_trend', {'before': 312, 'after': 330})])
    stability = next(item for item in result.dimensions if item.dimension == 'stability')
    assert result.score == stability.score
    assert result.confidence == round(DIMENSIONS['stability'].weight, 3)


def test_material_rules_describe_coverage_without_producing_a_score():
    # 「9/10 条岗位能解析出月薪」是本项目的数据覆盖度，不是对这家公司的薪资待遇。
    result = score([sig('salary_quote_coverage', {'known': 9, 'total': 10})])
    pay = next(item for item in result.dimensions if item.dimension == 'pay')
    assert result.score is None and pay.score is None and pay.confidence == 0
    assert [item.rule for item in pay.findings] == ['salary_quote_coverage']
    # P1 起 pay 有了评价规则（pay_vs_city_median）：缺口是「尚无来源」，不再是「没有可评价的规则」。
    assert any('pay_vs_city_median' in line and '尚无来源' in line for line in pay.missing)


def test_absence_of_court_records_is_not_read_as_a_compliment():
    result = score([sig('company_age', {'years': 8}), sig('judicial_case_ratio', {'ratio': 0})])
    stability = next(item for item in result.dimensions if item.dimension == 'stability')
    assert [item.rule for item in stability.findings] == ['company_age']
    assert any('judicial_case_ratio' in line for line in stability.missing)


def test_employee_only_findings_cannot_settle_a_dimension():
    result = score([sig('employee_review_sample', {'samples': 3, 'negative': 3}, source_class='employee')])
    people = next(item for item in result.dimensions if item.dimension == 'people')
    assert people.score is None
    assert people.missing


def test_stale_signals_are_excluded_and_reported_as_missing():
    result = score([sig('company_age', {'years': 8})], stale_rules={'company_age'})
    stability = next(item for item in result.dimensions if item.dimension == 'stability')
    assert stability.score is None
    assert 'company_age' in ' '.join(stability.missing)


# --- P1 四条样本闸门：不满足就不出分，且缺口文案能看出具体原因 ---

def test_pay_gate_fails_when_the_city_sample_is_below_five():
    # 闸门放宽到 own≥2 / city≥5（limits.py 单一事实源）：对照池 4 条仍拦。
    result = score([sig('pay_vs_city_median', {'company_median': 20000, 'city_median': 18000,
                                               'ratio': 1.11, 'company_jobs': 5, 'city_jobs': 4})])
    pay = next(item for item in result.dimensions if item.dimension == 'pay')
    assert pay.score is None and pay.confidence == 0
    assert any('pay_vs_city_median' in line and '同层 ≥5 条' in line for line in pay.missing)


def test_pay_gate_fails_when_the_city_stratum_baseline_is_below_five():
    """2026-11-15 起公司侧 1 条即可比（单条报价=岗位级评价）；拦的是同层基线不足。"""
    result = score([sig('pay_vs_city_median', {'company_median': 20000, 'city_median': 18000,
                                               'ratio': 1.11, 'company_jobs': 1, 'city_jobs': 4})])
    pay = next(item for item in result.dimensions if item.dimension == 'pay')
    assert pay.score is None
    assert any('同层 ≥5 条' in line for line in pay.missing)


def test_a_single_company_quote_scores_against_the_stratum_baseline():
    """单条报价 vs 同层基线（≥5 条）也出分：样本条数随句子展示，不冒充公司薪资水平。"""
    result = score([sig('pay_vs_city_median', {'company_median': 20000, 'city_median': 18000,
                                               'ratio': 1.11, 'company_jobs': 1, 'city_jobs': 30})])
    pay = next(item for item in result.dimensions if item.dimension == 'pay')
    assert pay.score is not None and pay.findings[0].data['company_jobs'] == 1


def test_pay_gate_fails_without_a_positive_ratio_or_median():
    # 比值与中位数都不成立时闸门必须拦住：没有正的分母就不出分，缺口由 gate_note 说清。
    result = score([sig('pay_vs_city_median', {'company_median': 20000, 'city_median': 0,
                                               'ratio': 0, 'company_jobs': 5, 'city_jobs': 30})])
    pay = next(item for item in result.dimensions if item.dimension == 'pay')
    assert pay.score is None and pay.confidence == 0
    assert any('pay_vs_city_median' in line and '分层' in line for line in pay.missing)


def test_team_size_scores_neutral_with_a_single_statement():
    """2026-11-15 起（rubric-7）：仅 1 条自述按中性 60 参考计入——一致性无从校验就不按矛盾打分，
    句子写明「仅 1 条」；原始形态（仅 size）在展示层归一成 statements=1，仍可渲染。"""
    result = score([sig('team_size_statement', {'median_size': 30, 'statements': 1, 'compatible': 1})])
    people = next(item for item in result.dimensions if item.dimension == 'people')
    assert people.score == 60.0 and people.findings[0].score == 60.0
    primitive = score([sig('team_size_statement', {'size': 8000, 'size_max': 9999})])
    p_people = next(item for item in primitive.dimensions if item.dimension == 'people')
    assert p_people.score == 60.0
    text = render(p_people.findings[0])
    assert '仅 1 条' in text and '中性参考' in text and '{' not in text
    # 零值/无值仍不出分：中性 60 只给有数字的自述。
    empty = score([sig('team_size_statement', {})])
    assert next(item for item in empty.dimensions if item.dimension == 'people').score is None


def test_trend_gate_fails_without_a_positive_previous_value():
    result = score([sig('disclosure_revenue_trend', {'current': 120000000, 'previous': 0})])
    operations = next(item for item in result.dimensions if item.dimension == 'operations')
    assert operations.score is None
    assert any('上期大于 0' in line for line in operations.missing)
    result = score([sig('disclosure_headcount_trend', {'current': 240, 'previous': -5})])
    operations = next(item for item in result.dimensions if item.dimension == 'operations')
    assert operations.score is None


# --- P1 新规则的映射表，与规格逐档一致 ---

def test_pay_ratio_bands_follow_the_spec():
    def pay_at(company, city):
        result = score([sig('pay_vs_city_median', {'company_median': company, 'city_median': city,
                                                   'ratio': 0, 'company_jobs': 5, 'city_jobs': 30})])
        return next(item for item in result.dimensions if item.dimension == 'pay').score
    assert pay_at(24000, 20000) == 95.0   # ratio 1.2
    assert pay_at(21000, 20000) == 80.0   # ratio 1.05
    assert pay_at(18000, 20000) == 60.0   # ratio 0.9
    assert pay_at(15000, 20000) == 45.0   # ratio 0.75
    assert pay_at(12000, 20000) == 30.0   # ratio 0.6


def test_jd_specificity_scores_even_a_single_complete_description():
    """2026-11-15 起单条完整 JD 也出分（评的就是这份描述写得多清楚）；零条仍不出分。"""
    base = {'jobs': 3, 'chars_mean': 600.0, 'items_mean': 8.0, 'skills_mean': 8.0, 'quantified_share': 1.0}
    result = score([sig('jd_specificity', base)])
    professional = next(item for item in result.dimensions if item.dimension == 'professional')
    # 四个子指标全部触顶：加权和就是满分。
    assert professional.score == 100.0
    single = score([sig('jd_specificity', {**base, 'jobs': 1})])
    assert next(item for item in single.dimensions if item.dimension == 'professional').score == 100.0
    none = score([sig('jd_specificity', {**base, 'jobs': 0})])
    assert next(item for item in none.dimensions if item.dimension == 'professional').score is None


def test_team_size_scores_statement_agreement_not_size_itself():
    def people_at(statements, compatible):
        result = score([sig('team_size_statement', {'median_size': 30.0, 'statements': statements,
                                                    'compatible': compatible})])
        return next(item for item in result.dimensions if item.dimension == 'people').score
    # 分数只跟自述之间的相容占比有关：30 人与 3000 人的公司在自述一致时同分。
    assert people_at(2, 2) == 90.0
    assert people_at(3, 2) == 60.0
    assert people_at(4, 1) == 30.0
    small = score([sig('team_size_statement', {'median_size': 8.0, 'statements': 3, 'compatible': 3})])
    large = score([sig('team_size_statement', {'median_size': 8000.0, 'statements': 3, 'compatible': 3})])
    assert small.score == large.score == 90.0


def test_revenue_and_headcount_trends_share_the_yoy_bands():
    def trend_at(rule, current, previous):
        result = score([sig(rule, {'current': current, 'previous': previous})])
        return next(item for item in result.dimensions if item.dimension == 'operations').score
    for rule in ('disclosure_revenue_trend', 'disclosure_headcount_trend'):
        assert trend_at(rule, 130, 100) == 95.0   # +30%
        assert trend_at(rule, 110, 100) == 80.0   # +10%
        assert trend_at(rule, 100, 100) == 65.0   # 持平
        assert trend_at(rule, 85, 100) == 45.0    # -15%
        assert trend_at(rule, 60, 100) == 25.0    # -40%


def test_industry_stays_unscored_with_only_a_material_registration():
    result = score([sig('industry_media_count', {'count': 3})])
    industry = next(item for item in result.dimensions if item.dimension == 'industry')
    assert result.score is None and industry.score is None and industry.confidence == 0
    # rubric 层的 RuleFinding 不带 kind：登记类这条在规则表里就是 MATERIAL，持久化后才写成 null 分。
    assert [item.rule for item in industry.findings] == ['industry_media_count']
    assert RULES['industry_media_count'].kind == MATERIAL
    # 2026-11-15 起 industry 有了评估规则（AI 行业判断）：只有材料时缺口指向那条规则尚无来源，
    # 不再是「该维度没有可评价的规则」。
    assert any('industry_trend_llm' in line and '尚无来源' in line for line in industry.missing)


@pytest.mark.parametrize('years,expected', [(0.8, 20.0), (1.9, 20.0), (2, 45.0), (4.9, 45.0),
                                            (5, 70.0), (9.9, 70.0), (10, 100.0), (39.2, 100.0)])
def test_company_age_is_banded_not_linear(years, expected):
    """2026-11-15 用户确认的分带：不满 2 年 20、2-5 年 45、5-10 年 70、10 年以上满分。

    线性（年数÷10）会让未满一年的公司落到 8 分极端值；分带让「新」不再等于「几乎零分」。
    """
    result = score([sig('company_age', {'years': years})])
    stability = next(item for item in result.dimensions if item.dimension == 'stability')
    assert stability.score == expected


def test_soe_status_scores_both_sides_and_industry_trend_maps_three_directions():
    """国企性质：flag 折算 85/55（权重低于同维度其他规则）；行业趋势：上行/平稳/下行 85/60/35。"""
    soe = lambda flag: next(item for item in result_dimensions([sig('soe_status', {'flag': flag})])
                            if item.dimension == 'stability')
    assert soe(1).score == 85.0 and soe(0).score == 55.0
    for direction, expected in ((1, 85.0), (0, 60.0), (-1, 35.0)):
        industry = next(item for item in result_dimensions([sig('industry_trend_llm', {'direction': direction}, 'llm')])
                        if item.dimension == 'industry')
        assert industry.score == expected
        assert industry.confidence == 1.0


def result_dimensions(signals):
    return score(signals).dimensions


# ── 专利申请活动（rubric-10，2026-12-09 双源配套）──────────────────────────────
def test_patent_activity_two_axis_bands_and_zero_gate():
    scorer = RULES['patent_activity'].scorer
    # 零命中不出分：申请人精确文本匹配，口径对不上也零命中，不判负（court 零案件同款闸门）。
    assert scorer({'total': 0}) is None
    # 近三年缺失只按规模轴；发明分项缺失按总数兜底（口径差异写进证据文本）。
    assert scorer({'total': 50}) == pytest.approx(0.78)
    assert scorer({'total': 50, 'invention': 50}) == pytest.approx(0.78)
    # 大存量 + 近年活跃：两轴高档合成。
    assert scorer({'total': 500, 'invention': 500, 'recent_3y': 100}) == pytest.approx(0.6 * 0.9 + 0.4 * 0.9)
    # 大存量近年停摆：活跃轴触底但不归零（0 条是事实陈述，不是重罚）。
    assert scorer({'total': 500, 'recent_3y': 0}) == pytest.approx(0.6 * 0.9 + 0.4 * 0.3)


def test_patent_activity_platform_signal_scores_and_feeds_professional():
    result = score([sig('patent_activity', {'total': 385, 'recent_3y': 39}, source_class='platform')])
    professional = next(item for item in result.dimensions if item.dimension == 'professional')
    assert professional.score is not None  # platform 可独立支撑维度分
    text = render(next(item for item in result.findings if item.rule == 'patent_activity'))
    assert '不推断技术实力' in text and '见出处' in text  # 句子只做登记陈述，口径细节在证据里


def test_patent_activity_without_recent_switches_to_scale_only_template():
    result = score([sig('patent_activity', {'total': 385})])
    finding = next(item for item in result.findings if item.rule == 'patent_activity')
    assert finding.template == 'patent_activity_scale_only'
    text = render(finding)
    assert '近三年计数本轮未取到' in text and '385' in text
    full = score([sig('patent_activity', {'total': 385, 'recent_3y': 39})])
    assert next(item for item in full.findings if item.rule == 'patent_activity').template == 'patent_activity'
