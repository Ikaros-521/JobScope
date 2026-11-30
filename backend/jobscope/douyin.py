"""抖音面经视频采集：项目浏览器被动监听搜索/详情 XHR，只读不仿。

纪律同 boss_import：绝不代用户发请求——搜索与详情响应都是用户可见的浏览器页面
自己发出的，这里只接住页面自身的 XHR 包（`/aweme/v1/web/search/item` 搜索结果、
`/aweme/v1/web/aweme/detail` 视频详情）；需要登录/验证码时把窗口顶到前台交人工
处理，不自动重试。播放地址取 detail 的 play_addr（`/playwm/`→`/play/` 去水印，
LX_DataHunter 已验证链路），视频文件用会话 Cookie+Referer 流式拉取——与读页面
同属「读」，不构成对站点的主动写操作。
"""
import logging
import time
from urllib.parse import quote

from . import browser
from .connectors import loads_payload

logger = logging.getLogger(__name__)

LISTEN_SEARCH = '/aweme/v1/web/search/item'
LISTEN_DETAIL = '/aweme/v1/web/aweme/detail'
MAX_CANDIDATES = 40
DEFAULT_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
              ' (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')


def _result(status, message='', **extra):
    """面经采集的 result 形状：connectors.result 是岗位/证据专用形状，不复用。"""
    return dict(status=status, message=message, candidates=extra.get('candidates') or [], path=extra.get('path') or '')


def _parse_search_payload(payload):
    """搜索响应包 → 候选清单（纯函数，可测）。缺失字段宽松兜底，aweme_id 是硬门槛。"""
    if not isinstance(payload, dict):
        return []
    out = []
    for item in payload.get('aweme_list') or []:
        if not isinstance(item, dict):
            continue
        aweme_id = str(item.get('aweme_id') or '')
        if not aweme_id.isdigit():
            continue
        video = item.get('video') or {}
        statistics = item.get('statistics') or {}
        desc = str(item.get('desc') or '').strip()
        out.append(dict(
            aweme_id=aweme_id,
            title=desc[:200] or '（无标题）',
            desc=desc[:1000],
            author=str((item.get('author') or {}).get('nickname') or '')[:100],
            duration_sec=int(video.get('duration') or 0) // 1000,
            digg_count=int(statistics.get('digg_count') or 0),
            url=f'https://www.douyin.com/video/{aweme_id}',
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


def search(keyword, limit=15, *, data_dir=None, progress=None):
    """关键词搜索抖音视频：搜索页 XHR 被动收包 + 滚动触发下一页，返回候选清单。

    登录墙/验证码 = 无任何结果包，窗口顶到前台提示人工处理；收到的包一律保留
    已读内容，不算失败（同 browser._extend_* 的口径）。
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
    if not browser._lock.acquire(blocking=False):
        return _result('backoff', '浏览器任务正在运行，请等待完成。')
    tab = None
    candidates = []  # 异常兜底要保留已读候选，提到 try 外
    try:
        from DrissionPage import Chromium
        with browser.session_lock(data_dir) as acquired:
            if not acquired:
                return _result('backoff', '另一个进程正在使用项目浏览器。')
            tab = Chromium(f'127.0.0.1:{port}').new_tab()
            seen, idle_rounds = set(), 0
            tab.listen.start(LISTEN_SEARCH)
            tab.get('https://www.douyin.com/search/' + quote(keyword, safe='') + '?type=general', timeout=25)
            for _ in range(12):
                # DrissionPage 4.1.1.4 超时返回 False（不是 None），必须按真值判断；
                # browser._listen / _extend_listen_pages 的既有口径同为 if not packet。
                packet = tab.listen.wait(timeout=15, raise_err=False)
                if packet:
                    idle_rounds = 0
                    for item in _parse_search_payload(loads_payload(packet.response.body)):
                        if item['aweme_id'] not in seen:
                            seen.add(item['aweme_id'])
                            candidates.append(item)
                    if progress:
                        try:
                            progress(len(candidates))
                        except Exception:
                            pass
                else:
                    idle_rounds += 1
                    if idle_rounds >= 2:
                        break  # 连续两轮超时视为到底
                if len(candidates) >= limit:
                    break
                # 滚动触发下一页；页与页之间留出间隔，避免高频连击触发风控。
                tab.run_js('window.scrollTo(0, document.documentElement.scrollHeight)')
                time.sleep(1.2)
            if not candidates:
                browser._front(tab)
                return _result('needs_login', '未收到搜索结果。请在项目浏览器中登录抖音；若出现验证码请手动完成后再试。')
            logger.info('抖音搜索完成：%s 候选=%s', keyword, len(candidates))
            return _result('completed', f'抖音搜索完成：共 {len(candidates)} 条候选。',
                                 candidates=candidates[:limit])
    except Exception:
        # 中途异常（页面改版/单包解析失败等）：已收到的候选照常保留（同 browser
        # _extend_* 的「保留已读不算失败」口径），一条没收到的才按硬失败报。
        logger.exception('抖音搜索失败：%s', keyword)
        if candidates:
            return _result('completed', f'抖音搜索部分完成：共 {len(candidates)} 条候选（中途异常，已保留已读）。',
                                 candidates=candidates[:limit])
        return _result('failed', '抖音搜索失败；请确认项目浏览器仍在运行且已登录抖音。')
    finally:
        if tab is not None:
            try:
                tab.listen.stop()
            except Exception:
                pass
        browser._lock.release()


def fetch_video(aweme_id, out_path, *, data_dir=None):
    """打开视频页接住 detail 包拿播放直链，流式下载到 out_path。返回 result 字典。"""
    aweme_id = str(aweme_id or '').strip()
    if not aweme_id.isdigit():
        return _result('failed', '视频标识无效。')
    port, error = _connect(data_dir)
    if error:
        return error
    if not browser._lock.acquire(blocking=False):
        return _result('backoff', '浏览器任务正在运行，请等待完成。')
    tab = None
    try:
        import httpx
        from DrissionPage import Chromium
        with browser.session_lock(data_dir) as acquired:
            if not acquired:
                return _result('backoff', '另一个进程正在使用项目浏览器。')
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
        browser._lock.release()
