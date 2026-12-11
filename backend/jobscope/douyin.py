"""抖音面经视频采集：项目浏览器读页面（搜索 DOM 抽取 + 详情 XHR 拦截），只读不仿。

纪律同 boss_import：绝不代用户发请求。搜索是纯 DOM 抽取——综合搜索首屏由 SSR
直出、翻页也只是 DOM 追加（2026-11-30 实测抓包全程无搜索 API XHR，XHR 拦截拿
不到任何东西），瀑布流卡片 `id=waterfall_item_<aweme_id>` 用结构+内容特征定位，
不依赖 hash class；翻页靠小步增量滚动（一次滚到底只补一批）。视频下载走视频页
自身的 `/aweme/v1/web/aweme/detail` XHR 拦截取播放直链（`/playwm/`→`/play/` 去
水印，LX_DataHunter 已验证链路），文件用会话 Cookie+Referer 流式拉取——与读页
面同属「读」。需要登录/验证码时窗口顶到前台交人工处理，不自动重试。
"""
import logging
import re
import time
from urllib.parse import quote

from . import browser
from .browser_queue import OTHER_PROCESS_MESSAGE, QueueExit
from .connectors import loads_payload

logger = logging.getLogger(__name__)

LISTEN_DETAIL = '/aweme/v1/web/aweme/detail'
MAX_CANDIDATES = 40
DEFAULT_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
              ' (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')

# 卡片抽取：结构+内容特征定位。行序大致是 [类型标记(图文/时长)] 点赞数 标题#话题
# @作者 · 日期；点赞是纯数字（可带 万/w），时长形如 00:45，作者以 @ 开头。
EXTRACT_CARDS_JS = (
    "return (() => { const out = [];"
    " document.querySelectorAll('div[id^=\"waterfall_item_\"]').forEach(card => {"
    "  const id = (card.id || '').replace('waterfall_item_', '');"
    "  if (!/^\\d+$/.test(id)) return;"
    "  const link = card.querySelector('a[href*=\"/video/\"]') || card.querySelector('a[href*=\"/note/\"]');"
    "  const lines = (card.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);"
    "  let author = '', digg = '', title = '', label = '';"
    "  for (const line of lines) {"
    "   if (line.startsWith('@')) author = line;"
    "   else if (/^(\\d+(\\.\\d+)?)([万wW]|)$/.test(line)) digg = line;"
    "   else if (/^\\d{1,2}:[0-5]\\d(:[0-5]\\d)?$/.test(line)) label = line;"
    "   else if (line === '图文' || line === '直播回放') label = line;"
    "   else if (!title && line.length > 3 && !line.startsWith('·')) title = line;"
    "  }"
    "  out.push({aweme_id: id, title: title || '(无标题)', author: author.replace(/^@/, ''),"
    "   digg: digg, label: label, href: link ? link.href : ''});"
    " });"
    " return out; })()"
)


def _result(status, message='', **extra):
    """面经采集的 result 形状：connectors.result 是岗位/证据专用形状，不复用。"""
    return dict(status=status, message=message, candidates=extra.get('candidates') or [], path=extra.get('path') or '')


def _parse_count(text):
    """卡片上的点赞数 → int：'1013'→1013，'1.2万'→12000，'850w'→8500000，其它→0。"""
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([万wW]?)', str(text or '').strip())
    if not match:
        return 0
    value = float(match.group(1))
    unit = match.group(2)
    if unit == '万' or unit.lower() == 'w':
        value *= 10000
    return int(value)


def _normalize_cards(items):
    """页面抽取的原始卡片 → 候选清单（纯函数，可测）。kind 推断进 duration/url：
    有 /video/ 链接或时长标记 = 视频；/note/ 链接或「图文」标记 = 图文（无语音可转）。"""
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        aweme_id = str(item.get('aweme_id') or '')
        if not aweme_id.isdigit():
            continue
        href = str(item.get('href') or '')
        label = str(item.get('label') or '')
        kind = 'video' if '/video/' in href else ('note' if '/note/' in href else '')
        duration_sec = 0
        parts = label.split(':')
        if len(parts) in (2, 3) and all(part.isdigit() for part in parts):
            values = [int(part) for part in parts]
            duration_sec = values[-1] + values[-2] * 60 + (values[0] * 3600 if len(parts) == 3 else 0)
            kind = 'video'
        elif label == '图文':
            kind = 'note'
        title = str(item.get('title') or '').strip()
        out.append(dict(
            aweme_id=aweme_id,
            title=title[:200] or '(无标题)',
            desc=title[:1000],
            author=str(item.get('author') or '')[:100],
            duration_sec=duration_sec,
            digg_count=_parse_count(item.get('digg')),
            kind=kind,
            url=href or f'https://www.douyin.com/video/{aweme_id}',
        ))
    return out


