"""社交舆情信号源的机制测试：评价原文进证据、计数走本地统计、不直接产信号。

回放桩与 test_reliability_collectors 同款（FakeFlowTab / FakeBrowser），无网络、无 Chrome。
选择器未经真实页面校准（needs_verification），这里钉的是流转契约而非页面版式：
卡片 → 评价行（review 标记）→ web_review 证据；登录墙顶前台；零条目报 partial 留快照。
"""
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope.reliability import collectors, local, rubric
from jobscope.reliability.social import CARDS_JS, _name_in, _norm, _review_row
from jobscope.repository import Repository

NAME = '甲公司'
PAD = '<!-- ' + 'x' * 3000 + ' -->'
RESULTS_HTML = '<div>搜索结果列表</div>' + PAD
LOGIN_HTML = '<div>请登录后查看</div>' + PAD


class SocialTab:
    """按脚本内容分发 run_js 结果：卡片抽取 JS 回放 cards，滚动/其他脚本返回 None。

    page 回放职友集公司主页深读 JS（按 document.body.innerText 分发）；detail_html 在
    导航到公司页（/company/）时切换正文，用于回放深读页撞验证码一类的风控态。"""

    def __init__(self, cards, html=RESULTS_HTML, url='https://www.jobui.com/search?keyword=%E7%94%B2',
                 page=None, detail_html=None):
        self.cards = cards
        self._html = html
        self.current = url
        self.visited = []
        self.closed = False
        self.activated = 0
        self.page = page
        self.detail_html = detail_html
        # DrissionPage 的前台顶起是 tab.set.activate()，桩对齐真实调用形态。
        self.set = SimpleNamespace(activate=lambda: setattr(self, 'activated', self.activated + 1))

    def get(self, url, timeout=None):
        self.visited.append(url)
        self.current = url
        if '/company/' in url and self.detail_html is not None:
            self._html = self.detail_html

    @property
    def url(self):
        return self.current

    @property
    def html(self):
        return self._html

    def run_js(self, script, *args):
        if isinstance(script, str) and 'document.body.innerText' in script:
            return self.page
        if isinstance(script, str) and script.startswith('return'):
            return self.cards
        return None

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.started = []

    def status(self, data_dir=None):
        return {'installed': True, 'running': True, 'message': '会话可连接。'}

    def start(self, data_dir=None, source='boss'):
        self.started.append(source)
        return {'installed': True, 'running': True, 'message': '已启动。'}

    @contextmanager
    def session_lock(self, data_dir=None):
        yield True

    def _connection(self, data_dir=None):
        return 9333


def card(title, text, href='https://www.jobui.com/company/12345/'):
    return dict(href=href, title=title, text=text)


GOOD_TEXT = f'{NAME} 网友评论：办公环境一般，加班有加班费，管理比较扁平。' + '同事关系融洽。' * 8


def quiet_sleep(monkeypatch):
    monkeypatch.setattr('jobscope.reliability.collectors._sleep', lambda seconds: None)


def drive(monkeypatch, tab):
    """把 collectors.collect 的浏览器接线全部换成回放桩。"""
    browser = FakeBrowser()
    monkeypatch.setattr(collectors, '_open_tab', lambda browser_module, data_dir: tab)
    quiet_sleep(monkeypatch)
    return browser


# ── 名录/讨论检索流（看准/职友集/知乎/小红书/脉脉共用工厂）──────────────────────

def test_search_cards_flow_returns_review_rows_not_signals(monkeypatch):
    tab = SocialTab([card(f'{NAME}怎么样', GOOD_TEXT)])
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed', outcome['message']
    [row] = outcome['signals']
    assert row['review'] is True and row['rule'] == '' and row['source'] == 'jobui_web'
    # 口径纪律：检索词写进正文，读的人看得出这是关键词检索的材料。
    assert '职友集' in row['text'] and NAME in row['text']
    assert tab.closed is True  # 干净收尾关页


