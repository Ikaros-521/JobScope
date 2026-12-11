"""社交舆情渠道的浏览器采集流：评价原文进证据，本模块一条信号都不产。

七个渠道（看准网/职友集/知乎/小红书/脉脉/高德/抖音）都只把页面可见的评价材料逐条存成
`kind='web_review'` 的证据行，由 `collection.collect_source` 落库；条数由本地统计
（`local.py` → employee_review_sample）聚出，方向判断由 `reviews_llm` 手动提炼——原文、
计数、判断三层分开，任何一层都不许把「读到的评价」直接变成「公司的分数」。

纪律与 `collectors.py` 同源：一次有界检索、固定间隔、不重试、不绕验证；登录墙/风控页
留在项目浏览器里交人工处理。

校准状态（2026-12-10 按项目浏览器真实页面逐站核对）：
- 知乎/小红书/脉脉/高德：检索与解析已按当日真实 DOM 校准（回放样本见各 JS 注释）。
  知乎走查加深拿回答摘要；小红书按 section 卡片收、排除非笔记链接；脉脉是文本块流
  （作者·身份+正文+互动数，无逐条链接），渲染慢需轮询抽取；高德多为单 POI 面板，
  只在有评分/评论内容时落材料。
- 职友集：/company/search/ 与 /search 均已死（404，用户 2026-12-10 实测反馈）；现行公司
  检索换成首页「找公司」表单目标 /cmp?keyword=，httpx 实测 200 带 20 张公司卡（卡片文本
  约 370 字，CARDS_JS 四层上溯正好落进 company-content-box）。该站有 IP 级风控（早前
  验证码页 tips/valid.php），撞验证码时按闸门顶前台交人工，过验证后再采。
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

# 职友集公司主页深读（2026-12-11 实测校准）：主页整页可见文本约 8~9k 字，含公司概况
# （性质/规模/成立/行业/全称）、人气排名、荣誉、工资分布、研发需求、招聘趋势、新闻与
# 在招岗位；导航杂讯在前 ~200 字，主体信息密集，切片 4000 交给 _review_row（行预算再截 2000）。
COMPANY_PAGE_JS = (
    "return (() => { const text = ((document.body && document.body.innerText) || '').trim();"
    " return {title: (document.title || '').trim(), text: text.slice(0, 4000)}; })()"
)

# 各站检索配置：query 给讨论类渠道追加口碑问法；2026-12-10 按真实页面核对
# （脉脉 search_fill 与职友集 /company/search/、/search 均为 404，已换成下方可用路径；
# 职友集现行公司检索是首页「找公司」表单的目标 /cmp?keyword=，2026-12-10 实测 200、
# 每页 20 张公司卡，卡片含规模/成立/招聘/工资/性质/业务/荣誉摘要）。
# company_page=True（2026-12-11，用户反馈「搜到了但不点进具体公司」）：搜索卡只是名录
# 摘要，收完卡再深读第一家命中的公司主页各收一条整页材料。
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


def _review_row(source_id, keyword, title, url, body):
    """评价材料行的唯一产出口径：字段名与信号草案同构并带 review 标记，`collection.collect_source`
    认到标记就把这行按 web_review 证据落库而不是当信号。正文必须写明渠道与检索词口径。"""
    name = SIGNAL_SOURCES[source_id]['name']
    return dict(review=True, rule='', dimension='', value={}, unit='', source_class='employee',
                observed_at='', collected_at='', source=source_id, url=str(url or ''),
                title=str(title or '')[:200] or f'{keyword} · {name}材料',
                text=(f'【{name}·评价材料】检索词「{keyword}」；材料来自关键词检索，可能包含'
                      f'同名主体或无关内容。\n标题：{str(title or "")[:200]}\n{str(body or "").strip()[:2000]}'))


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


def _calibration_partial(source_id, tab, data_dir, keyword, note=''):
    """零条目 ≠ 采集成功：选择器未校准时如实报 partial 并留快照，供按页校正。"""
    snapshot = _capture(data_dir, source_id, tab)
    name = SIGNAL_SOURCES[source_id]['name']
    where = f'快照已存 {snapshot}。' if snapshot else '（快照写入失败，可直接在项目浏览器里查看该页。）'
    message = (f'{name}页面已打开，但未解析到与「{keyword}」相关的评价条目：选择器待按真实页面'
               f'校准，{where}{note}')
    logger.warning('社交评价零条目（待校准）：%s「%s」', source_id, keyword)
    return [], 'partial', message, True


def _extract_rows(tab, source_id, keyword):
    """轮询抽取：SPA 站内容迟渲染（脉脉实测可达 20 秒+），按「抽到条目」轮询而不是傻等。
    每轮之间按站点配置小步滚动补懒加载；高频连击的间隔由 EXTRACT_GAP 控制。"""
    spec = SITES[source_id]
    js = spec['js'] % repr(spec['link_re']) if '%s' in spec['js'] else spec['js']
    rows = []
    for attempt in range(EXTRACT_ATTEMPTS):
        items = tab.run_js(js) or []
        rows = [_review_row(source_id, keyword, item.get('title', ''), item.get('href', ''), item.get('text', ''))
                for item in items if isinstance(item, dict)
                and _name_in(keyword, f"{item.get('title', '')} {item.get('text', '')}")]
        if rows:
            break
        if attempt + 1 < EXTRACT_ATTEMPTS:
            collectors._sleep(EXTRACT_GAP)
            if spec.get('scroll'):
                try:
                    tab.run_js(f'window.scrollBy(0, 1500)')
                except Exception:
                    pass
    return rows


def _collect_search_cards(source_id):
    """看准/职友集/知乎/小红书/脉脉/高德共用流的工厂：开检索页 → 闸门 → 轮询抽取 → 公司名过滤。"""

    def flow(tab, keyword, on_status=None, data_dir=None):
        spec = SITES[source_id]
        name = SIGNAL_SOURCES[source_id]['name']
        tab.get(spec['search'](spec['query'](keyword)), timeout=25)
        # 高德是地图应用：页面框架载荷带 unauthorized/access denied 样板字段（非风控），
        # 只按真质询词判；其余站点维持登录墙+全表风控口径。
        blocked = ('验证码', '滑块', '拖动', '安全校验', '请完成验证', '异常流量') if source_id == 'amap_web' else None
        _gated(tab, blocked_markers=blocked)
        rows = _extract_rows(tab, source_id, keyword)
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
        extra = ''
        if spec.get('company_page'):
            # 职友集深读（2026-12-11）：搜索卡是名录摘要，进第一家命中的公司主页再收一条
            # 整页材料（概况/排名/荣誉/工资分布/招聘/新闻）。一次有界深读：不翻页、不重试；
            # 深读页撞墙不整源失败——卡片材料已到手，页面已被闸门顶到前台交人工。
            try:
                tab.get(rows[0]['url'], timeout=25)
                _gated(tab)
                page = tab.run_js(COMPANY_PAGE_JS)
                text = str(page.get('text') or '').strip() if isinstance(page, dict) else ''
                if len(text) >= 200:
                    rows.insert(0, _review_row(source_id, keyword,
                                               str(page.get('title') or rows[0]['title']),
                                               tab.url, f'【公司主页深读】{text}'))
                    rows = rows[:MAX_REVIEWS]
                    extra = '，并深读首家命中公司主页 1 条'
                else:
                    logger.warning('职友集公司主页深读未取到正文：%s', tab.url)
            except (_LoginWall, _Blocked):
                extra = '；公司主页深读遇验证，已跳过（页面留在项目浏览器待人工处理）'
                logger.warning('职友集公司主页深读被拦（保留检索卡材料）：%s', tab.url)
            except Exception:
                extra = '；公司主页深读未完成，已跳过'
                logger.warning('职友集公司主页深读失败（保留检索卡材料）', exc_info=True)
        note = ('（POI 口径，非员工评价）' if source_id == 'amap_web'
                else '（逐条原文见「公司资料库」页，来源类型选「自述」）')
        return rows, 'completed', f'{name}检索完成：收集到 {len(rows)} 条评价材料{extra}{note}。', False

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