def _pick_play_url(payload):
    """详情响应包 → 播放直链（纯函数，可测）：play_addr → h264 → bit_rate 逐级回退。"""
    video = ((payload or {}).get('aweme_detail') or {}).get('video') or {}
    candidates = []
    for key in ('play_addr', 'play_addr_h264'):
        candidates.append(video.get(key) or {})
    for rate in video.get('bit_rate') or []:
        if isinstance(rate, dict):
            candidates.append(rate.get('play_addr') or {})
    for addr in candidates:
        for url in addr.get('url_list') or []:
            if isinstance(url, str) and url.startswith('http'):
                # /playwm/ 是带水印入口，替换成 /play/ 即无水印直链（实测有效）。
                return url.replace('/playwm/', '/play/', 1)
    return ''


def _connect(data_dir, source='douyin'):
    """项目浏览器连接或自动拉起；返回 (port, error_result)。"""
    if not browser._has_driver() or not browser._chrome():
        return None, _result('unsupported', browser.status(data_dir)['message'])
    port = browser._connection(data_dir)
    if not port:
        started = browser.start(data_dir, source)
        port = browser._connection(data_dir)
        if not port:
            return None, _result('needs_login', started.get('message') or '请先启动项目浏览器并登录抖音。')
    return port, None


def search(keyword, limit=15, *, data_dir=None, progress=None, turn=None):
    """关键词搜索抖音视频：搜索页 DOM 抽取 + 增量滚动翻页，返回候选清单。

    turn：排队进度回调（browser_queue.task_progress 的返回值），带任务记录的调用方传入。

    综合搜索首屏 SSR 直出、翻页也只是 DOM 追加（实测无搜索 API XHR 可拦），
    所以每轮小步滚动后重读瀑布流卡片并按 aweme_id 去重合并；连续多轮滚动没有
    新卡片视为到底。页面无任何卡片 = 登录墙/验证码/页面没开出来，窗口顶前台
    交人工处理；中途异常保留已读候选（同 browser._extend_* 的口径）。
    """
    keyword = str(keyword or '').strip()[:100]
    if not keyword:
        return _result('failed', '请输入搜索关键词。')
    try:
        limit = max(1, min(int(limit), MAX_CANDIDATES))
    except (TypeError, ValueError):
        return _result('failed', '采集数量必须是整数。')
    port, error = _connect(data_dir)
    if error:
        return error
    tab = None
    candidates = []  # 异常兜底要保留已读候选，提到 try 外
    try:
        from DrissionPage import Chromium
        # 浏览器被占用就排队（先来后到），排到上限仍没轮到才回 backoff。
        with browser.session_turn(data_dir, label=f'抖音搜索「{keyword}」', **(turn or {})) as acquired:
            if not acquired:
                return _result('backoff', OTHER_PROCESS_MESSAGE)
            tab = Chromium(f'127.0.0.1:{port}').new_tab()
            seen, idle_rounds = set(), 0
            tab.get('https://www.douyin.com/search/' + quote(keyword, safe='') + '?type=general', timeout=25)
            for _ in range(40):
                fresh = 0
                for item in _normalize_cards(tab.run_js(EXTRACT_CARDS_JS)):
                    if item['aweme_id'] not in seen:
                        seen.add(item['aweme_id'])
                        candidates.append(item)
                        fresh += 1
                if progress and candidates:
                    try:
                        progress(len(candidates))
                    except Exception:
                        pass
                if len(candidates) >= limit:
                    break
                if fresh:
                    idle_rounds = 0
                else:
                    # 首屏未渲染完（hydration）也会走到这里，多等几轮再判到底。
                    idle_rounds += 1
                    if idle_rounds >= 6:
                        break
                # 增量滚动触发翻页：一次滚到底实测只补一批，小步滚动才持续追加；
                # 轮与轮之间留出间隔，避免高频连击触发风控。
                tab.run_js('window.scrollBy(0, 1600)')
                time.sleep(1.0)
            if not candidates:
                browser._front(tab)
                return _result('needs_login', '搜索页没有出现任何结果卡片。请在项目浏览器中登录抖音；若出现验证码请手动完成后再试。')
            logger.info('抖音搜索完成：%s 候选=%s', keyword, len(candidates))
            return _result('completed', f'抖音搜索完成：共 {len(candidates)} 条候选。',
                                 candidates=candidates[:limit])
    except QueueExit as exc:
        # 排队超时（backoff）或被取消（cancelled）：没轮到，一条都没读。
        return _result(exc.status, str(exc))
    except Exception:
        # 中途异常（页面改版/单轮抽取失败等）：已收到的候选照常保留（同 browser
        # _extend_* 的「保留已读不算失败」口径），一条没收到的才按硬失败报。
        logger.exception('抖音搜索失败：%s', keyword)
        if candidates:
            return _result('completed', f'抖音搜索部分完成：共 {len(candidates)} 条候选（中途异常，已保留已读）。',
                                 candidates=candidates[:limit])
        return _result('failed', '抖音搜索失败；请确认项目浏览器仍在运行且已登录抖音。')
    finally:
        if tab is not None:
            try:
                tab.close()
            except Exception:
                pass


