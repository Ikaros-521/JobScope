"""社交舆情渠道的浏览器采集流：评价原文进证据，本模块一条信号都不产。

七个渠道（看准网/职友集/知乎/小红书/脉脉/高德/抖音）都只把页面可见的评价材料逐条存成
`kind='web_review'` 的证据行，由 `collection.collect_source` 落库；条数由本地统计
（`local.py` → employee_review_sample）聚出，方向判断由 `reviews_llm` 手动提炼——原文、
计数、判断三层分开，任何一层都不许把「读到的评价」直接变成「公司的分数」。

纪律与 `collectors.py` 同源：一次有界检索、固定间隔、不重试、不绕验证；登录墙/风控页
留在项目浏览器里交人工处理。诚实状态（2026-12-10 首版）：除抖音瀑布流复用已实测的面经
解析外，**各站卡片选择器均未经真实页面校准**，`sources.py` 里对应来源保持
`needs_verification`；首跑未解析到条目时把页面快照写进 `data_dir/debug/<source>-last.html`
并如实报 partial，按快照校正后再摘掉该状态——与 qcc_web 上线时同一纪律。

软身份闸门：公司名录类（看准/职友集/高德）与讨论检索类（知乎/小红书/脉脉/抖音）的卡片
都按「公司名（去空白）出现在标题或正文」过滤，对不上的卡片不落证据；检索词写进证据
正文，AI 舆情提炼与人工溯源都能看出这批材料的口径是关键词检索，可能含同名主体。
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote

from .collectors import _Blocked, _LoginWall, _activate, _capture, _gate, _sleep, _wait_ready
from .sources import SIGNAL_SOURCES

logger = logging.getLogger(__name__)

# 每源单次采集的条目上限：评价材料够提炼用即可，逐条都是整行证据，多而无益。
MAX_REVIEWS = 10
# 抖音瀑布流的小步滚动轮上限（同 douyin.search 口径但更保守：单页够用，不深翻）。
DOUYIN_SCROLL_ROUNDS = 8
# 卡片抽取前等 SPA 渲染的秒数。
RENDER_WAIT = 2.5

# 通用卡片抽取（company_lookup.CARDS_JS 同款锚点走查）：按各站链接特征匹配 a[href]，
# 向上找文本足够的父容器，整卡 innerText 作为材料正文。不依赖 hash class，待校准的
# 只有各站 link_re 与卡片文本的实际版式。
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

# 高德地图：POI 搜索结果不是链接卡片，按「含评分/评论数特征的叶子文本块」抽取。
AMAP_CARDS_JS = (
    "return (() => { const out = []; const seen = new Set();"
    " const marker = /\\d(\\.\\d)?\\s*分|评论\\s*\\d+|评分/;"
    " document.querySelectorAll('div,section,li').forEach(node => {"
    "  try {"
    "   const text = (node.innerText || '').trim();"
    "   if (text.length < 30 || text.length > 600 || !marker.test(text)) return;"
    "   let leaf = true;"
    "   for (const child of node.children) {"
    "    const inner = (child.innerText || '').trim();"
    "    if (inner.length > 30 && marker.test(inner)) { leaf = false; break; }"
    "   }"
    "   if (!leaf) return;"
    "   if (seen.has(text)) return;"
    "   seen.add(text);"
    "   out.push({href: location.href,"
    "    title: text.split('\\n')[0].slice(0, 120),"
    "    text: text.slice(0, 1500)});"
    "  } catch (e) {}"
    " });"
    " return out; })()"
)

# 各站检索配置：link_re 只圈「站内内容/公司页」链接，query 给讨论类渠道追加口碑问法。
SITES = {
    'kanzhun_web': dict(link_re=r'kanzhun\.com/firm/', query=lambda kw: kw),
    'jobui_web': dict(link_re=r'jobui\.com/company/', query=lambda kw: kw),
    'zhihu_web': dict(link_re=r'zhihu\.com/(question|answer|p)/', query=lambda kw: kw + ' 怎么样'),
    'xiaohongshu_web': dict(link_re=r'/(explore|discovery/item)/', query=lambda kw: kw),
    'maimai_web': dict(link_re=r'maimai\.cn/(company|web)/', query=lambda kw: kw),
}
SEARCH_URLS = {
    'kanzhun_web': lambda kw: 'https://www.kanzhun.com/search/?keyword=' + quote(kw),
    'jobui_web': lambda kw: 'https://www.jobui.com/search?keyword=' + quote(kw),
    'zhihu_web': lambda kw: 'https://www.zhihu.com/search?type=content&q=' + quote(kw),
    'xiaohongshu_web': lambda kw: 'https://www.xiaohongshu.com/search_result?keyword=' + quote(kw),
    'maimai_web': lambda kw: 'https://maimai.cn/web/search_fill?keyword=' + quote(kw),
    'amap_web': lambda kw: 'https://www.amap.com/search?query=' + quote(kw),
}


def _norm(text):
    """卡片匹配用的归一：去所有空白后大小写不敏感；公司名匹配只做包含，不做模糊。"""
    return re.sub(r'\s+', '', str(text or '')).casefold()


def _name_in(keyword, haystack):
    k, h = _norm(keyword), _norm(haystack)
    return bool(k) and k in h


def _review_row(source_id, keyword, title, url, body):
    """评价材料行的唯一产出口径：字段名与信号草案同构并带 review 标记，`collection.collect_source`
    认到标记就把这行按 web_review 证据落库而不是当信号。正文必须写明渠道与检索词口径。"""
    name = SIGNAL_SOURCES[source_id]['name']
    return dict(review=True, rule='', dimension='', value={}, unit='', source_class='employee',
                observed_at='', collected_at='', source=source_id, url=str(url or ''),
                title=str(title or '')[:200] or f'{keyword} · {name}材料',
                text=(f'【{name}·评价材料】检索词「{keyword}」；材料来自关键词检索，可能包含'
                      f'同名主体或无关内容。\n标题：{str(title or "")[:200]}\n{str(body or "").strip()[:2000]}'))


def _gated(tab):
    """统一闸门 + 前台顶起：检测到登录墙/风控就把页面顶到项目浏览器前台再抛，交人工处理。"""
    html = _wait_ready(tab)
    try:
        _gate(html, tab.url)
    except (_LoginWall, _Blocked):
        _activate(tab)
        raise
    return html


def _calibration_partial(source_id, tab, data_dir, keyword, note=''):
    """零条目 ≠ 采集成功：选择器未校准时如实报 partial 并留快照，供按页校正。"""
    snapshot = _capture(data_dir, source_id, tab)
    name = SIGNAL_SOURCES[source_id]['name']
    where = f'快照已存 {snapshot}。' if snapshot else '（快照写入失败，可直接在项目浏览器里查看该页。）'
    message = (f'{name}页面已打开，但未解析到与「{keyword}」相关的评价条目：选择器待按真实页面'
               f'校准，{where}{note}')
    logger.warning('社交评价零条目（待校准）：%s「%s」', source_id, keyword)
    return [], 'partial', message, True


def _collect_search_cards(source_id):
    """看准/职友集/知乎/小红书/脉脉共用流的工厂：开检索页 → 闸门 → 抽卡片 → 按公司名过滤。"""

    def flow(tab, keyword, on_status=None, data_dir=None):
        spec = SITES[source_id]
        name = SIGNAL_SOURCES[source_id]['name']
        tab.get(SEARCH_URLS[source_id](spec['query'](keyword)), timeout=25)
        _gated(tab)
        _sleep(RENDER_WAIT)
        items = tab.run_js(CARDS_JS % repr(spec['link_re'])) or []
        rows = [_review_row(source_id, keyword, item.get('title', ''), item.get('href', ''), item.get('text', ''))
                for item in items if isinstance(item, dict)
                and _name_in(keyword, f"{item.get('title', '')} {item.get('text', '')}")]
        rows = rows[:MAX_REVIEWS]
        if not rows:
            return _calibration_partial(source_id, tab, data_dir, keyword)
        return rows, 'completed', f'{name}检索完成：收集到 {len(rows)} 条评价材料（原文见证据库）。', False

    return flow


def _collect_amap(tab, keyword, on_status=None, data_dir=None):
    """高德流：POI 评分与评论摘录。地图评论是消费者/访客口径不是员工评价，正文写明。"""
    source_id = 'amap_web'
    name = SIGNAL_SOURCES[source_id]['name']
    tab.get(SEARCH_URLS[source_id](keyword), timeout=25)
    _gated(tab)
    _sleep(RENDER_WAIT)
    items = tab.run_js(AMAP_CARDS_JS) or []
    rows = []
    for item in items:
        if not isinstance(item, dict) or not _name_in(keyword, str(item.get('text', ''))):
            continue
        rows.append(_review_row(source_id, keyword, item.get('title', ''), item.get('href', ''),
                                '（高德地图 POI 口径：这是地点评分与到访者评论，不是员工评价。）\n'
                                + str(item.get('text', ''))))
    rows = rows[:MAX_REVIEWS]
    if not rows:
        return _calibration_partial(source_id, tab, data_dir, keyword,
                                    note='多数公司（尤其纯办公场所）在高德没有评价条目，检索不到属正常。')
    return rows, 'completed', f'{name}检索完成：收集到 {len(rows)} 条地点评分/评论材料（POI 口径，非员工评价）。', False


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
        _sleep(1.0)
    if not rows:
        # 零卡片 = 登录墙/验证页（douyin.search 同口径）；有卡片但都对不上公司名按待校准上报。
        if not seen:
            _activate(tab)
            raise _LoginWall()
        return _calibration_partial(source_id, tab, data_dir, keyword)
    return rows, 'completed', f'{name}检索完成：收集到 {len(rows)} 条视频口碑材料（卡片可见信息）。', False


SOCIAL_SITES = (*SITES, 'amap_web', 'douyin_web')


def _flow_for(source_id):
    if source_id == 'douyin_web':
        return _collect_douyin
    if source_id == 'amap_web':
        return _collect_amap
    return _collect_search_cards(source_id)


SOCIAL_FLOWS = {source: _flow_for(source) for source in SOCIAL_SITES}
