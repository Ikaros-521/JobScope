"""All outward-facing sentences come from here. Numbers and sources, never verdicts."""

WORDING_VERSION = 'wording-11'

# 这些词把「可核实的数字」升级成了对他人商誉的断言，任何模板产出命中即视为缺陷。
BANNED = ('欠薪', '拖欠工资', '黑心', '血汗', '骗子', '诈骗', '皮包公司', '跑路', '老赖', '倒闭',
          '裁员', '裁撤', '垃圾', '坑', '无良', '高危', '高风险', '危险', '不良', '劣迹', '信誉差', '不靠谱')
# 区间文案必须跟着分数语义走：55 分是「材料方向不一致」，不是「出现了问题」。
# 45-60 段以前写成「出现了值得你重点核实的信号」，一家成立 2 年却在扩员的公司会被这样描述，属于文案说谎。
# 2026-11-15：「稳定信号」写明是公司经营面的，避免被读成「这份工作的稳定性」。
_BANDS = ((75, '公开材料里公司经营稳定的信号偏多'),
          (60, '已有材料偏向中性，仍有维度缺少依据'),
          (45, '手上的材料方向不一致，请逐条对照下面的依据'),
          (0, '公开材料里出现了需要你重点核实的信号'))
# 总分那个百分比是「六个维度里按权重有据的部分」，不是单维度的依据充分度，别混称。
OVERALL = '综合参考分 {score}/100，维度覆盖 {confidence}%（按权重）。{band}。JobScope 只整理你能查到的公开材料，这个分数不是对公司的评价或结论。'
UNKNOWN_OVERALL = '可纳入计算的公开依据不足，暂不给出综合参考分。补齐下方缺口后重新计算。'
UNVERIFIED_SUFFIX = '（来自个人自述，未见独立核实）'
LLM_SUFFIX = '（模型判断，非实时数据）'

