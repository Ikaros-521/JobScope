"""社交舆情信号源的机制测试：评价原文进证据、计数走本地统计、不直接产信号。

回放桩与 test_reliability_collectors 同款（FakeFlowTab / FakeBrowser），无网络、无 Chrome。
选择器未经真实页面校准（needs_verification），这里钉的是流转契约而非页面版式：
卡片 → 评价行（review 标记）→ web_review 证据；登录墙顶前台；零条目报 partial 留快照。
职友集是名录站（2026-12-11 更正）：没有可读的点评原文，产的是企业信息快照
（web_company_profile），不计评价样本；短名/品牌名匹配、按站点排序深读主页、分节成行
与撞墙留页都在这里钉住。
"""
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope.reliability import collectors, local, rubric
from jobscope.reliability.social import (
    MAX_PAGE_SECTIONS, SECTION_CHARS, _directory_match, _name_in, _review_row, _squash_tags,
)
from jobscope.repository import Repository

NAME = '甲公司'
PAD = '<!-- ' + 'x' * 3000 + ' -->'
RESULTS_HTML = '<div>搜索结果列表</div>' + PAD
LOGIN_HTML = '<div>请登录后查看</div>' + PAD


class SocialTab:
    """按脚本内容分发 run_js 结果：卡片抽取 JS 回放 cards，公司主页分节 JS 回放 pages 里
    当前 URL 对应的页；滚动/其他脚本返回 None。detail_urls 里的公司页一导航过去就切换成
    detail_html，用于回放深读页撞验证码一类的风控态（其余页面不受影响）。"""

    def __init__(self, cards, html=RESULTS_HTML, url='https://www.jobui.com/search?keyword=%E7%94%B2',
                 pages=None, detail_urls=(), detail_html=None):
        self.cards = cards
        self._html = html
        self.current = url
        self.visited = []
        self.closed = False
        self.activated = 0
        self.pages = pages or {}
        self.detail_urls = set(detail_urls)
        self.detail_html = detail_html
        # DrissionPage 的前台顶起是 tab.set.activate()，桩对齐真实调用形态。
        self.set = SimpleNamespace(activate=lambda: setattr(self, 'activated', self.activated + 1))

    def get(self, url, timeout=None):
        self.visited.append(url)
        self.current = url
        if url in self.detail_urls and self.detail_html is not None:
            self._html = self.detail_html

    @property
    def url(self):
        return self.current

    @property
    def html(self):
        return self._html

    def run_js(self, script, *args):
        if isinstance(script, str) and 'legal_name' in script:
            return self.pages.get(self.current)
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


# ── 讨论检索流（看准/知乎/小红书/脉脉/高德共用工厂）──────────────────────────────