def test_zhihu_flow_appends_the_reputation_query(monkeypatch):
    tab = SocialTab([card(f'在{NAME}工作是什么体验？', GOOD_TEXT)])
    browser = drive(monkeypatch, tab)
    collectors.collect('zhihu_web', NAME, browser_module=browser, data_dir=None)
    # 检索词进 URL 前被百分号编码，按编码后的「怎么样」比对。
    assert any(quote('怎么样') in url for url in tab.visited)


def test_cards_without_the_company_name_are_dropped(monkeypatch):
    cards = [card('乙公司点评', GOOD_TEXT.replace(NAME, '乙公司'), 'https://www.jobui.com/company/9/'),
             card(f'{NAME}点评', GOOD_TEXT)]
    tab = SocialTab(cards)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed'
    [row] = outcome['signals']
    assert NAME in row['title'] or NAME in row['text']


def test_jobui_deep_reads_first_matched_company_page(monkeypatch):
    """职友集深读（2026-12-11，用户反馈「搜到了但不点进具体公司」）：收完检索卡后进
    第一家命中的公司主页再收一条整页材料，插在结果首位；检索卡原样保留。"""
    page = dict(title=f'{NAME}怎么样「{NAME}」- 职友集',
                text='公司概况：性质 民营公司，规模 1000人以上，行业 互联网。'
                     + '工资分布与研发需求摘要。' * 60)
    tab = SocialTab([card(f'{NAME}点评', GOOD_TEXT)], page=page)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed', outcome['message']
    # 深读目标是第一家命中卡片的公司页 URL。
    assert tab.visited[-1].startswith('https://www.jobui.com/company/')
    deep, *rest = outcome['signals']
    assert '公司主页深读' in deep['text'] and deep['url'].startswith('https://www.jobui.com/company/')
    assert '深读首家命中公司主页' in outcome['message']
    assert len(rest) == 1  # 检索卡材料不丢


def test_jobui_deep_read_blocked_keeps_card_rows(monkeypatch):
    """深读页撞风控不整源失败：检索卡已到手照常返回，页面被闸门顶到前台交人工。"""
    tab = SocialTab([card(f'{NAME}点评', GOOD_TEXT)],
                    detail_html='<div>请完成安全验证：拖动滑块通过验证码</div>' + PAD)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed', outcome['message']
    [row] = outcome['signals']
    assert '公司主页深读' not in row['text']  # 只有检索卡
    assert '深读遇验证' in outcome['message']
    assert tab.activated == 1  # 闸门把深读页顶到了前台


def test_rows_are_capped_at_ten_per_run(monkeypatch):
    cards = [card(f'{NAME}评价第{i}条', GOOD_TEXT) for i in range(13)]
    tab = SocialTab(cards)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('kanzhun_web', NAME, browser_module=browser, data_dir=None)
    assert len(outcome['signals']) == 10


