"""公司主体归并：规则分层建议 + LLM 提示 + 人工确认（自动合并数为 0）。

设计前提是 reliability 的老红线「错合并比漏合并更糟」，但纯靠精确名归并（`resolve_company`
只认信用代码强键或规范化名）让全称/简称/带城市前缀的写法各占一个实体、数据无法复用。
这里把「错合并可逆」做进来（`Repository.split_alias`），并按三层分工放宽：

- 规则（`classify`）：把实体两两比对分成三档——「规则确信」（同名重复登记 / 登记过的别名 / 同信用
  代码 / 只差组织形式后缀 / 括号地名前移）可一键全收；「需要你判断」（字号相同、开头、包含关系，
  且双方都有岗位）逐对过目；其余按原因排除（匿名写法 / 分公司 / 同名不同城 / 信用代码不同 /
  一侧没有岗位），只报数量不打扰。规则只回答「值不值得看、有多确定」，不替人拍板；
- LLM（`adjudicate`）：只对「需要你判断」那层判 same / subsidiary / unrelated / unsure，作为提示
  写进建议理由；子公司、关联公司、同集团不同法人一律隔离。判得再高置信也不自动合并；
- 人工：一键全收（仅规则确信层）、逐对接受、手动合并、把别名拆分，是最终事实源；dismissed 的
  候选下一轮不再重提。

2026-11 起的旧实现是「LLM 判 same 且置信 ≥0.8 自动合并」。改成不自动合并的原因（2026-12-11
批次 6，方案 §8）：生产库 622 个实体两两比对出的 132 对候选里，同名不同城、分公司、匿名写法
（「某大型互联网公司」）占了一多半，模型对「同字号不同法人」的判断并不可靠，而错合并近乎不可逆
（信号与报告不回迁）。城市只在排除项里出现（同名不同城不出建议），不作为「同一家」的依据。

合并方向（谁是主名，`merge_order`）：已绑信用代码的一方优先——代码才是身份，并进裸名会把用户
确认过的主体丢掉；都没绑码再按岗位数取多者。人工路径由用户在界面上选。
"""
import json
import logging
import re
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .connectors import CITY_CODES
from .repository import Repository

logger = logging.getLogger(__name__)

# 公司组织形式后缀（循环剥：`（集团）有限公司` 这类叠加写法）。剥完剩下的才是「字号」。
LEGAL_SUFFIX = re.compile(r'(股份有限公司|有限责任公司|有限公司|集团有限公司|责任公司|（集团）|\(集团\)|集团)$')
# 城市前缀只认词典里的市名（排除「全国」）：`北京字节跳动科技有限公司` → `字节跳动科技`。
# 括号内城市（`阿里巴巴(中国)`）不剥——那是主体自己的行政区划后缀，剥了会把不同法人拉平。
CITY_PREFIXES = sorted((name for name in CITY_CODES if name != '全国'), key=len, reverse=True)
# 括号地名（normalise 后是半角括号）：`万宝盛华信息科技(上海)有限公司`。只在「括号地名前移后
# 与另一方逐字相同」时算形式差异，不拿它做别的推断。
_BRACKET = re.compile(r'^(.+?)\((.+?)\)(.*)$')
# 「需要你判断」层的两条字号关系门槛：开头关系 ≥2 字（「捷配」是「捷配智能科技」的开头），
# 包含关系 ≥3 字（字号不足 3 个字时包含关系太弱，如「阿里」）。
MIN_PREFIX_CORE = 2
MIN_SUBSTRING_CORE = 3
TIERS = ('confident', 'review')
# 排除项（只统计名字本来就像的对）：键进汇总，值是界面文案。
EXCLUDED = (('placeholder', '匿名写法'), ('branch', '分公司'), ('code', '信用代码不同'),
            ('city', '同名不同城'), ('nojobs', '一侧没有岗位'))


def _core_name(name):
    """规则匹配用的核心名：剥组织形式后缀（循环，覆盖「（集团）有限公司」叠加写法）。
    只用于产候选，实体身份仍是 normalise_name。"""
    text = Repository.normalise_name(name)
    while True:
        stripped = LEGAL_SUFFIX.sub('', text)
        if stripped == text or not stripped:
            return stripped if stripped else text
        text = stripped


