"""待决策队列（2026-12-12 易用性方案批次 7B）。

今日概览的「待决策」与岗位研究页的「待决策队列」按钮共用这一处口径：完整 JD + 从未出过任何
报告 + 未收藏、不在管线里 + 没判「不投」+ 不在「稍后」期内。此前那个按钮只在提示里写着
「未收藏」，实际没过滤（生产库里 28 个已收藏岗位躺在队列里），排序键「适配分」在这批岗位上
全是空值——实际是「最近更新在前」，而一次批量补读会把几百条的更新时间刷成同一分钟。

排序只用来排、不用来滤：词面相似度不能当过滤条件，零命中的岗位照样排在队列尾部。
顺序是「与偏好没有硬冲突的在前 → 粗排分高的在前 → 最近更新的在前」。粗排与 Agent 工具
match_jobs 是同一份实现（preference_profile / signals / match_score），两边不会漂移。

三个动作都落在岗位自己的字段上（用户意图，重采集幸存，见 Repository.save_job 的幸存名单）：
- 去投 = 标「意向」进管线（既有语义：设状态即收藏、标星即评估）。不是「已投递」——投递动作
  发生在招聘站，之后由 Boss 投递同步把状态推进过去；
- 不投 = decide='no'：永久离开待决策，档案与证据原样保留，随时可撤销；
- 稍后 = decide='later' + decide_until：到期自动回到队列。
"""
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

# 稍后几天再出现：招聘帖的存活周期以周计，一周之后「稍后」的那批还活着就还会回来。
DECIDE_SNOOZE_DAYS = 7
DECIDE_MAX_DAYS = 90
# 非 boss 来源默认不进待决策（易用性方案 §7 的裁决：功能保留、可一键显示）。
DECIDE_DEFAULT_SOURCES = ('boss',)
DECIDE_MAX_LIMIT = 50
STALE_AFTER_DAYS = 30

# 偏好薪资解析：只认 k/千 单位的显式数字（区间或下限），面议/年薪/时薪不参与比较。
# 区间两种写法都认：「20-30k」（单位在尾）与「20k-30k」（单位在前）。
_PREF_SALARY_RANGE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:[kK千]\s*)?[-–~到至]\s*(\d+(?:\.\d+)?)\s*[kK千]')
_PREF_SALARY_FLOOR = re.compile(r'(\d+(?:\.\d+)?)\s*[kK千]\s*(?:以上|起步|起)|不低于\s*(\d+(?:\.\d+)?)\s*[kK千]?|至少\s*(\d+(?:\.\d+)?)\s*[kK千]?')
# 否定式偏好：「不接受外包」「不要出差」→ 负向词。只认这几种明写的否定，拿不准的不猜。
_NEGATIVE = re.compile(r'(?:不接受|不考虑|不要|排除|避免)\s*([\u4e00-\u9fffA-Za-z0-9]{2,8})')
# 负向词前面紧挨着这些词时不算「被提到」——「非外包」「不是外包」说的是相反的事。
_NEGATED_BY = ('非', '不是', '没有', '无', '拒绝')
# 卡片回给前端的字段：不带 JD 正文（全文走 /jobs/{id}）。
_CARD_FIELDS = ('id', 'title', 'company', 'location', 'salary', 'url', 'source', 'updated_at',
                'starred', 'pipeline_status', 'description_status', 'reliability_score',
                'rule_terms_hit', 'rule_terms_total')


def preference_profile(statements):
    """偏好语句 → 可匹配的确定性信号（纯函数，与语句存在哪里无关；自 Agent 工具 match_jobs 抽出）。

    薪资：偏好语句里的薪资下限/区间（元/月，与岗位 salary_monthly_* 同单位）。只认 k/千单位的
    显式数字；面议、年薪、时薪不参与，避免把不可比口径硬比。区间两种写法都认：「20-30k」
    （单位在尾）与「20k-30k」（单位在前）。
    词元：ASCII 技能词 + 中文整段（≤8字）+ 长段 4 字滑窗。2 字片段只用于地点匹配（城市名普遍
    2~3 字），正文匹配不用，避免「期望」「坐标」类噪声。
    负向词（批次 7B 新增，Agent 工具的粗排不读这一项）：「不接受外包」→「外包」。地点没有
    负向判断——两字片段人人都有一堆，拿它下「不在偏好城市」的结论必是错的。
    """
    lo = hi = None
    ascii_terms, content_terms, location_terms, negatives = set(), set(), set(), {}
    for item in statements:
        text = str(item.get('statement') or '')
        for a, b in _PREF_SALARY_RANGE.findall(text):
            a, b = float(a) * 1000, float(b) * 1000
            if a > b:
                a, b = b, a
            lo = a if lo is None else min(lo, a)
            hi = b if hi is None else max(hi, b)
        for groups in _PREF_SALARY_FLOOR.findall(text):
            value = next((g for g in groups if g), None)
            if value:
                floor = float(value) * 1000
                lo = floor if lo is None else min(lo, floor)
        for match in _NEGATIVE.finditer(text):
            negatives.setdefault(match.group(1), match.group(0))
        for token in re.findall(r'[A-Za-z][A-Za-z0-9_+#.]{1,30}', text):
            ascii_terms.add(token.casefold())
        for run in re.findall(r'[\u4e00-\u9fff]{2,16}', text):
            if len(run) <= 8:
                content_terms.add(run)
            else:
                content_terms.update(run[i:i + 4] for i in range(len(run) - 3))
            location_terms.update(run[i:i + 2] for i in range(len(run) - 1))
    return dict(salary_lo=lo, salary_hi=hi, ascii_terms=ascii_terms, content_terms=content_terms,
                location_terms=location_terms, negatives=negatives)