TEMPLATES = {
    'company_age': '登记信息显示成立约 {years} 年（来源见出处）。',
    'headcount_trend': '公开年报的参保人数由 {before} 人变为 {after} 人；原因可能有多种，本工具不推断经营好坏。',
    'judicial_cases': '公开裁判信息中相关案件约 {ratio} 件/万人参保规模；涉诉数量与用工质量没有既定关系，请结合案由自行判断。',
    'salary_quote_coverage': '该公司已保存岗位中 {known}/{total} 条能解析出人民币月薪区间，其余报价口径不支持。',
    # 条数多不代表可信，也不代表少；样本量大小的评价需要口径，模板里不许凭空断言。
    'employee_review_sample': '已收集 {samples} 条员工评价材料（逐条原文在公司资料库「自述」组，属个人经历陈述）。',
    'disclosure_available': '已保存 {count} 份公开公告元信息，正文是否已解析以出处标记为准。',
    # R1 的口径声明必须留在句子里：分层比的是「要求相当」的样本，报价对比不是到手薪资。
    # 模板只用两种统计量形状共有的键（本地分层与付费接口聚合都带 ratio/company_jobs/city_jobs），
    # 分层明细在出处口径正文里，不塞进这句。
    'pay_vs_city_median': '本公司 {company_jobs} 条已存岗位与同城 {city_jobs} 条对照岗位在可比分层（同职类、同经验要求、同学历要求）下的报价中位数比值约 {ratio}；只对比标注相当的样本；这是招聘平台报价的对比，不是实际到手薪资，不含奖金与股票，要求相当也不等于职级完全一致。',
    # 基线兜底变体（2026-11-17）：同层报价池不足、对照来自导入的官方工资基线时必须换句法，
    # 不许让「对照岗位」冒充招聘报价样本；口径差异（调查分位值 vs 在招报价）写进句子。
    'pay_vs_city_median_baseline': '本公司 {company_jobs} 条已存岗位在可比分层（同职类、同经验要求、同学历要求）下的报价，与导入的官方工资基线（人社局指导价位，覆盖 {city_baseline_layers} 个分层）对比的比值约 {ratio}；同层招聘报价样本不足，改用官方基线作对照，两种口径不同（调查分位值与在招岗位报价），比值只作方向性参考；不是实际到手薪资，不含奖金与股票。',
    # R2 衡量的是「把要做什么讲清楚没有」，模板必须把这条边界写死，不许滑成「技术强不强」。
    'jd_specificity': '该公司 {jobs} 条完整岗位描述平均 {chars_mean} 字，职责或要求条目平均 {items_mean} 条，可识别技术栈平均 {skills_mean} 项，含量化结果的条目占比 {quantified_share}；这衡量岗位描述把要做什么讲得有多具体，不代表公司技术实力。',
    # 2026-12-09 新增（rubric-10，专利双源配套）：计数只是登记的申请活动，不推断技术实力或
    # 经营好坏；申请人文本匹配可能含关联主体，计数口径（公布公告逐件/Google 专利族）与
    # 命中清单写在出处证据里。finding.data 只含数字键（_for_signal 过滤），模板不能引用
    # 检索词字符串，也不引用不保证存在的键（两源均不产发明分项）。
    'patent_activity': '按申请人检索命中 {total} 条专利，其中近三年 {recent_3y} 条；专利计数只反映登记的申请活动，不推断技术实力或经营好坏；申请人按公司名文本匹配，可能包含关联主体，计数口径与命中清单见出处。',
    'patent_activity_scale_only': '按申请人检索命中 {total} 条专利；近三年计数本轮未取到；专利计数只反映登记的申请活动，不推断技术实力或经营好坏；申请人按公司名文本匹配，可能包含关联主体，计数口径与命中清单见出处。',
    # R3 只说明规模与自述一致度：公司口径、未见独立核实、不评价规模好坏、不说明氛围，四个边界都写进句子。
    # 仅 1 条自述时一致性无从校验（中性参考），句子写明，不许让「中性」冒充「一致」。
    'team_size_statement': '公司口径的规模自述中位数约 {median_size} 人（共 {statements} 条自述、{compatible} 条相互兼容；仅 1 条时一致性无从校验，按中性参考计入）；规模属登记或招聘平台自述口径，未见独立核实，不评价规模好坏，也不说明团队氛围。',
    # R4/R5 的数字带着公告自己的口径（万元/亿元等），模板不添单位后缀；R5 严禁出现「裁员」「裁撤」。
    'disclosure_revenue_trend': '同一份公告里本期营业收入或营收数字为 {current}、上一期为 {previous}；同比由固定规则换算，营收变动有多种成因，本工具不推断经营好坏。',
    'disclosure_headcount_trend': '公告口径在职员工数由 {previous} 变为 {current}；人数变动有多种成因，本工具不推断经营好坏，也不据此判断招聘冻结。',
    # 2026-11-15 新增：企业类型判定的 flag 只登记性质（1=国有性质，0=非国有），
    # 不推断经营好坏；原始企业类型文字在出处证据里。
    'soe_status': '登记的企业类型经关键词判定为{flag}（1=国有独资/控股等国有性质，0=非国有）；这是性质登记，不推断经营好坏。',
    # 2026-11-17 新增三条（rubric-9 配套）：官方名单/处罚/登记状态都是确定性登记口径，
    # 句子写明来源与口径边界，不给任何断言性结论。
    'credit_risk': '企查查公开页风险区格里失信被执行人、被执行人、经营异常、严重违法四行显式可见，判定为{flag}（1=至少一项有记录，0=四项均无记录）；这是官方名单在该来源的登记口径，本条不推断经营好坏。',
    'admin_penalty': '企查查公开页风险区格的行政处罚计数为 {count} 条（历史口径行不参与）；处罚成因与严重程度差异很大，计数只作登记，本条不推断经营好坏。',
    'registration_status': '企查查公开页登记状态按固定词表判定为{flag}（1=存续/在业/开业等正常状态，0=注销/吊销/清算等终止状态）；这是登记口径，本条不推断经营好坏。',
    # 2026-11-15 新增：AI 行业趋势判断。direction 只登记三档（1/0/-1），分数由规则表折算；
    # 判断全文与依据在出处证据里，句尾由 render 追加模型判断后缀。
    'industry_trend_llm': 'AI 对该公司所在行业近期趋势的判断为{direction}（1=上行，0=平稳，-1=下行）；判断全文与依据见出处；行业趋势不等于该公司经营好坏。',
    # R6 只是材料计数：材料条数不代表行业前景好坏，作用是把「什么都没有」变成「有材料但仅作背景」。
    'industry_media_count': '已保存 {count} 条该公司相关的行业与媒体材料（媒体报道、公告）；材料计数本身不代表行业前景好坏，仅作背景阅读。',
    # 2026-12-10 新增（rubric-11，社交舆情信号源配套）：AI 舆情提炼。direction 只登记三档
    # （1/0/-1），分数由规则表折算；材料是匿名评价（个人经历陈述，来源多样且可能含水军），
    # 判断全文与依据在出处证据里，句尾由 render 追加模型判断后缀。禁用词表照常约束。
    'employee_sentiment_llm': 'AI 对已存 {samples} 条员工评价材料的舆情方向提炼为{direction}（1=正面，0=中性，-1=负面）；匿名评价属个人经历陈述、来源多样且无法核实，方向只作参考信号，判断全文与依据见出处。',
}


def lint(text):
    return [word for word in BANNED if word in text]


def band(score):
    return next(label for minimum, label in _BANDS if score >= minimum)


def render(finding):
    template = TEMPLATES[finding.template]
    text = template.format(**finding.data)
    if finding.source_class in ('employee', 'media'):
        text = text.rstrip('。') + UNVERIFIED_SUFFIX
    if finding.source_class == 'llm':
        text = text.rstrip('。') + LLM_SUFFIX
    return text


def overall_text(score_value, confidence):
    if score_value is None:
        return UNKNOWN_OVERALL
    return OVERALL.format(score=score_value, confidence=round(confidence * 100), band=band(score_value))


def assert_clean(result):
    """Guard used by the service: one assertive sentence or one un-sourced finding fails the build."""
    texts = [render(item) for item in result.findings] + [overall_text(result.score, result.confidence)]
    offenders = {text: lint(text) for text in texts if lint(text)}
    if offenders:
        raise ValueError(f'措辞命中禁用词，已停止输出：{offenders}')
    unlinked = [item.rule for item in result.findings if not item.evidence_id]
    if unlinked:
        raise ValueError(f'依据缺少证据编号：{unlinked}')