def _strip_city(text):
    for city in CITY_PREFIXES:
        if text.startswith(city) and len(text) > len(city):
            return text[len(city):]
    return text


def _city_of(name):
    """实体名自带的行政区划城市前缀（如「北京字节跳动」的「北京」）。解析不出返回 ''。"""
    for city in CITY_PREFIXES:
        if name.startswith(city) and len(name) > len(city):
            return city
    return ''


def _facts(item):
    """一个实体在规则比对里的画像。键名与 `list_merge_entities` 的摘要保持一致（credit_code /
    jobs_count），`merge_order` 对两种输入都适用。relocated 是括号地名前移后的核心名
    （`万宝盛华信息科技(上海)` → `上海万宝盛华信息科技`），每个实体只算一次。"""
    name = Repository.normalise_name(item['name'])
    core = _core_name(name)
    match = _BRACKET.match(core)
    relocated = match.group(2) + match.group(1) + match.group(3) if match and match.group(2) in CITY_PREFIXES else ''
    return dict(id=item['id'], name=name, credit_code=str(item.get('credit_code') or '').strip().upper(),
                aliases={Repository.normalise_name(alias) for alias in item.get('aliases') or []},
                jobs_count=item.get('jobs_count', 0), core=core, city=_city_of(core), stem=_strip_city(core),
                relocated=relocated, region=match.group(2) if relocated else '')


def _relation(left, right):
    """两个名字「像」在哪：返回 (规则, 说明)；不像返回 ('', '')。

    只看写法。唯一的例外是 2 字字号的开头关系：它最弱（「阿里」「华为」），两个名字对「带不带
    城市前缀」说法不一致时（「凯捷」×「青岛凯捷重工机械」）多半是同字号的另一家公司，不提——
    城市在这里只用来拦，不用来认。
    """
    if left['core'] == right['core']:
        return 'suffix', '只差组织形式后缀'
    for one, other in ((left, right), (right, left)):
        if one['relocated'] and one['relocated'] == other['core']:
            return 'bracket', f'括号地名前移（{one["region"]}）'
    short, long = (left, right) if len(left['stem']) <= len(right['stem']) else (right, left)
    if short['stem'] == long['stem']:
        return 'city-form', '字号相同，只有一边带城市前缀'
    if long['stem'].startswith(short['stem']) and len(short['stem']) >= MIN_PREFIX_CORE \
            and (len(short['stem']) >= MIN_SUBSTRING_CORE or bool(left['city']) == bool(right['city'])):
        return 'prefix', f'「{short["stem"]}」是「{long["stem"]}」的开头'
    if short['stem'] in long['stem'] and len(short['stem']) >= MIN_SUBSTRING_CORE:
        return 'contain', f'「{short["stem"]}」包含在「{long["stem"]}」里'
    return '', ''


def classify_pair(left, right):
    """两个实体该不该提建议、提给谁看。返回 dict(tier, rule, note, why)。

    tier：confident=规则确信 / review=需要你判断 / None=不出建议（why 是排除原因，'' 表示名字
    本来就不像、不算排除）。先判身份事实——同名两行、同信用代码、登记过的别名——它们不受下面的
    排除项影响（分公司也可以有确认过的身份）；再判名字相似度。城市只在排除项里出现。
    """
    distinct = bool(left['credit_code'] and right['credit_code'] and left['credit_code'] != right['credit_code'])
    if not distinct:
        if left['name'] == right['name']:
            # 同名两行 = 主体确认前的裸名行 + 确认后按信用代码落的行（confirm_identity 存量不删）。
            return dict(tier='confident', rule='same-name', note='同名重复登记（主体确认前后的两行）', why='')
        if left['credit_code'] and right['credit_code']:
            return dict(tier='confident', rule='code', note='统一社会信用代码相同', why='')
        if left['name'] in right['aliases'] or right['name'] in left['aliases']:
            return dict(tier='confident', rule='alias', note='一方是另一方登记过的别名', why='')
    rule, note = _relation(left, right)
    if not rule:
        return dict(tier=None, rule='', note='', why='')
    if distinct:
        return dict(tier=None, rule='', note='', why='code')  # 码互斥（2026-12-04）：不同法人，名字再像也不提
    if '某' in left['name'] or '某' in right['name']:
        return dict(tier=None, rule='', note='', why='placeholder')  # 岗位匿名写法，不是可归一的主体
    if '分公司' in left['core'] or '分公司' in right['core']:
        return dict(tier=None, rule='', note='', why='branch')  # 分公司是独立登记的主体，数据必须隔离
    if left['city'] and right['city'] and left['city'] != right['city']:
        # 城市冲突（2026-12-04）：同名同字号跨城市注册是常态——只用来排除，不用来认定同一家。
        return dict(tier=None, rule='', note='', why='city')
    if rule in ('suffix', 'bracket'):
        return dict(tier='confident', rule=rule, note=note, why='')
    if not (left['jobs_count'] and right['jobs_count']):
        # 只有一侧有岗位的相似对，几乎都是企业名录里的各地同名公司（生产实测 40 多对全是），
        # 并进去只会把别人的资料混进来。想并的走手动合并。
        return dict(tier=None, rule='', note='', why='nojobs')
    return dict(tier='review', rule=rule, note=note, why='')