def test_login_wall_fronts_the_tab_and_reports_needs_login(monkeypatch):
    tab = SocialTab([], html=LOGIN_HTML)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('xiaohongshu_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'needs_login'
    assert tab.closed is False and tab.activated >= 1  # 页面顶到前台留给用户


def test_zero_rows_report_partial_and_keep_a_snapshot(monkeypatch, tmp_path):
    tab = SocialTab([])
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('maimai_web', NAME, browser_module=browser, data_dir=tmp_path)
    assert outcome['status'] == 'partial' and '校准' in outcome['message']
    assert (tmp_path / 'debug' / 'maimai_web-last.html').is_file()
    assert tab.closed is False  # 校准场景留页给人工比对


# ── 抖音流（瀑布流解析复用面经通道）────────────────────────────────────────────

def douyin_cards(count=3, keyword=NAME):
    return [dict(aweme_id=str(i), title=f'在{keyword}上班的第{i}天', author=f'员工{i}',
                 digg='1013', label='12:30', href=f'https://www.douyin.com/video/{i}')
            for i in range(1, count + 1)]


def test_douyin_flow_collects_waterfall_cards(monkeypatch):
    tab = SocialTab(douyin_cards())
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('douyin_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed'
    rows = outcome['signals']
    assert len(rows) == 3 and all(row['review'] and row['source'] == 'douyin_web' for row in rows)
    assert '点赞 1013' in rows[0]['text'] and '卡片可见信息' in rows[0]['text']


def test_douyin_zero_cards_means_login(monkeypatch):
    tab = SocialTab([])
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('douyin_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'needs_login' and tab.activated >= 1


def test_douyin_cards_without_the_name_count_as_uncalibrated(monkeypatch, tmp_path):
    tab = SocialTab(douyin_cards(keyword='别的公司'))
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('douyin_web', NAME, browser_module=browser, data_dir=tmp_path)
    assert outcome['status'] == 'partial' and '校准' in outcome['message']


# ── 高德流（POI 口径声明）──────────────────────────────────────────────────────

def test_amap_flow_notes_the_poi_scope_in_the_body(monkeypatch):
    cards = [dict(href='https://www.amap.com/search', title=NAME, text=f'{NAME}\n4.5分\n评论 23\n环境不错')]
    tab = SocialTab(cards)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('amap_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed'
    [row] = outcome['signals']
    assert '不是员工评价' in row['text']


def test_amap_poi_panel_without_rating_is_completed_zero(monkeypatch):
    """名称+地址的 POI 面板是地点身份不是评价：无评分内容＝该地点无评价（completed 零条目），
    不算解析失败也不落任何材料——多数纯办公场所即此形态（2026-12-10 实测校准）。"""
    cards = [dict(href='https://www.amap.com/search', title=NAME,
                  text=f'{NAME}公司\n北三环西路27号方恒时尚中心c座1层')]
    tab = SocialTab(cards)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('amap_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed' and outcome['signals'] == []
    assert '未见评分/评论条目' in outcome['message']


def test_maimai_text_block_cards_become_review_rows(monkeypatch):
    """脉脉职言是无逐条链接的文本块流（作者·身份+正文+互动数），同走 review 行落证据。"""
    cards = [dict(href='https://maimai.cn/web/search_center', title='李西塔· 字节跳动工程师',
                  text=f'李西塔· 字节跳动工程师\n\n请问{NAME}深圳的部门怎么样啊？\n\n3 赞 2 评论')]
    tab = SocialTab(cards)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('maimai_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed'
    [row] = outcome['signals']
    assert row['review'] is True and '脉脉职言' in row['text'] and '3 赞 2 评论' in row['text']


# ── 落库链路：collect_source 把评价行存成 web_review 证据，不产信号 ────────────

def wire_real_browser_module(monkeypatch, tab):
    """collect_source 内部 importlib 引真 browser 模块：桩掉它的接线函数即可全程回放。"""
    from jobscope import browser as real_browser
    monkeypatch.setattr(real_browser, 'status', lambda data_dir=None: {'installed': True, 'running': True,
                                                                      'message': '会话可连接。'})
    monkeypatch.setattr(real_browser, '_connection', lambda data_dir=None: 9333)
    monkeypatch.setattr(real_browser, 'start', lambda data_dir=None, source='boss': {'message': '已启动。'})

    @contextmanager
    def lock(data_dir=None):
        yield True
    monkeypatch.setattr(real_browser, 'session_lock', lock)
    monkeypatch.setattr(collectors, '_open_tab', lambda browser_module, data_dir: tab)
    quiet_sleep(monkeypatch)


def test_collect_source_persists_web_review_evidence_without_signals(monkeypatch, tmp_path):
    tab = SocialTab([card(f'{NAME}点评', GOOD_TEXT), card(f'{NAME}吐槽', GOOD_TEXT)])
    wire_real_browser_module(monkeypatch, tab)
    repo = Repository(tmp_path)
    from jobscope.reliability.collection import collect_source
    outcome = collect_source(repo, tmp_path, NAME, 'jobui_web')
    assert outcome['status'] == 'completed', outcome['message']
    assert outcome['task']['count'] == 2  # 计数 = 落库的评价证据条数
    saved = repo.evidence(company=NAME)
    assert len(saved) == 2 and all(item['kind'] == 'web_review' for item in saved)
    assert all(item['source'] == 'jobui_web' for item in saved)
    # 没有任何信号落库：评价原文不经计数/提炼不许变成数字。
    identity = repo.resolve_company(NAME)
    assert repo.signals(identity['id']) == []


def test_collect_source_is_idempotent_for_the_same_page(monkeypatch, tmp_path):
    tab = SocialTab([card(f'{NAME}点评', GOOD_TEXT)])
    wire_real_browser_module(monkeypatch, tab)
    repo = Repository(tmp_path)
    from jobscope.reliability.collection import collect_source
    first = collect_source(repo, tmp_path, NAME, 'jobui_web')
    second = collect_source(repo, tmp_path, NAME, 'jobui_web')
    assert first['status'] == second['status'] == 'completed'
    assert len(repo.evidence(company=NAME)) == 1  # 证据身份含内容哈希：同页重采不重复计数


# ── 本地统计：employee_review_sample 的唯一计数通路 ───────────────────────────

def test_local_collect_counts_web_review_evidence(tmp_path):
    repo = Repository(tmp_path)
    identity = repo.resolve_company(NAME)
    for i in range(3):
        repo.save_evidence(dict(title=f'{NAME}评价{i}', company=NAME, kind='web_review',
                                text=f'第{i}条评价原文'), 'kanzhun_web')
    outcome = local.collect('jobscope_jobs', NAME, repo=repo, identity=identity)
    sample = [item for item in outcome['signals'] if item['rule'] == 'employee_review_sample']
    [item] = sample
    assert item['value'] == {'samples': 3} and item['source_class'] == 'platform'
    assert '看准网' in item['text']  # 渠道明细写进口径正文


def test_local_collect_emits_no_sample_signal_without_reviews(tmp_path):
    """零条评价不出信号：检索不到评价不是正面结论，与涉诉零命中同口径。"""
    repo = Repository(tmp_path)
    identity = repo.resolve_company(NAME)
    outcome = local.collect('jobscope_jobs', NAME, repo=repo, identity=identity)
    assert all(item['rule'] != 'employee_review_sample' for item in outcome['signals'])


# ── 规则表：舆情方向三档折算与样本闸门 ─────────────────────────────────────────

@pytest.mark.parametrize('direction,points', [(1, 0.8), (0, 0.6), (-1, 0.4)])
def test_sentiment_three_directions_map_to_fixed_points(direction, points):
    """scorer 返回 0~1 点值（×100 在展示层），与全表口径一致。"""
    spec = rubric.RULES['employee_sentiment_llm']
    assert spec.scorer({'direction': direction, 'samples': 8}) == points


def test_sentiment_below_the_sample_gate_scores_nothing():
    spec = rubric.RULES['employee_sentiment_llm']
    assert spec.scorer({'direction': -1, 'samples': 4}) is None
    assert spec.scorer({'direction': 1}) is None  # 无样本计数同样不出分


def test_sentiment_rule_is_low_weight_and_cannot_be_settled_by_employee_rows():
    spec = rubric.RULES['employee_sentiment_llm']
    assert spec.weight == 0.6 and spec.ttl_days == 7


# ── 评价行小件 ─────────────────────────────────────────────────────────────────

def test_name_matching_ignores_whitespace_and_case():
    assert _name_in('A B 科技', 'ab科技（北京）有限公司')
    assert not _name_in('甲公司', '乙公司')


def test_review_row_shape_is_signal_like_with_a_marker():
    row = _review_row('jobui_web', NAME, '标题', 'https://example.com', '正文')
    assert row['review'] is True and row['source_class'] == 'employee'
    assert set(row) >= {'rule', 'dimension', 'value', 'unit', 'url', 'text', 'title', 'source'}