def mentions(term, text):
    """负向词是否真的被提到。"""
    start = 0
    while True:
        index = text.find(term, start)
        if index < 0:
            return False
        before = text[max(0, index - 2):index]
        if not any(before.endswith(prefix) for prefix in _NEGATED_BY):
            return True
        start = index + 1


def signals(job, profile):
    """一个岗位对偏好画像的字面信号（不含取舍，也不下结论）。"""
    title = str(job.get('title') or '')
    description = str(job.get('description') or '')
    body = ' '.join([title, description]).casefold()
    salary_text = str(job.get('salary') or '')
    salary_min, salary_max = job.get('salary_monthly_min'), job.get('salary_monthly_max')
    if profile['salary_lo'] is None or salary_min is None:
        salary = 'none'
    elif (salary_max or salary_min) < profile['salary_lo']:
        salary = 'low'
    else:
        salary = 'strong' if salary_min >= profile['salary_lo'] * 0.95 else 'ok'
    location = str(job.get('location') or '').casefold()
    hits = sorted({term for term in profile['ascii_terms'] if term in body}
                  | {term for term in profile['content_terms'] if term in body}, key=len, reverse=True)
    term_hits = []
    for hit in hits:
        if not any(hit in kept for kept in term_hits):
            term_hits.append(hit)
        if len(term_hits) >= 5:
            break
    negative_hits = []
    for term in sorted(profile['negatives']):
        for where, text in (('公司名', str(job.get('company') or '')), ('标题', title), ('岗位描述', description)):
            if mentions(term, text):
                negative_hits.append((term, where))
                break
    return dict(salary=salary, salary_text=salary_text, location_hits=sorted(
        term for term in profile['location_terms'] if term in location), term_hits=term_hits,
        negative_hits=negative_hits)


def match_score(signal, profile):
    """Agent 工具 match_jobs 的粗排分与理由（文案是该工具对模型的契约，别改措辞）。"""
    score, reasons = 0.0, []
    if profile['salary_lo'] is not None and signal['salary'] != 'none':
        if signal['salary'] == 'low':
            reasons.append('薪资上限低于偏好下限（仍列出，仅供参考）')
        else:
            score += 2.0 if signal['salary'] == 'strong' else 1.0
            reasons.append('薪资 ' + signal['salary_text'] + ' 与偏好薪资要求相容')
    if signal['location_hits']:
        score += 1.0
        reasons.append('地点命中：' + '、'.join(signal['location_hits'][:3]))
    if signal['term_hits']:
        score += float(len(signal['term_hits']))
        reasons.append('内容命中偏好词元：' + '、'.join(signal['term_hits']))
    return score, reasons


def _age_days(value):
    try:
        moment = datetime.fromisoformat(str(value or ''))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - moment).days)


