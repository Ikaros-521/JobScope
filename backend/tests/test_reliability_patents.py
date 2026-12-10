# Google Patents 信号源回放（2026-12-09 实测校准配套）：零网络，_fetch 全部打桩。
# 响应结构按真实 XHR 载荷形状构造（output/ 下的校准记录），口径断言写进证据文本。
import sys
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope.reliability import patents

NAME = '杭州海康威视数字技术股份有限公司'
PARENT = '海康威视母公司控股有限公司'
CODE = '91330100MA27X4X4XX'


def expression_of(url):
    """还原双层编码后的检索表达式（url=quote(q=quote(expr)&…)）。"""
    return unquote(unquote(url.split('url=', 1)[1]))


def payload(total):
    """真实 XHR 形状：results.total_num_results + cluster[0].result[].patent 三字段。"""
    return {'results': {'total_num_results': total, 'total_num_pages': (total + 9) // 10 or 1,
                        'cluster': [{'result': [
                            {'patent': {'title': f' 检索装置与方法{i}', 'publication_number': f'CN11107848{i}B',
                                        'filing_date': '2025-01-15'}} for i in range(3)]}]}}


def stub(monkeypatch, responses):
    """responses: 每次调用的返回值或异常；记录 (url, proxy) 供断言。"""
    calls = []

    def fake_fetch(url, proxy):
        calls.append((url, proxy))
        item = responses[len(calls) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    sleeps = []
    monkeypatch.setattr(patents, '_fetch', fake_fetch)
    monkeypatch.setattr(patents.time, 'sleep', lambda seconds: sleeps.append(seconds))
    return calls, sleeps


def test_google_patents_happy_path_two_scopes(monkeypatch):
    calls, sleeps = stub(monkeypatch, [payload(385), payload(39)])
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'completed'
    assert '命中 385 条' in outcome['message'] and '近三年 39 条' in outcome['message']
    assert len(outcome['signals']) == 1
    draft = outcome['signals'][0]
    assert draft['rule'] == 'patent_activity' and draft['dimension'] == 'professional'
    assert draft['value'] == {'total': 385, 'recent_3y': 39}
    assert draft['source_class'] == 'platform'  # 公开检索平台，不是官方登记渠道
    assert draft['url'].startswith('https://patents.google.com/xhr/query')
    assert draft['observed_at']  # 计数的观察日期（今天），证据红线：出处+时间
    # 口径边界必须写进证据正文：专利族口径、精确文本匹配、接口类型分项不可用。
    text = draft['text']
    assert '专利族口径' in text and 'country=CN' in text and '同族去重' in text
    assert 'CN111078480B' in text and '2025-01-15 申请' in text
    # 第二次请求带近三年过滤、且与首请求之间有固定停手。
    assert len(calls) == 2 and 'after%3Dfiling%3A' in calls[1][0]
    assert calls[0][1] == calls[1][1]  # 两口径用同一访问通道
    assert sleeps == [patents.REQUEST_GAP]


def test_google_patents_zero_hits_produce_no_signal(monkeypatch):
    calls, _ = stub(monkeypatch, [payload(0)])
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'completed' and outcome['signals'] == []
    assert '命中 0 条' in outcome['message'] and '不构成正面或负面结论' in outcome['message']
    assert len(calls) == 1  # 零命中短路，不再发近三年请求


def test_google_patents_recent_failure_degrades_to_scale_only(monkeypatch):
    stub(monkeypatch, [payload(385), ConnectionError('proxy reset')])
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'partial'
    draft = outcome['signals'][0]
    assert draft['value'] == {'total': 385}  # 没有 recent_3y 键：取不到 ≠ 0
    assert '近三年口径未取到' in outcome['message'] and '全量口径' in outcome['message']


def test_google_patents_reports_proxy_guidance_when_unreachable(monkeypatch):
    # 不做直连尝试（DNS 黑洞可无限挂死请求线程，见模块注释）：代理失败就如实报指引。
    calls, _ = stub(monkeypatch, [ConnectionError('refused')])
    monkeypatch.delenv(patents.PROXY_ENV, raising=False)
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'failed' and not outcome['signals']
    assert '无法访问' in outcome['message'] and patents.DEFAULT_PROXY in outcome['message']
    assert patents.PROXY_ENV in outcome['message'] and len(calls) == 1


def test_google_patents_env_proxy_takes_priority(monkeypatch):
    calls, _ = stub(monkeypatch, [payload(385), payload(39)])
    monkeypatch.setenv(patents.PROXY_ENV, 'http://127.0.0.1:7899')
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'completed'
    assert [proxy for _, proxy in calls] == ['http://127.0.0.1:7899', 'http://127.0.0.1:7899']
    assert '代理 http://127.0.0.1:7899' in outcome['signals'][0]['text']


def test_google_patents_invalid_payload_fails_honestly(monkeypatch):
    stub(monkeypatch, [{'results': {'total_num_results': None}}])
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'failed' and '结构异常' in outcome['message']


def test_google_patents_rate_limit_reports_throttle_guidance(monkeypatch):
    # 2026-12-09 实测触发过 Google 503 限流页：文案要指路「换出口/稍后再试」，
    # 不能误导用户去修代理。
    class Throttled(Exception):
        class response:
            status_code = 503

    stub(monkeypatch, [Throttled('sorry')])
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'failed' and not outcome['signals']
    assert '限流' in outcome['message'] and '代理出口' in outcome['message']


# ── 专利多主体（2026-12-10）：分公司专利常登记在母公司等关联主体名下 ────────────────

def entity(code=CODE, applicants=()):
    return dict(id='CO-x', name=NAME, credit_code=code, aliases=[],
                patent_applicants=list(applicants))


def test_google_patents_confirmed_applicants_search_as_or_union(monkeypatch):
    """登记名 + 已确认关联申请人：一条 OR 并集查询，两口径都带同一申请人集。"""
    calls, _ = stub(monkeypatch, [payload(7), payload(2)])
    outcome = patents.collect(entity(applicants=[PARENT]))
    assert outcome['status'] == 'completed'
    assert '命中 7 条' in outcome['message'] and '近三年 2 条' in outcome['message']
    assert len(calls) == 2
    for url, _proxy in calls:
        expr = expression_of(url)
        assert f'assignee:"{NAME}"' in expr and f'assignee:"{PARENT}"' in expr
        assert ' OR ' in expr
    assert 'after=filing:' in expression_of(calls[1][0])  # 近三年口径仍带申请日过滤
    text = outcome['signals'][0]['text']
    assert 'OR 并集' in text and '不会因母子主体同挂一件专利而重复计数' in text
    assert f'「{PARENT}」' in text  # 申请人集写进证据正文


def test_google_patents_confirmed_zero_is_a_true_zero(monkeypatch):
    """已确认主体按登记名精确匹配 0：真 0 文案 + 指路关联申请人确认，不落信号。"""
    calls, _ = stub(monkeypatch, [payload(0)])
    outcome = patents.collect(entity())
    assert outcome['status'] == 'completed' and outcome['signals'] == []
    assert '真 0' in outcome['message'] and '简称偏差' in outcome['message']
    assert 'patent-applicants' in outcome['message']
    assert len(calls) == 1  # 零命中短路


def test_google_patents_confirmed_zero_with_related_applicants_lists_them(monkeypatch):
    calls, _ = stub(monkeypatch, [payload(0)])
    outcome = patents.collect(entity(applicants=[PARENT]))
    assert outcome['status'] == 'completed' and outcome['signals'] == []
    assert PARENT in outcome['message'] and '已确认关联申请人' in outcome['message']


def test_google_patents_unconfirmed_keeps_neutral_zero_wording(monkeypatch):
    """未确认主体（旧形态字符串或裸名实体）：中性 0 命中文案不变。"""
    calls, _ = stub(monkeypatch, [payload(0)])
    outcome = patents.collect(NAME)
    assert outcome['status'] == 'completed'
    assert '命中 0 条' in outcome['message'] and '不构成正面或负面结论' in outcome['message']
    assert len(calls) == 1


def test_google_patents_bare_entity_without_code_is_not_confirmed(monkeypatch):
    """岗位侧短名解析出的裸名实体（无码）：走中性文案，申请人集只有登记名。"""
    calls, _ = stub(monkeypatch, [payload(0)])
    outcome = patents.collect(dict(id='CO-y', name=NAME, credit_code='', aliases=[]))
    assert '不构成正面或负面结论' in outcome['message']
    assert ' OR ' not in expression_of(calls[0][0])