def test_discussion_flow_returns_review_rows_not_signals(monkeypatch):
    tab = SocialTab([card(f'在{NAME}工作是什么体验？', GOOD_TEXT)])
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('zhihu_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed', outcome['message']
    [row] = outcome['signals']
    assert row['review'] is True and row['rule'] == '' and row['source'] == 'zhihu_web'
    assert row.get('kind') is None  # 讨论站不声明 kind：落库时按 web_review 评价材料
    # 口径纪律：检索词写进正文，读的人看得出这是关键词检索的材料。
    assert '知乎' in row['text'] and NAME in row['text']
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


# ── 职友集（公司名录站）：相关性判定、按站点排序深读主页、分节成行 ──────────────

def company_page(site, legal, sections):
    """公司主页分节 JS 的返回值：站点显示名、工商登记名、各节。"""
    return dict(site_name=site, legal_name=legal, sections=sections)


def jobui_card(cid, title):
    return card(title, f'{title} 开业 规模： 1000-4999人 招聘：82个 工资：￥29.2K 公司性质： 民营公司',
                href=f'https://www.jobui.com/company/{cid}/')


# 真实页面里这两节都有几百字（2026-12-11 实测）；给足体量，它们才各自成行而不是按短节并入上一行。
SALARY = dict(title='工资待遇怎么样 （共709条）',
              text='禾迈股份薪酬概况\n￥20-50K\n66.3%的岗位拿\n应届生工资 ￥10.2K\n'
                   '薪酬区间: 6K - 50K，其中66.3%的岗位拿￥20-50K\n'
                   '说明：工资统计来自于近一年709条工资数据，数据取决于岗位样本。仅供参考。')
REGISTRY = dict(title='工商信息',
                text='工商信息\n经营状态： 开业\n注册资本： 12,407.3545万(元)\n法定代表： 邵建雄\n'
                     '信用代码： 91330105053660176U\n注册地址： 浙江省杭州市拱墅区康景路18号11幢三楼')


@pytest.mark.parametrize('keyword, title, text, expected', [
    # 证券简称夹在登记名中间（2026-12-11 用户实测：唯一正确的结果被连续子串判定丢掉）。
    ('禾迈股份', '杭州禾迈电力电子股份有限公司', '', True),
    # 品牌名与登记名只共享开头：真涂鸦的登记名里没有「智能」二字。
    ('涂鸦智能', '杭州涂鸦信息技术有限公司', '业务： 软件云服务 智能物联', True),
    ('涂鸦智能', '牡丹江市涂鸦智能科技有限责任公司', '', True),
    # 「智能」不是检索词的开头：不靠它命中所有智能家居公司。
    ('涂鸦智能', '欧瑞博智能家居有限公司', '业务： 智能家居', False),
    # 开头两字是地名/国名泛称：不靠「上海」「中国」命中所有沪企、中字头。
    ('上海汽车', '上海电气集团股份有限公司', '', False),
    ('中国中车', '中国国际海运集装箱（集团）股份有限公司', '', False),
    # 「股份」「公司」是组织词，剥掉以后才比对；剥到不足两字就不剥。
    ('禾迈股份', '某某股份有限公司', '', False),
    ('甲公司', '乙公司', '乙公司网友评论：办公环境一般', False),
    # 品牌名与登记名毫无字面关联：卡片层面认不出来，留给主页显示名复核兜底。
    ('字节跳动', '北京抖音信息服务有限公司', '', False),
])
def test_directory_match_handles_short_and_brand_names(keyword, title, text, expected):
    assert _directory_match(keyword, title, text) is expected


def test_jobui_short_name_finds_the_company_and_deep_reads_its_page(monkeypatch):
    """2026-12-11 用户实测：检索「禾迈股份」站点命中唯一一家正确公司，旧判定因不是连续子串
    把它丢掉，整轮 0 条。现在按品牌核心命中，并深读它的主页按节成行（短节并入上一行）。"""
    href = 'https://www.jobui.com/company/16949094/'
    page = company_page('禾迈股份', '杭州禾迈电力电子股份有限公司', [
        dict(title='公司概况', text='性质： 上市公司\n规模： 1000-4999人\n成立： 14年'),
        dict(title='禾迈股份公司介绍', text='【总结】打造全球可靠的光伏发电卫士'),
        SALARY, REGISTRY])
    tab = SocialTab([jobui_card(16949094, '杭州禾迈电力电子股份有限公司')], pages={href: page})
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', '禾迈股份', browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed', outcome['message']
    assert tab.visited == ['https://www.jobui.com/cmp?keyword=' + quote('禾迈股份'), href]
    listing, profile, salary, registry = outcome['signals']
    assert {row['kind'] for row in outcome['signals']} == {'web_company_profile'}
    assert listing['title'] == '杭州禾迈电力电子股份有限公司 · 名录卡' and listing['url'] == href
    assert '公司介绍' in profile['text']  # 二十来个字的短节不单开一条
    assert salary['title'] == '杭州禾迈电力电子股份有限公司 · 工资待遇怎么样 （共709条）'
    # 行里写明主体身份与站点口径：名录材料常含同品牌的不同主体，读的人要分得清。
    assert '站点显示名「禾迈股份」，工商登记名「杭州禾迈电力电子股份有限公司」' in salary['text']
    assert '招聘职位数据，仅供参考' in salary['text'] and '应届生工资 ￥10.2K' in salary['text']
    assert '信用代码： 91330105053660176U' in registry['text']
    assert '命中 1 张名录卡，深读 1 家公司主页，收录企业信息快照 4 条' in outcome['message']
    assert '来源类型选「网络」' in outcome['message']
    assert tab.closed is True


def test_jobui_deep_reads_site_order_not_the_exact_name_leftover(monkeypatch):
    """2026-12-11 实测：检索「涂鸦智能」站点把真涂鸦（杭州涂鸦信息技术有限公司）排在第一，
    名字恰好含「涂鸦智能」的牡丹江小公司排第三。旧实现只认连续子串，把前两家丢掉、深读了
    第三家。现在品牌核心命中的名录卡全部保留，深读按站点顺序取前两家。"""
    first, second, third = ('https://www.jobui.com/company/14876243/', 'https://www.jobui.com/company/11987791/',
                            'https://www.jobui.com/company/23726572/')
    pages = {first: company_page('涂鸦智能', '杭州涂鸦信息技术有限公司', [SALARY]),
             second: company_page('涂鸦智能', '杭州涂鸦科技有限公司', [REGISTRY]),
             third: company_page('牡丹江市涂鸦智能科技有限责任公司',
                                 '牡丹江市涂鸦智能科技有限责任公司', [SALARY])}
    tab = SocialTab([jobui_card(14876243, '杭州涂鸦信息技术有限公司'),
                     jobui_card(11987791, '杭州涂鸦科技有限公司'),
                     jobui_card(23726572, '牡丹江市涂鸦智能科技有限责任公司')], pages=pages)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', '涂鸦智能', browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed', outcome['message']
    assert tab.visited[1:] == [first, second]  # 同名小公司排第三：不深读
    rows = outcome['signals']
    assert [row['title'] for row in rows[:3]] == [
        '杭州涂鸦信息技术有限公司 · 名录卡', '杭州涂鸦科技有限公司 · 名录卡',
        '牡丹江市涂鸦智能科技有限责任公司 · 名录卡']
    assert [(row['url'], row['title']) for row in rows[3:]] == [
        (first, '杭州涂鸦信息技术有限公司 · 工资待遇怎么样 （共709条）'),
        (second, '杭州涂鸦科技有限公司 · 工商信息')]
    assert '深读 2 家公司主页' in outcome['message']


def test_jobui_site_first_fallback_needs_the_page_display_name(monkeypatch):
    """名录卡无一命中（字节跳动 → 北京抖音信息服务有限公司）时拿站点首条去读，但页面自报的
    显示名必须完整含检索词才收——兜底的证据要比品牌核心匹配更硬。"""
    href = 'https://www.jobui.com/company/1/'
    tab = SocialTab([jobui_card(1, '北京抖音信息服务有限公司')],
                    pages={href: company_page('字节跳动', '北京抖音信息服务有限公司', [SALARY])})
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', '字节跳动', browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed', outcome['message']
    [salary] = outcome['signals']  # 名录卡一张都没留，只有主页节
    assert salary['url'] == href
    assert salary['title'] == '北京抖音信息服务有限公司 · 工资待遇怎么样 （共709条）'
    assert '命中 0 张名录卡' in outcome['message']


def test_jobui_site_first_fallback_rejects_an_unrelated_page(monkeypatch, tmp_path):
    href = 'https://www.jobui.com/company/1/'
    tab = SocialTab([jobui_card(1, '北京抖音信息服务有限公司')],
                    pages={href: company_page('抖音短视频', '北京抖音信息服务有限公司', [SALARY])})
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', '字节跳动', browser_module=browser, data_dir=tmp_path)
    assert outcome['status'] == 'partial' and outcome['signals'] == []
    assert '没有与「字节跳动」名称相关的公司' in outcome['message']
    assert (tmp_path / 'debug' / 'jobui_web-last.html').is_file()  # 留快照供人工比对
    assert tab.closed is False


def test_jobui_counts_pages_that_yield_nothing(monkeypatch):
    """命中卡的主读页读不到有效节（页面结构变了，或跳到了别家）时如实计数，
    不让「命中 N 张卡」把没读到的主页悄悄吞掉。"""
    tab = SocialTab([card(f'{NAME}怎么样', GOOD_TEXT)])  # 不给主页回放：一节没读到
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'completed'
    [row] = outcome['signals']
    assert row['title'] == f'{NAME}怎么样 · 名录卡'
    assert '1 家主页未读到有效内容，已跳过' in outcome['message']


def test_jobui_blocked_company_page_keeps_cards_and_leaves_the_tab_open(monkeypatch):
    """主页撞风控：到手的名录卡照常返回、状态如实标「需要验证」、页面留在前台。collect() 只在
    keep_open 为假时关标签页，所以这里必须回 True——上一版回了 False，验证码页被关掉，消息里
    却写着「留在项目浏览器待人工处理」。"""
    tab = SocialTab([card(f'{NAME}点评', GOOD_TEXT)],
                    detail_urls={'https://www.jobui.com/company/12345/'},
                    detail_html='<div>请完成安全验证：拖动滑块通过验证码</div>' + PAD)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', NAME, browser_module=browser, data_dir=None)
    assert outcome['status'] == 'needs_verification', outcome['message']
    [row] = outcome['signals']
    assert row['kind'] == 'web_company_profile'  # 名录卡保留
    assert '留在项目浏览器前台' in outcome['message']
    assert tab.activated == 1 and tab.closed is False


def test_jobui_blocked_page_without_cards_follows_the_standard_gate(monkeypatch):
    """手里一张卡都没有时主页撞墙：交回外层按标准口径报需要验证，不吞成完成。"""
    href = 'https://www.jobui.com/company/1/'
    tab = SocialTab([jobui_card(1, '北京抖音信息服务有限公司')], detail_urls={href},
                    detail_html='<div>请完成安全验证：拖动滑块通过验证码</div>' + PAD)
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', '字节跳动', browser_module=browser, data_dir=None)
    assert outcome['status'] == 'needs_verification' and outcome['signals'] == []
    assert tab.closed is False


def test_jobui_page_sections_are_capped_and_long_ones_truncated(monkeypatch):
    href = 'https://www.jobui.com/company/12345/'
    long = dict(title='公司介绍', text='介绍' * (SECTION_CHARS // 2 + 300))
    sections = [long] + [dict(title=f'第{i}节', text='内容' * 100) for i in range(MAX_PAGE_SECTIONS + 5)]
    tab = SocialTab([card(f'{NAME}怎么样', GOOD_TEXT)],
                    pages={href: company_page(NAME, NAME, sections)})
    browser = drive(monkeypatch, tab)
    outcome = collectors.collect('jobui_web', NAME, browser_module=browser, data_dir=None)
    rows = outcome['signals']
    assert len(rows) == 1 + MAX_PAGE_SECTIONS  # 名录卡 + 单页节数上限
    heading, passage = rows[1]['text'].split('\n', 2)[1:]  # 口径行之后：节标题一行 + 正文
    assert heading == '【公司介绍】'
    # 预算盖住整段（节标题行也算在内），超出部分截掉并注明去来源页看全文。
    cut = '…（本节较长，已截断，完整内容见来源页）'
    assert passage.startswith('介绍' * 100) and passage.endswith('介' + cut)
    assert len(passage) == SECTION_CHARS - len(heading) - 1 + len(cut)


def test_squash_tags_joins_runs_of_short_lines_only():
    """标签云一行一个词会撑高整条资料：连排短行并成一行，零星短行与成对的行保持原样。"""
    text = ('禾迈股份热招岗位工资待遇\n热门\n6-8K\n8-10K\n10-15K\n销售\n\n'
            '杭州禾迈电力电子股份有限公司员工工资高吗？\n经营状态： 开业\n注册资本： 12,407万')
    assert _squash_tags(text) == ('禾迈股份热招岗位工资待遇\n热门、6-8K、8-10K、10-15K、销售\n'
                                  '杭州禾迈电力电子股份有限公司员工工资高吗？\n经营状态： 开业\n注册资本： 12,407万')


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
    tab = SocialTab([card(f'在{NAME}工作是什么体验？', GOOD_TEXT), card(f'{NAME}值得去吗', GOOD_TEXT)])
    wire_real_browser_module(monkeypatch, tab)
    repo = Repository(tmp_path)
    from jobscope.reliability.collection import collect_source
    outcome = collect_source(repo, tmp_path, NAME, 'zhihu_web')
    assert outcome['status'] == 'completed', outcome['message']
    assert outcome['task']['count'] == 2  # 计数 = 落库的评价证据条数
    saved = repo.evidence(company=NAME)
    assert len(saved) == 2 and all(item['kind'] == 'web_review' for item in saved)
    assert all(item['source'] == 'zhihu_web' for item in saved)
    # 没有任何信号落库：评价原文不经计数/提炼不许变成数字。
    identity = repo.resolve_company(NAME)
    assert repo.signals(identity['id']) == []


def test_collect_source_persists_jobui_as_company_profile_not_review(monkeypatch, tmp_path):
    """职友集是名录站：落 web_company_profile（企业信息快照），不计入 employee_review_sample——
    公司概况/工资统计不是「匿名个人经历陈述」，不许冒充评价去凑舆情提炼的样本闸门。"""
    href = 'https://www.jobui.com/company/12345/'
    page = company_page(NAME, f'{NAME}股份有限公司', [
        dict(title='公司概况', text='性质： 民营公司\n规模： 1000-4999人\n成立： 14年\n行业： 互联网\n' + '概况说明。' * 20),
        dict(title='工商信息', text='经营状态： 开业\n信用代码： 91330105053660176U\n' + '登记信息。' * 20)])
    tab = SocialTab([card(f'{NAME}怎么样', GOOD_TEXT)], pages={href: page})
    wire_real_browser_module(monkeypatch, tab)
    repo = Repository(tmp_path)
    from jobscope.reliability.collection import collect_source
    outcome = collect_source(repo, tmp_path, NAME, 'jobui_web')
    assert outcome['status'] == 'completed', outcome['message']
    saved = repo.evidence(company=NAME)
    assert outcome['task']['count'] == len(saved) == 3  # 名录卡 + 两节主页材料
    assert {item['kind'] for item in saved} == {'web_company_profile'}
    assert all(item['source'] == 'jobui_web' for item in saved)
    identity = repo.resolve_company(NAME)
    assert repo.signals(identity['id']) == []
    computed = local.collect('jobscope_jobs', NAME, repo=repo, identity=identity)
    assert all(item['rule'] != 'employee_review_sample' for item in computed['signals'])


def test_collect_source_rejects_unknown_material_kind(monkeypatch, tmp_path):
    """证据 kind 是白名单：采集器不许自行发明 kind 把材料塞进别的口径。"""
    from jobscope.reliability import social
    build = social._review_row
    monkeypatch.setattr(social, '_review_row',
                        lambda *args, **kwargs: dict(build(*args, **kwargs), kind='disclosure'))
    tab = SocialTab([card(f'在{NAME}工作是什么体验？', GOOD_TEXT)])
    wire_real_browser_module(monkeypatch, tab)
    repo = Repository(tmp_path)
    from jobscope.reliability.collection import collect_source
    outcome = collect_source(repo, tmp_path, NAME, 'zhihu_web')
    assert outcome['status'] == 'failed' and outcome['task']['count'] == 0
    assert repo.evidence(company=NAME) == []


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