def assess(job, profile, rule=None, stale_days=None):
    """待决策卡片的三理由（匹配点 / 硬冲突 / 要留意）与排序分。

    rule=(命中, 总数) 是规则版简历词项核对，不给就不计。每一句都只陈述核对过的事实；
    「没有命中」不等于「不合适」，所以匹配点可以为空而不拦着岗位出现。硬冲突只有两种：
    负向偏好被提到、薪资低于期望下限——它们决定排序（沉底），同样不把岗位滤掉。
    """
    signal = signals(job, profile)
    score, _ = match_score(signal, profile)
    matches, blockers, cautions = [], [], []
    floor = profile['salary_lo']
    if floor is not None and signal['salary'] == 'low':
        blockers.append(f"薪资 {signal['salary_text']} 低于期望下限 {floor / 1000:g}k")
    elif floor is not None and signal['salary'] != 'none':
        matches.append(f"薪资 {signal['salary_text']} 与期望 {floor / 1000:g}k 起相容")
    elif floor is not None:
        cautions.append('薪资未披露或无法解析，核对不了期望')
    if signal['location_hits']:
        matches.append('地点命中偏好：' + '、'.join(signal['location_hits'][:3]))
    if signal['term_hits']:
        matches.append('命中偏好：' + '、'.join(signal['term_hits']))
    for term, where in signal['negative_hits']:
        blockers.append(f"{where}里出现「{term}」（你的偏好：{profile['negatives'][term]}）")
    if rule is not None:
        hit, total = rule
        if total > 0:
            matches.append(f'JD 技能词 {total} 个，简历可确认 {hit} 个')
            score += 2.0 * hit / total
        else:
            cautions.append('JD 里没有出现常见技能词，可能不是目标职能')
    if stale_days is not None:
        cautions.append(f'档案 {stale_days} 天未更新')
    return dict(score=round(score, 1), matches=matches, blockers=blockers, cautions=cautions)


def open_conditions(today):
    """「还在待决策队列里」的 SQL 条件与参数——Repository.page 的 decide=open 与 queue 共用这一份。

    完整 JD、从未出过报告、不是重复项，加上用户已经做过决定的排除项（收藏 / 在管线 / 不投 /
    稍后期内）。清空过的状态键整个移除，但也可能有老数据留了空串，所以一律按「空值或空串」判；
    「稍后」缺日期按到期处理（宁可多回来一条，不永久藏起来）。"""
    return (["json_extract(payload,'$.duplicate_of') IS NULL",
             "json_extract(payload,'$.description_status')='complete'",
             'id NOT IN (SELECT DISTINCT job_id FROM reports)',
             "COALESCE(json_extract(payload,'$.starred'),0)=0",
             "COALESCE(json_extract(payload,'$.pipeline_status'),'')=''",
             "COALESCE(json_extract(payload,'$.decide'),'')!='no'",
             "NOT (json_extract(payload,'$.decide')='later' AND COALESCE(json_extract(payload,'$.decide_until'),'')>?)"],
            [today])


def snooze_until(today, days):
    """「稍后」到哪天：业务日 + N 天，到期当天就回队列。"""
    return (datetime.fromisoformat(today) + timedelta(days=days)).date().isoformat()


def queue(repo, sources=None, limit=5, offset=0):
    """待决策队列的一页。整份候选先取出来再在内存里排序——候选是几百条量级，
    粗排要对每条做字面匹配，本来就得逐条过一遍；按来源的计数也从同一份候选出。"""
    from .repository import business_today  # 延后导入：repository 反过来引用本模块
    wanted = tuple(sources) if sources else DECIDE_DEFAULT_SOURCES
    every_source = 'all' in wanted
    conditions, params = open_conditions(business_today())
    with repo.connection() as conn:
        rows = conn.execute('SELECT payload FROM jobs WHERE ' + ' AND '.join(conditions), params).fetchall()
        candidates = [json.loads(row[0]) for row in rows]
        picked = [item for item in candidates if every_source or item.get('source') in wanted]
        # 参考分与简历词项核对走岗位列表的同一份口径（含「名称 + 别名」的主体匹配）。
        repo._attach_decision_info(conn, picked)
    statements = repo.preference_statements()
    profile = preference_profile(statements)
    scored = []
    for item in picked:
        rule = None
        if item.get('rule_terms_total') is not None:
            rule = (item['rule_terms_hit'], item['rule_terms_total'])
        age = _age_days(item.get('updated_at'))
        verdict = assess(item, profile, rule=rule, stale_days=age if age is not None and age >= STALE_AFTER_DAYS else None)
        scored.append((item, verdict))
    # 稳定排序做两次：先按最近更新，再按「硬冲突数、粗排分」——同分同冲突的保持最近的在前。
    scored.sort(key=lambda pair: str(pair[0].get('updated_at') or ''), reverse=True)
    scored.sort(key=lambda pair: (len(pair[1]['blockers']), -pair[1]['score']))
    page = scored[max(0, offset):max(0, offset) + limit]
    return dict(
        items=[{**{key: item.get(key) for key in _CARD_FIELDS}, 'brief': verdict} for item, verdict in page],
        total=len(scored), counts=dict(Counter(str(item.get('source') or '') for item in candidates)),
        sources=list(wanted), snooze_days=DECIDE_SNOOZE_DAYS, preference_count=len(statements),
        resume_saved=bool(str(repo.resume()['text'] or '').strip()),
        ranked_with_hits=sum(1 for _, verdict in scored if verdict['score'] > 0),
    )