def classify(entities):
    """对实体列表两两比对。返回 dict(confident=[...], review=[...], excluded={原因: 对数}, scanned=N)。

    每条候选是 {a, b, a_jobs, b_jobs, rule, note, tier}。排除数只统计「名字本来就像」的对，
    不像的对不计数（否则 622 个实体两两 19 万对全是排除）。按名字去重：同名双行存在时，
    「X 的另一行 × Y」会比对两次，但它们是同一对建议。
    """
    items = [_facts(item) for item in entities]
    found: dict[str, list] = {tier: [] for tier in TIERS}
    excluded: dict[str, int] = {}
    seen: set[tuple[str, str]] = set()
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            left, right = items[i], items[j]
            key = (min(left['name'], right['name']), max(left['name'], right['name']))
            if key in seen:
                continue
            verdict = classify_pair(left, right)
            if verdict['tier'] or verdict['why']:
                seen.add(key)
            if verdict['tier']:
                found[verdict['tier']].append(dict(a=left['name'], b=right['name'], a_jobs=left['jobs_count'],
                                                    b_jobs=right['jobs_count'], rule=verdict['rule'],
                                                    note=verdict['note'], tier=verdict['tier']))
            elif verdict['why']:
                excluded[verdict['why']] = excluded.get(verdict['why'], 0) + 1
    return dict(confident=found['confident'], review=found['review'], excluded=excluded, scanned=len(entities))


def candidates(entities):
    """规则会提建议的全部候选对（规则确信 + 需要你判断），每条带 tier。排除的对不在这里。"""
    result = classify(entities)
    return [*result['confident'], *result['review']]


def excluded_note(excluded):
    """排除汇总的一行文案：`分公司 34 对、同名不同城 28 对`；没有排除返回 ''。"""
    parts = [f'{label} {excluded[key]} 对' for key, label in EXCLUDED if excluded.get(key)]
    return '、'.join(parts)


def merge_order(a, b, choice='auto'):
    """谁做主名：返回 (primary, secondary)。

    合并只保留主名那一行，被并方的信用代码随之丢弃——所以只有一方绑了码时必须是它做主名，
    'a'/'b' 的显式指定也改不了（面板的对调按钮同样禁用）：代码才是身份，并进裸名等于把用户
    确认过的主体丢掉。都没绑码时尊重显式指定，否则按岗位数取多者（并列取 a）。"""
    if bool(a.get('credit_code')) != bool(b.get('credit_code')):
        return (a, b) if a.get('credit_code') else (b, a)
    if choice == 'a':
        return a, b
    if choice == 'b':
        return b, a
    return (a, b) if a.get('jobs_count', 0) >= b.get('jobs_count', 0) else (b, a)