def fetch_video(aweme_id, out_path, *, data_dir=None):
    """打开视频页接住 detail 包拿播放直链，流式下载到 out_path。返回 result 字典。"""
    aweme_id = str(aweme_id or '').strip()
    if not aweme_id.isdigit():
        return _result('failed', '视频标识无效。')
    port, error = _connect(data_dir)
    if error:
        return error
    tab = None
    try:
        import httpx
        from DrissionPage import Chromium
        # 浏览器被占用就排队（先来后到），排到上限仍没轮到才回 backoff。
        with browser.session_turn(data_dir, label='下载抖音视频') as acquired:
            if not acquired:
                return _result('backoff', OTHER_PROCESS_MESSAGE)
            tab = Chromium(f'127.0.0.1:{port}').new_tab()
            tab.listen.start(LISTEN_DETAIL)
            tab.get(f'https://www.douyin.com/video/{aweme_id}', timeout=25)
            packet = tab.listen.wait(timeout=20, raise_err=False)
            url = _pick_play_url(loads_payload(packet.response.body)) if packet else ''
            if not url:
                browser._front(tab)
                return _result('needs_verification', '未收到视频详情。请在项目浏览器中确认已登录抖音并可打开该视频。')
            cookies = '; '.join(f"{item.get('name')}={item.get('value')}"
                                for item in (tab.cookies(all_domains=True) or []) if item.get('name'))
            headers = {'User-Agent': str(tab.user_agent or DEFAULT_UA),
                       'Referer': 'https://www.douyin.com/', 'Cookie': cookies}
            out_path.parent.mkdir(parents=True, exist_ok=True)
            # CDN 可能 302；trust_env=False 与 browser._connection 同口径，不读代理环境变量。
            with httpx.Client(timeout=60, follow_redirects=True, trust_env=False) as client:
                with client.stream('GET', url, headers=headers) as response:
                    response.raise_for_status()
                    with out_path.open('wb') as sink:
                        for chunk in response.iter_bytes():
                            sink.write(chunk)
            if not out_path.is_file() or out_path.stat().st_size < 1024:
                return _result('failed', '视频下载内容异常（文件过小），可能被风控拦截。')
            logger.info('抖音视频下载完成：%s → %s', aweme_id, out_path.name)
            return _result('completed', '视频下载完成。', path=str(out_path))
    except QueueExit as exc:
        # 排队超时（backoff）或被取消（cancelled）：没轮到，下载没开始。
        return _result(exc.status, str(exc))
    except Exception:
        logger.exception('抖音视频下载失败：%s', aweme_id)
        return _result('failed', '视频下载失败；请稍后重试或手动确认该视频可在项目浏览器中播放。')
    finally:
        if tab is not None:
            try:
                tab.listen.stop()
                tab.close()
            except Exception:
                pass
