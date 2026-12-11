"""社交舆情渠道的浏览器采集流：评价原文进证据，本模块一条信号都不产。

六个评价渠道（看准网/知乎/小红书/脉脉/高德/抖音）只把页面可见的评价材料逐条存成
`kind='web_review'` 的证据行，由 `collection.collect_source` 落库；条数由本地统计
（`local.py` → employee_review_sample）聚出，方向判断由 `reviews_llm` 手动提炼——原文、
计数、判断三层分开，任何一层都不许把「读到的评价」直接变成「公司的分数」。

职友集是例外且不是评价渠道：它是公司名录站，没有可读的员工点评原文，本源一律产
`kind='web_company_profile'`（企业信息快照），不计入评价样本、不进舆情提炼。

纪律与 `collectors.py` 同源：一次有界检索、固定间隔、不重试、不绕验证；登录墙/风控页
留在项目浏览器里交人工处理。

校准状态（2026-12-10 按项目浏览器真实页面逐站核对）：
- 知乎/小红书/脉脉/高德：检索与解析已按当日真实 DOM 校准（回放样本见各 JS 注释）。
  知乎走查加深拿回答摘要；小红书按 section 卡片收、排除非笔记链接；脉脉是文本块流
  （作者·身份+正文+互动数，无逐条链接），渲染慢需轮询抽取；高德多为单 POI 面板，
  只在有评分/评论内容时落材料。
- 职友集（2026-12-11 按 httpx 真实页面与项目浏览器快照校准）：现行公司检索是首页「找公司」
  表单目标 /cmp?keyword=（/company/search/ 与 /search 均 404），每页 20 张公司卡、站点自带
  相关度排序。点评原文不可读（/review/ 301 回主页，写点评要社交登录，页面只有条数与好评率
  汇总），所以采的是企业信息：名录卡 + 按站点排序深读前几家主页并分节存行。短名/品牌名与
  工商登记名对不上（禾迈股份→杭州禾迈电力电子股份有限公司、涂鸦智能→杭州涂鸦信息技术
  有限公司）是这一站的常态，相关性判定见 `_directory_match`。该站有 IP 级风控（早前验证码页
  tips/valid.php），撞验证码时按闸门顶前台交人工，过验证后再采。
- 看准网：用户实测无法完成登录（官网登录入口不可达），来源已挂起（sources.py suspended），
  采集流保留预置，登录可达后移除 suspended 即恢复。
- 抖音瀑布流复用面经通道的已实测解析。
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote

from . import collectors
from .collectors import _Blocked, _LoginWall, _activate, _capture, _gate, _wait_ready
from .sources import SIGNAL_SOURCES

logger = logging.getLogger(__name__)

# 每源单次采集的条目上限：评价材料够提炼用即可，逐条都是整行证据，多而无益。
MAX_REVIEWS = 10
# 卡片抽取的轮询参数：SPA 站（尤其脉脉）内容迟渲染，按「抽到条目」轮询而不是傻等。
EXTRACT_ATTEMPTS = 4
EXTRACT_GAP = 2.0
# 抖音瀑布流的小步滚动轮上限（同 douyin.search 口径但更保守：单页够用，不深翻）。
DOUYIN_SCROLL_ROUNDS = 8

# 通用卡片抽取（company_lookup.CARDS_JS 同款锚点走查）：按各站链接特征匹配 a[href]，
# 向上找文本足够的父容器。职友集公司搜索结果用（公司卡带法人/行业/规模摘要，文本充足）。
CARDS_JS = (
    "return (() => { const out = []; const seen = new Set();"
    " const pattern = new RegExp(%s, 'i');"
    " document.querySelectorAll('a[href]').forEach(a => {"
    "  try {"
    "   const href = a.href || '';"
    "   if (!href.startsWith('http') || !pattern.test(href)) return;"
    "   let node = a;"
    "   for (let i = 0; i < 4 && node; i++) {"
    "    const text = (node.innerText || '').trim();"
    "    if (text.length >= 40) break;"
    "    node = node.parentElement;"
    "   }"
    "   const box = node || a;"
    "   const text = (box.innerText || '').trim();"
    "   if (text.length < 40) return;"
    "   if (seen.has(text)) return;"
    "   seen.add(text);"
    "   out.push({href: href,"
    "    title: (a.innerText || '').trim().slice(0, 200),"
    "    text: text.slice(0, 2000)});"
    "  } catch (e) {}"
    " });"
    " return out; })()"
)

# 知乎（2026-12-10 实测校准）：搜索卡是锚点即整卡（题图+标题+答主+摘要+赞同数都在
# a 的父级容器里），从 a.parentElement 向上走 5 层凑 80 字；首屏约 5 条，小步滚动补懒渲染。
ZHIHU_CARDS_JS = (
    "return (() => { const out = []; const seen = new Set();"
    " document.querySelectorAll('a[href]').forEach(a => {"
    "  try {"
    "   const href = a.href || '';"
    "   if (!href.startsWith('http') || !/zhihu\\.com\\/(question|answer)/.test(href)) return;"
    "   let node = a.parentElement;"
    "   for (let i = 0; i < 5 && node; i++) {"
    "    const text = (node.innerText || '').trim();"
    "    if (text.length >= 80) break;"
    "    node = node.parentElement;"
    "   }"
    "   const box = node || a.parentElement;"
    "   const text = (box.innerText || '').trim();"
    "   if (text.length < 80 || seen.has(text)) return;"
    "   seen.add(text);"
    "   out.push({href: href, title: (a.innerText || '').trim().slice(0, 200), text: text.slice(0, 2000)});"
    "  } catch (e) {}"
    " });"
    " return out; })()"
)

# 小红书（2026-12-10 实测校准）：笔记卡是 section 容器（标题+作者+时间+赞数，文本偏短），
# closest('section') 取整卡；带 query 的 /explore?channel_type 是频道链接不是笔记，按 id 形态排除。
XHS_CARDS_JS = (
    "return (() => { const out = []; const seen = new Set();"
    " document.querySelectorAll('a[href]').forEach(a => {"
    "  try {"
    "   const href = a.href || '';"
    "   if (!href.startsWith('http') || !/xiaohongshu\\.com\\/(explore|discovery\\/item)\\/[0-9a-f]+/.test(href)) return;"
    "   const section = a.closest('section') || a.parentElement;"
    "   const text = ((section && section.innerText) || '').trim();"
    "   if (text.length < 20 || seen.has(text)) return;"
    "   seen.add(text);"
    "   out.push({href: href, title: (a.innerText || '').trim().slice(0, 200), text: text.slice(0, 1000)});"
    "  } catch (e) {}"
    " });"
    " return out; })()"
)

# 脉脉（2026-12-10 实测校准）：职言搜索（/web/search_center?type=feed）结果是无逐条链接的
# 文本块流——「作者·身份 + 正文 + N 赞/N 评论」；叶子块判定防父容器整栏重复合并。
MAIMAI_CARDS_JS = (
    "return (() => { const out = []; const seen = new Set();"
    " document.querySelectorAll('div,article,li,section').forEach(node => {"
    "  try {"
    "   const text = (node.innerText || '').trim();"
    "   if (text.length < 40 || text.length > 800) return;"
    "   if (!text.includes('·') || !/\\d+\\s*(赞|评论)/.test(text)) return;"
    "   let leaf = true;"
    "   for (const child of node.children) {"
    "    const inner = (child.innerText || '').trim();"
    "    if (inner.length >= 40 && inner.includes('·')) { leaf = false; break; }"
    "   }"
    "   if (!leaf || seen.has(text)) return;"
    "   seen.add(text);"
    "   out.push({href: location.href, title: text.split('\\n')[0].slice(0, 120), text: text.slice(0, 1500)});"
    "  } catch (e) {}"
    " });"
    " return out; })()"
)

# 高德（2026-12-10 实测校准）：公司检索多落单 POI 面板（名称+地址，有评分才显「N 分/评论 N」）。
# 名称+地点标记抽面板；无评分内容属「该地点无评价」正常态，不算解析失败。
AMAP_CARDS_JS = (
    "return (() => { const out = []; const seen = new Set();"
    " const poiMarker = /\\d(\\.\\d)?\\s*分|评论\\s*\\d+|地址|路|大道|大厦|中心|园区|座|层/;"
    " document.querySelectorAll('div,section,li').forEach(node => {"
    "  try {"
    "   const text = (node.innerText || '').trim();"
    "   if (text.length < 15 || text.length > 400 || !poiMarker.test(text)) return;"
    "   let leaf = true;"
    "   for (const child of node.children) {"
    "    const inner = (child.innerText || '').trim();"
    "    if (inner.length >= 15 && poiMarker.test(inner)) { leaf = false; break; }"
    "   }"
    "   if (!leaf || seen.has(text)) return;"
    "   seen.add(text);"
    "   out.push({href: location.href, title: text.split('\\n')[0].slice(0, 120), text: text.slice(0, 800)});"
    "  } catch (e) {}"
    " });"
    " return out; })()"
)

# 职友集公司主页分节抽取（2026-12-11 按真实 DOM 校准，禾迈/涂鸦/阿里巴巴三页结构一致）：
# 主体内容在左栏 div.aleft 下，一节一个最外层盒（div.m-box；工商信息与两处包装是
# div.m-container，概况/发展阶段、职位类别/地区/学历/经验四联分别包在里面的 div.intro、
# div.zpContent-father 里）。整页 innerText 约 7~9k 字且尾部约千字是页脚与「附近的公司/
# 还关注了」杂讯，所以按盒取、按标题落行，而不是整页切片（旧做法只存前 2000 字，工资分布
# 正好被截掉）。「最外层」必须从父元素往上找：Element.closest 从自身开始匹配，而 intro 等
# 自己就在盒选择器里，从自身找会把内层再算成一节、还把标题判成别人的。标题取盒内全部 h2
# （多于一个用「/」连，四联格正好成「职位类别/职位地区/学历要求/经验要求」），没有 h2 才取
# 前两个 h3。「行业人才需求趋势」是站点按城市轮换的行业推荐位、「最佳人气企业」是别家公司的
# 排行榜，讲的都不是这家公司，连同竞品/附近公司一起按噪声丢弃。
# 页面自报身份也在这里取：h1 是站点显示名（品牌/简称，如「禾迈股份」），title 形如
# 「「禾迈股份怎么样」杭州禾迈电力电子股份有限公司 - 职友集」带工商登记名——深读后用它复核主体。
COMPANY_SECTIONS_JS = (
    "return (() => {"
    " const clean = value => (value || '').replace(/\\u00a0/g, ' ').replace(/[ \\t]+/g, ' ')"
    "  .replace(/ *\\n */g, '\\n').replace(/\\n{2,}/g, '\\n').trim();"
    " const boxes = 'div.m-box, div.m-container, div.intro, div.zpContent-father';"
    " const noise = /附近的公司|附近的园区|公司足迹|还关注了|收录于以下专辑|English Version|发现好公司"
    "|行业人才需求趋势|竞争对手|批量关注|最佳人气企业/;"
    " const title = document.title || '';"
    " const pair = title.match(/」\\s*(.+?)\\s*-\\s*职友集/) || title.match(/^(.+?)怎么样\\s*-\\s*职友集/);"
    " const head = document.querySelector('h1');"
    " const site = clean(head ? head.innerText : '');"
    " const page = {site_name: site, legal_name: pair ? pair[1].trim() : '', sections: []};"
    " const lead = [];"
    " document.querySelectorAll('div.company-info-box').forEach(el => {"
    "  const text = clean(el.innerText);"
    "  if (text && !(text.length < 40 && site && text.indexOf(site) === 0)) lead.push(text);"
    " });"
    " const tabs = [];"
    " document.querySelectorAll('a.banner-nav-tab').forEach(el => {"
    "  const text = clean(el.innerText).replace(/\\n/g, ' ');"
    "  if (text) tabs.push(text);"
    " });"
    " if (tabs.length) lead.push(tabs.join(' | '));"
    " if (site || lead.length) page.sections.push({title: '概览', text: [site, ...lead].join('\\n')});"
    " const root = document.querySelector('div.aleft') || document.body;"
    " const trimName = value => value.replace(/（更多）/, '').replace(/更多$/, '').trim();"
    " root.querySelectorAll(boxes).forEach(el => {"
    "  if (el.parentElement && el.parentElement.closest(boxes)) return;"
    "  const text = clean(el.innerText).slice(0, 2400);"
    "  if (!text || noise.test(text)) return;"
    "  const tops = Array.from(el.querySelectorAll('h2')).map(h => clean(h.innerText));"
    "  const subs = Array.from(el.querySelectorAll('h3')).map(h => clean(h.innerText));"
    "  const name = tops.length > 1 ? tops.slice(0, 4).join('/')"
    "   : trimName(tops[0] || subs.slice(0, 2).join('/') || '');"
    "  page.sections.push({title: name || '其他信息', text: text});"
    " });"
    " return page;"
    "})()"
)

# ── 公司名录站（职友集）：企业信息行、相关性判定与主页深读 ─────────────────────
# 名录信息不是「匿名个人经历陈述」，落 web_company_profile（企业信息快照，资料库「网络」组，
# 与企查查/天眼查快查卡同类）：local.py 只数 web_review、reviews_llm 只读 web_review，所以
# 这些行既不计入 employee_review_sample，也不会被当成评价送去提炼方向。
PROFILE_KIND = 'web_company_profile'
# 每次最多深读的公司主页数：站点结果自带相关度排序，首位几乎总是目标主体、第二位多为同品牌
# 关联主体；再往后只是同品牌的小主体，徒增资料行。
DEEP_READ_PAGES = 2
# 单页最多收录的节数、单节正文上限（与评价行同一预算；超长节截断并注明去来源页看全文）。
MAX_PAGE_SECTIONS = 18
SECTION_CHARS = 2000
# 短于它的节（一句话介绍、融资轮次一行）并入上一行，不为二十来个字单开一条资料。
MERGE_SECTION_CHARS = 80
# 组织词不带身份信息：证券简称/口碑短名常以它们结尾（禾迈股份、宁德时代新能源股份），
# 剥掉以后剩下的才是品牌核心；剥到不足两字就不剥（测试名「甲公司」保持原样）。
ORG_SUFFIXES = ('股份有限公司', '有限责任公司', '有限公司', '股份公司', '集团', '控股', '股份', '公司')
# 两字的地名/国名泛称：品牌核心的开头两字若是它们，不足以认定同一家（「上海汽车」不能靠
# 「上海」命中所有沪企）。城市取平台城市字典（connectors.CITY_CODES），这里兜底省份与泛称。
GENERIC_PREFIXES = frozenset((
    '中国', '中华', '国家', '国际', '全国', '亚洲', '全球', '海外',
    '北京', '天津', '上海', '重庆', '河北', '山西', '辽宁', '吉林', '黑龙江', '江苏', '浙江', '安徽',
    '福建', '江西', '山东', '河南', '湖北', '湖南', '广东', '海南', '四川', '贵州', '云南', '陕西',
    '甘肃', '青海', '台湾', '内蒙', '广西', '西藏', '宁夏', '新疆', '香港', '澳门',
))
_generic_prefix_cache = None

# 各站检索配置：query 给讨论类渠道追加口碑问法；2026-12-10 按真实页面核对
# （脉脉 search_fill 与职友集 /company/search/、/search 均为 404，已换成下方可用路径；
# 职友集现行公司检索是首页「找公司」表单的目标 /cmp?keyword=，2026-12-10 实测 200、
# 每页 20 张公司卡，卡片含规模/成立/招聘/工资/性质/业务/荣誉摘要）。
# company_page=True（2026-12-11）：这是「公司名录站」标记——检索结果是公司而非讨论帖，
# 走 _collect_directory（名录卡 + 按站点排序深读前几家主页分节存行），产出企业信息快照
# 而不是评价材料；其余各站仍是讨论检索流。
SITES = {
    'kanzhun_web': dict(js=CARDS_JS, link_re=r'kanzhun\.com/firm/', query=lambda kw: kw,
                        search=lambda kw: 'https://www.kanzhun.com/search/?keyword=' + quote(kw)),
    'jobui_web': dict(js=CARDS_JS, link_re=r'jobui\.com/company/', query=lambda kw: kw,
                      search=lambda kw: 'https://www.jobui.com/cmp?keyword=' + quote(kw),
                      company_page=True),
    'zhihu_web': dict(js=ZHIHU_CARDS_JS, query=lambda kw: kw + ' 怎么样',
                      search=lambda kw: 'https://www.zhihu.com/search?type=content&q=' + quote(kw),
                      scroll=2),
    'xiaohongshu_web': dict(js=XHS_CARDS_JS, query=lambda kw: kw,
                            search=lambda kw: 'https://www.xiaohongshu.com/search_result?keyword=' + quote(kw),
                            scroll=1),
    'maimai_web': dict(js=MAIMAI_CARDS_JS, query=lambda kw: kw,
                       search=lambda kw: 'https://maimai.cn/web/search_center?type=feed&query=' + quote(kw)),
    'amap_web': dict(js=AMAP_CARDS_JS, query=lambda kw: kw,
                     search=lambda kw: 'https://www.amap.com/search?query=' + quote(kw)),
}


def _norm(text):
    """卡片匹配用的归一：去所有空白后大小写不敏感；公司名匹配只做包含，不做模糊。"""
    return re.sub(r'\s+', '', str(text or '')).casefold()


def _name_in(keyword, haystack):
    k, h = _norm(keyword), _norm(haystack)
    return bool(k) and k in h


def _brand_core(keyword):
    """品牌核心：检索词去掉结尾的组织词（禾迈股份 → 禾迈）。剥到不足两字就不剥。"""
    core = _norm(keyword)
    for suffix in ORG_SUFFIXES:
        if core.endswith(suffix) and len(core) - len(suffix) >= 2:
            return core[:-len(suffix)]
    return core


def _prefix_run(core, name):
    """core 从头起连续出现在 name 里的字数（涂鸦智能 对 杭州涂鸦信息技术有限公司 → 2）。"""
    size = 0
    while size < len(core) and core[:size + 1] in name:
        size += 1
    return size


def _generic_prefixes():
    """两字地名/国名泛称集合；城市字典懒加载一次（与 job_stats 同源，缺失时只剩静态兜底）。"""
    global _generic_prefix_cache
    if _generic_prefix_cache is None:
        try:
            from ..connectors import CITY_CODES
            cities = {name for name in CITY_CODES if len(name) == 2}
        except ImportError:
            cities = set()
        _generic_prefix_cache = GENERIC_PREFIXES | cities
    return _generic_prefix_cache


def _directory_match(keyword, title, text):
    """名录站「这张卡与检索词是否同一家」的判定，2026-12-11 按真实检索结果校准。

    名录站的登记名常与用户手里的名字对不上：证券简称夹在登记名中间（禾迈股份 → 杭州禾迈
    电力电子股份有限公司，连续子串判定把唯一正确的结果丢了），品牌名与登记名只共享开头
    （涂鸦智能 → 杭州涂鸦信息技术有限公司；反而让一家名字恰好含「涂鸦智能」的牡丹江小公司
    成为唯一命中）。所以分两档：
    - 严格：品牌核心出现在卡片里（同既有口径，只是先剥掉组织词——否则「XX股份」靠「股份」
      命中所有股份公司）；
    - 宽松：品牌核心的**开头连续段**出现在公司名里，≥3 字直接算；只有 2 字时要求它不是地名/
      国名泛称。按开头而不是任意位置找，是为了不让「涂鸦智能」靠「智能」命中所有智能家居公司。
    对不上的（字节跳动 → 北京抖音信息服务有限公司）留给主页复核兜底，见 _collect_directory。
    """
    core = _brand_core(keyword)
    if not core:
        return False
    if core in _norm(f'{title} {text}'):
        return True
    run = _prefix_run(core, _norm(title))
    return run >= 3 or (run == 2 and core[:2] not in _generic_prefixes())


def _review_row(source_id, keyword, title, url, body):
    """评价材料行的唯一产出口径：字段名与信号草案同构并带 review 标记，`collection.collect_source`
    认到标记就把这行按 web_review 证据落库而不是当信号。正文必须写明渠道与检索词口径。"""
    name = SIGNAL_SOURCES[source_id]['name']
    return dict(review=True, rule='', dimension='', value={}, unit='', source_class='employee',
                observed_at='', collected_at='', source=source_id, url=str(url or ''),
                title=str(title or '')[:200] or f'{keyword} · {name}材料',
                text=(f'【{name}·评价材料】检索词「{keyword}」；材料来自关键词检索，可能包含'
                      f'同名主体或无关内容。\n标题：{str(title or "")[:200]}\n{str(body or "").strip()[:2000]}'))


def _profile_row(source_id, keyword, title, url, body, subject=''):
    """企业信息快照行（名录站）：与评价行同构（review 标记 → 只落证据、不产信号），但 kind 落
    web_company_profile。正文写明检索词与主体身份——名录材料常含同品牌的不同主体，读的人要能
    分清这一行说的是哪家；同时带站点的数据口径，不许把招聘职位统计读成在职员工情况。"""
    name = SIGNAL_SOURCES[source_id]['name']
    body = str(body or '').strip()
    if len(body) > SECTION_CHARS:
        body = body[:SECTION_CHARS] + '…（本节较长，已截断，完整内容见来源页）'
    return dict(review=True, kind=PROFILE_KIND, rule='', dimension='', value={}, unit='',
                source_class='platform', observed_at='', collected_at='', source=source_id,
                url=str(url or ''), title=str(title or '')[:200] or f'{keyword} · {name}材料',
                text=(f'【{name}·企业信息快照】检索词「{keyword}」；{subject}信息由站点整合加工而来，'
                      f'工资与招聘统计基于招聘职位数据，仅供参考。\n{body}'))


def _gated(tab, blocked_markers=None):
    """统一闸门 + 前台顶起：检测到登录墙/风控就把页面顶到项目浏览器前台再抛，交人工处理。
    blocked_markers 收窄风控标记表（SPA 框架载荷的 unauthorized/access denied 样板会误伤全表）。"""
    html = _wait_ready(tab)
    try:
        _gate(html, tab.url, blocked_markers=blocked_markers)
    except (_LoginWall, _Blocked):
        _activate(tab)
        raise
    return html


def _calibration_partial(source_id, tab, data_dir, keyword, note='', reason=''):
    """零条目 ≠ 采集成功：如实报 partial、留快照并保留页面，供按页校正。
    reason 可替换默认的「选择器待校准」说法（名录站的零命中另有成因，见 _collect_directory）。"""
    snapshot = _capture(data_dir, source_id, tab)
    name = SIGNAL_SOURCES[source_id]['name']
    where = f'快照已存 {snapshot}。' if snapshot else '（快照写入失败，可直接在项目浏览器里查看该页。）'
    message = reason or (f'{name}页面已打开，但未解析到与「{keyword}」相关的评价条目：选择器待按真实页面'
                         f'校准，')
    logger.warning('社交评价零条目（待校准）：%s「%s」', source_id, keyword)
    return [], 'partial', f'{message}{where}{note}', True


def _extract_rows(tab, source_id, keyword, related=None, build=None):
    """轮询抽取：SPA 站内容迟渲染（脉脉实测可达 20 秒+），按「抽到条目」轮询而不是傻等。
    每轮之间按站点配置小步滚动补懒加载；高频连击的间隔由 EXTRACT_GAP 控制。
    related/build 默认是讨论站口径（公司名包含 + 评价行）；名录站传入自己的判定与行构造。
    返回 (行, 最后一轮的原始卡片)：名录站在零命中时还要拿原始卡片做主页复核兜底。"""
    spec = SITES[source_id]
    js = spec['js'] % repr(spec['link_re']) if '%s' in spec['js'] else spec['js']
    related = related or (lambda item: _name_in(keyword, f"{item.get('title', '')} {item.get('text', '')}"))
    build = build or (lambda item: _review_row(source_id, keyword, item.get('title', ''),
                                               item.get('href', ''), item.get('text', '')))
    rows, items = [], []
    for attempt in range(EXTRACT_ATTEMPTS):
        items = [item for item in (tab.run_js(js) or []) if isinstance(item, dict)]
        rows = [build(item) for item in items if related(item)]
        # 名录站是服务端直出：卡片已经在了却无一命中，再等三轮也只是原地重抽。
        if rows or (items and spec.get('company_page')):
            break
        if attempt + 1 < EXTRACT_ATTEMPTS:
            collectors._sleep(EXTRACT_GAP)
            if spec.get('scroll'):
                try:
                    tab.run_js('window.scrollBy(0, 1500)')
                except Exception:
                    pass
    return rows, items


def _squash_tags(text):
    """把连排的短行并成一行。标签云类的节（热招岗位工资、薪酬档位）在 innerText 里一行一个词，
    四十来个词能把一条资料撑得很高；连续三个及以上、每个不超过六个字的行用「、」连起来，
    零星的短行保持原样，免得把「经营状态： 开业」这类成对的行也粘到一起。"""
    out, run = [], []

    def flush():
        if len(run) >= 3:
            out.append('、'.join(run))
        else:
            out.extend(run)
        run.clear()

    for line in text.split('\n'):
        if not line:
            continue
        if len(line) <= 6:
            run.append(line)
        else:
            flush()
            out.append(line)
    flush()
    return '\n'.join(out)


def _read_company_page(tab, source_id, keyword, url, strict=False):
    """深读一家公司主页 → 分节的企业信息行。读不到正文、或页面自报的身份与检索词对不上
    （跳到了别家）都返回空列表，由调用方决定口径。strict=True 时只认严格档（品牌核心完整
    出现在显示名/登记名里）：它用于「检索卡无一命中、拿站点首条来试」的兜底，证据要更硬。"""
    tab.get(url, timeout=25)
    _gated(tab)
    page = tab.run_js(COMPANY_SECTIONS_JS)
    if not isinstance(page, dict):
        return []
    site = str(page.get('site_name') or '').strip()
    legal = str(page.get('legal_name') or '').strip()
    core = _brand_core(keyword)
    related = (_name_in(core, f'{site} {legal}') if strict
               else _directory_match(keyword, site, legal))
    if not (site or legal) or not related:
        logger.info('名录主页与检索词对不上，跳过：%s「%s」显示名=%s 登记名=%s', source_id, keyword, site, legal)
        return []
    subject = legal or site
    identity = (f'站点显示名「{site}」，工商登记名「{legal}」；' if site and legal
                else f'主体「{subject}」；')
    rows = []
    for section in page.get('sections') or []:
        if not isinstance(section, dict):
            continue
        heading = str(section.get('title') or '').strip() or '其他信息'
        text = _squash_tags(str(section.get('text') or '').strip())
        if not text:
            continue
        if len(text) < MERGE_SECTION_CHARS and rows:
            rows[-1]['text'] += f'\n【{heading}】{text}'
            continue
        rows.append(_profile_row(source_id, keyword, f'{subject} · {heading}', url,
                                 f'【{heading}】\n{text}', subject=identity))
    return rows[:MAX_PAGE_SECTIONS]


def _collect_directory(tab, source_id, keyword, data_dir):
    """公司名录站（职友集）的完整流：名录卡 + 按站点排序深读前几家主页。

    深读对象取**站点相关度排序**靠前的命中卡，而不是「名字恰好包含检索词」的那张：站点的
    排序已经把目标主体排在前面（涂鸦智能：杭州涂鸦信息技术有限公司在前，牡丹江同名家在后），
    沿用站点顺序就不会读错主体。检索卡无一命中时拿站点首条去读，但页面自报的显示名必须完整
    含检索词才收（字节跳动 → 北京抖音信息服务有限公司，显示名就是「字节跳动」）。
    一次有界深读：不翻页、不重试；主页撞墙时名录卡照常落库，页面留在前台交人工。
    """
    name = SIGNAL_SOURCES[source_id]['name']

    def card_row(item):
        registered = str(item.get('title') or '').strip()
        return _profile_row(source_id, keyword, f'{registered} · 名录卡', item.get('href'),
                            item.get('text'), subject=f'登记名「{registered}」；')

    cards, items = _extract_rows(
        tab, source_id, keyword,
        related=lambda item: _directory_match(keyword, item.get('title', ''), item.get('text', '')),
        build=card_row)
    cards = cards[:MAX_REVIEWS]
    rows = list(cards)
    targets = [card['url'] for card in cards[:DEEP_READ_PAGES]]
    strict = False
    if not targets and items:
        targets = [str(items[0].get('href') or '')]
        strict = True
    pages, unread = 0, 0
    for url in targets:
        if not url:
            continue
        try:
            page_rows = _read_company_page(tab, source_id, keyword, url, strict=strict)
        except (_LoginWall, _Blocked):
            if not rows:
                raise  # 手里没有任何材料：交给外层按标准口径报需要登录/验证并留页。
            logger.warning('名录主页被拦（名录卡保留）：%s「%s」%s', source_id, keyword, url)
            return rows, 'needs_verification', (
                f'{name}检索完成：「{keyword}」命中 {len(cards)} 张名录卡，但公司主页要求人工校验或登录，'
                f'主页内容本轮未采；已把该页留在项目浏览器前台，请处理后重试本来源。'), True
        except Exception:
            unread += 1
            logger.warning('名录主页读取失败（跳过这一家）：%s %s', source_id, url, exc_info=True)
            continue
        if page_rows:
            pages += 1
            rows.extend(page_rows)
        elif not strict:
            # 页面打开了却一节没落：身份与检索词对不上（跳到了别家）或页面结构变了——如实计数，
            # 不让「命中 N 张卡」把没读到的主页悄悄吞掉。
            unread += 1
    if not rows:
        return _calibration_partial(
            source_id, tab, data_dir, keyword,
            reason=(f'{name}已打开检索页，站点返回 {len(items)} 个结果，但没有与「{keyword}」名称相关的公司：'
                    f'多为品牌名与工商登记名毫无字面关联，可换成登记名重试，或直接在项目浏览器里核对，'))
    detail = f'「{keyword}」命中 {len(cards)} 张名录卡'
    if pages:
        detail += f'，深读 {pages} 家公司主页'
    if unread:
        detail += f'（{unread} 家主页未读到有效内容，已跳过）'
    return rows, 'completed', (f'{name}检索完成：{detail}，收录企业信息快照 {len(rows)} 条'
                               '（见「公司资料库」页，来源类型选「网络」）。'), False


def _collect_search_cards(source_id):
    """看准/知乎/小红书/脉脉/高德的讨论检索流与职友集名录流共用的工厂：开检索页 → 闸门 → 各走各的抽取。"""

    def flow(tab, keyword, on_status=None, data_dir=None):
        spec = SITES[source_id]
        name = SIGNAL_SOURCES[source_id]['name']
        tab.get(spec['search'](spec['query'](keyword)), timeout=25)
        # 高德是地图应用：页面框架载荷带 unauthorized/access denied 样板字段（非风控），
        # 只按真质询词判；其余站点维持登录墙+全表风控口径。
        blocked = ('验证码', '滑块', '拖动', '安全校验', '请完成验证', '异常流量') if source_id == 'amap_web' else None
        _gated(tab, blocked_markers=blocked)
        if spec.get('company_page'):
            # 名录站（职友集）：检索卡只是摘要，公司主页才是主体内容，交给名录流深读。
            return _collect_directory(tab, source_id, keyword, data_dir)
        rows, _ = _extract_rows(tab, source_id, keyword)
        if source_id == 'amap_web':
            # 名称+地址的 POI 面板是地点身份不是评价：只有带「N 分/评论 N」的块才算材料，
            # 且正文必须注明消费者/访客口径，不许冒充员工评价。
            rows = [row for row in rows if re.search(r'\d(\.\d)?\s*分|评论\s*\d+', row['text'])]
            for row in rows:
                row['text'] = ('（高德地图 POI 口径：这是地点评分与到访者评论，不是员工评价。）\n'
                               + row['text'])
        rows = rows[:MAX_REVIEWS]
        if not rows:
            if source_id == 'amap_web':
                # 高德零条目＝该地点没有评分/评论内容（多数纯办公场所如此），不是解析失败。
                return [], 'completed', (f'{name}检索完成：该地点未见评分/评论条目'
                                         '（多数公司无 POI 评价属正常，不构成任何结论）。'), False
            return _calibration_partial(source_id, tab, data_dir, keyword)
        note = ('（POI 口径，非员工评价）' if source_id == 'amap_web'
                else '（逐条原文见「公司资料库」页，来源类型选「自述」）')
        return rows, 'completed', f'{name}检索完成：收集到 {len(rows)} 条评价材料{note}。', False

    return flow


def _collect_douyin(tab, keyword, on_status=None, data_dir=None):
    """抖音流：复用面经通道实测过的瀑布流解析（EXTRACT_CARDS_JS + 小步增量滚动）。
    材料只取卡片可见信息（标题/作者/互动数）；完整口播文案需经面经通道下载转写，不在本源。
    不走 _gate 的登录墙标记：抖音常在内容可见时仍挂登录提示，误判墙会把能读的页挡掉；
    沿面经通道的零卡片口径判登录（douyin.search 同款）。"""
    from .. import douyin
    source_id = 'douyin_web'
    name = SIGNAL_SOURCES[source_id]['name']
    tab.get('https://www.douyin.com/search/' + quote(keyword, safe='') + '?type=general', timeout=25)
    _wait_ready(tab)
    seen, rows, idle = set(), [], 0
    for _ in range(DOUYIN_SCROLL_ROUNDS):
        fresh = 0
        for item in douyin._normalize_cards(tab.run_js(douyin.EXTRACT_CARDS_JS)):
            if item['aweme_id'] in seen:
                continue
            seen.add(item['aweme_id'])
            fresh += 1
            if len(rows) < MAX_REVIEWS and _name_in(keyword, f"{item['title']} {item['author']}"):
                rows.append(_review_row(source_id, keyword, item['title'], item['url'],
                                        f'作者：{item["author"]}；点赞 {item["digg_count"]}；'
                                        f'类型：{item["kind"] or "未知"}（卡片可见信息，非完整口播文案）。'))
        if len(rows) >= MAX_REVIEWS:
            break
        if fresh:
            idle = 0
        else:
            idle += 1
            if idle >= 4:
                break
        tab.run_js('window.scrollBy(0, 1600)')
        collectors._sleep(1.0)
    if not rows:
        # 零卡片 = 登录墙/验证页（douyin.search 同口径）；有卡片但都对不上公司名按待校准上报。
        if not seen:
            _activate(tab)
            raise _LoginWall()
        return _calibration_partial(source_id, tab, data_dir, keyword)
    return rows, 'completed', f'{name}检索完成：收集到 {len(rows)} 条视频口碑材料（卡片可见信息）。', False


SOCIAL_SITES = tuple(SITES) + ('douyin_web',)


def _flow_for(source_id):
    if source_id == 'douyin_web':
        return _collect_douyin
    return _collect_search_cards(source_id)


SOCIAL_FLOWS = {source: _flow_for(source) for source in SOCIAL_SITES}