def _index(entities):
    """实体按名字建索引，返回 (find, same_name)。实体摘要与 `_facts` 画像都能用（键名一致）。

    find(name)：精确同名优先——多行同名时已绑信用代码的那行排前（代码才是身份，面板显示的默认
    方向要与真正执行时一致）；没有任何实体叫这个名字时才按别名找：一方被并走后它的名字成了
    别名，能并进去的本来就是同一家。找不到给 None。
    same_name(name)：叫这个名字的全部实体行（同名双行 = 主体确认前后的两行）。"""
    rows: dict[str, list] = {}
    for item in sorted(entities, key=lambda entry: not entry.get('credit_code')):
        rows.setdefault(Repository.normalise_name(item['name']), []).append(item)
    by_alias: dict[str, dict] = {}
    for item in entities:
        for alias in item.get('aliases') or ():
            by_alias.setdefault(Repository.normalise_name(alias), item)

    def find(name):
        cleaned = Repository.normalise_name(name)
        return rows[cleaned][0] if rows.get(cleaned) else by_alias.get(cleaned)

    return find, lambda name: rows.get(Repository.normalise_name(name), [])


def find_entity(entities, name):
    """在实体摘要列表（`list_merge_entities()`）里按名字找实体，口径见 `_index`；找不到返回 None。"""
    return _index(entities)[0](name)


def annotate(proposals, entities):
    """给每条建议补上它当前的档位（tier / rule / note / primary），归并面板据此分栏与定默认方向。

    建议落库时只存了双方名字；这里按当前实体重新判一遍——实体被并走、别名变化后面板看到的
    仍是现状。判不出来的（一方已不在、或双方已是同一实体）tier 为空，面板归到「需要你判断」兜底。
    """
    find, same_name = _index([_facts(item) for item in entities])
    result = []
    for proposal in proposals:
        entry = dict(proposal, tier='', rule='', note='', primary='a')
        if proposal['status'] == 'pending':
            rows = same_name(proposal['company_a']) if proposal['company_a'] == proposal['company_b'] else []
            if len(rows) == 2:
                left, right = rows
            else:
                left, right = find(proposal['company_a']), find(proposal['company_b'])
            if left is not None and right is not None and left is not right:
                verdict = classify_pair(left, right)
                entry.update(tier=verdict['tier'] or '', rule=verdict['rule'], note=verdict['note'])
                entry['primary'] = 'a' if merge_order(left, right)[0] is left else 'b'
        result.append(entry)
    return result


SYSTEM = """你是公司主体归并判定器。输入是一批公司名对（含各自的已存岗位数），逐一判断两个名字是否指向同一个招聘主体（同一家公司）。

判定类别（verdict，四选一）：
- same：同一法人/同一招聘主体的不同写法——全称与简称、多字少字、括号地名差异、明显笔误。
- subsidiary：母子公司、总分公司、关联公司、同集团旗下不同法人——这些的数据必须隔离，绝不能并。
- unrelated：不同主体。
- unsure：仅凭名称判断不了。

城市硬规则（最高优先级，先于下面的通用判断）：两个名字都解析出了城市前缀且城市不同（如「深圳XX科技」与「武汉XX科技」），判 unrelated 且置信度不低于 0.9——同名同字号跨城市注册是常态，城市不同就不是同一法人；只有一边解析出城市时，城市缺失不构成判 same 的依据。

只依据名称本身的写法判断，不要用常识脑补从属关系；需要猜测名称背后的股权/从属关系时，判 subsidiary 或 unsure 且置信度不要超过 0.5。置信度 confidence 取 0~1：名称差异只是「形式写法不同」（后缀、缩写）且城市规则不触发时接近 1。

只输出 JSON，不要任何其他内容，格式：
{"verdicts":[{"index":0,"verdict":"same","confidence":0.95,"reason":"一句中文依据"}]}
index 是输入 pairs 数组的下标，每个下标恰好一条。"""


class _Verdict(BaseModel):
    model_config = ConfigDict(extra='forbid')
    index: int = Field(ge=0)
    verdict: Literal['same', 'subsidiary', 'unrelated', 'unsure']
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = Field(default='', max_length=500)


class _Verdicts(BaseModel):
    model_config = ConfigDict(extra='forbid')
    verdicts: list[_Verdict] = Field(min_length=1, max_length=200)


def _parse_verdicts(content, pair_count):
    """与 reliability/extract.py 同型的三段解析：剥围栏 → 整段 JSON → 抓首尾大括号；再后校验下标。"""
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', str(content or '').strip())
    bracket = re.search(r'\{.*\}', text, re.S)
    for candidate in [text] + ([bracket[0]] if bracket else []):
        try:
            parsed = _Verdicts.model_validate(json.loads(candidate))
        except (ValidationError, ValueError, TypeError):
            continue
        result = {}
        for item in parsed.verdicts:
            if item.index < pair_count and item.index not in result:
                result[item.index] = item
        return result if result else None
    return None


def adjudicate(pairs):
    """LLM 判定候选对。返回 (verdicts_by_index, message)：模型未配置或调用失败时 verdicts 为 None，
    调用方把候选全部转入待审而不是中断扫描——规则候选本身不依赖模型。"""
    from .settings import get_purpose_config, purpose_configured
    if not purpose_configured('extraction'):
        return None, '未配置抽取模型，候选全部转入待审（判定来源：规则）'
    payload = json.dumps([dict(a=p['a'], b=p['b'], a_jobs=p['a_jobs'], b_jobs=p['b_jobs']) for p in pairs],
                         ensure_ascii=False)
    from .model_transport import complete
    try:
        content, _usage = complete(get_purpose_config('extraction'), SYSTEM, payload,
                                   temperature=0, max_tokens=2000, timeout=60)
    except (ValueError, httpx.HTTPError) as exc:
        return None, f'模型调用失败（{exc}），候选全部转入待审（判定来源：规则）'
    verdicts = _parse_verdicts(content, len(pairs))
    if verdicts is None:
        return None, '模型未返回可解析的判定结构，候选全部转入待审（判定来源：规则）'
    return verdicts, ''


def scan(repo, task=None):
    """归并扫描全流程：规则分层 → 「需要你判断」层过一遍 LLM 提示 → 全部落待审。不自动合并。

    task 是可选的任务记录（repo.create_task 产物），扫描结束由调用方或这里更新；
    返回汇总 dict 供 task message 与前端 toast 共用同一份文案。自动合并数为 0（模块 docstring）：
    规则确信层要用户点「一键全收」，其余逐对确认。
    """
    entities = repo.list_merge_entities()
    result = classify(entities)
    confident, review = result['confident'], result['review']
    excluded = result['excluded']
    tail = f'已按规则排除 {sum(excluded.values())} 对（{note}）。' if (note := excluded_note(excluded)) else ''
    if not confident and not review:
        return dict(entities=len(entities), candidates=0, confident=0, review=0, proposed=0, excluded=excluded,
                    message=f'扫过 {len(entities)} 个主体，没有发现疑似同一主体的写法对。{tail}')
    # 模型只看「需要你判断」那层：规则确信层不需要它，排除层不该让它复活。
    verdicts, fallback = adjudicate(review) if review else (None, '')
    proposed = []
    for pair in confident:
        if repo.add_merge_proposal(pair['a'], pair['b'], f"rule:{pair['rule']} {pair['note']}",
                                   allow_same_name=pair['rule'] == 'same-name'):
            proposed.append(f"「{pair['a']}」的两行同名实体" if pair['rule'] == 'same-name'
                            else f"{pair['a']} × {pair['b']}")
    for index, pair in enumerate(review):
        verdict = (verdicts or {}).get(index)
        hint = f" llm:{verdict.verdict}({verdict.confidence}) {verdict.reason}" if verdict is not None else ''
        if repo.add_merge_proposal(pair['a'], pair['b'], f"rule:{pair['rule']} {pair['note']}{hint}"):
            proposed.append(f"{pair['a']} × {pair['b']}")
    head = fallback + '；' if fallback else ''
    message = (f"{head}扫过 {len(entities)} 个主体：规则确信 {len(confident)} 对（可一键全收）、"
               f"需要你判断 {len(review)} 对，本次新增待审 {len(proposed)} 对，未自动合并任何一对。{tail}")
    logger.info('主体归并扫描：%s', message)
    return dict(entities=len(entities), candidates=len(confident) + len(review), confident=len(confident),
                review=len(review), proposed=len(proposed), excluded=excluded, message=message)
