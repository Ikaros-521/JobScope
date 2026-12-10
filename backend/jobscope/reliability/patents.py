"""Google Patents 免费检索接口（公司专利信号，2026-12-09 实测校准）。

口径与边界：
- patents.google.com/xhr/query 免登录、免验证码，返回 JSON；total_num_results 是**专利族计数**
  （Google Patents 按同族去重），不是国知局公布公告的逐件件数——数值口径差异必须写进证据文本。
- assignee:"精确名" 绑定申请人、country=CN 限定中国文档、after=filing:YYYYMMDD 按申请日切近三年；
  站名匹配是精确文本，公司短名/关联主体与登记名不一致时会少计或漏计，口径见证据。
- 类型分项（发明/实用新型/外观）：接口的类型过滤参数实测不可用，首页清单的公告号后缀
  （A/U/S/B）仅供人工判读，不折算进信号 value。
- 网络：国内网络不可直连 patents.google.com，且 DNS 解析黑洞不受 HTTP 超时约束（实测直连
  尝试可无限挂死请求线程）——因此**不做直连尝试**，一律经代理：优先 JOBSCOPE_PATENT_PROXY，
  未设置时默认本机 http://127.0.0.1:10808。两次请求间固定停手，与项目浏览器采集同一纪律：
  不重试绕限流。

同规则的国知局公布公告来源（cnipa，浏览器通路）因瑞数反爬当前 suspended，见 sources.py；
两源产出同一条 patent_activity 规则，采集一次即出信号。
"""
import logging
import os
import time
from datetime import date, timedelta
from urllib.parse import quote

from .collectors import _outcome
from .rubric import RULES

logger = logging.getLogger(__name__)

ENDPOINT = 'https://patents.google.com/xhr/query'
# 本地代理默认值（Clash 混合端口同口讲 HTTP 与 SOCKS）；环境变量可覆盖。
DEFAULT_PROXY = 'http://127.0.0.1:10808'
PROXY_ENV = 'JOBSCOPE_PATENT_PROXY'
REQUEST_GAP = 2.0
TIMEOUT = 20
MAX_BYTES = 2_000_000
LISTING_LIMIT = 10


def _proxy_chain():
    """访问通道：显式配置优先，否则本机默认代理。不做直连（DNS 黑洞可无限挂死，见模块注释）。"""
    override = os.environ.get(PROXY_ENV, '').strip()
    return [override or DEFAULT_PROXY]


def _query_url(expression, filing_after=''):
    params = f'q={quote(expression)}&country=CN'
    if filing_after:
        params += f'&after=filing:{filing_after}'
    return f'{ENDPOINT}?url={quote(params, safe="")}'


def _applicants(identity):
    """→ (登记名, 申请人清单, 是否已确认主体)。

    identity 是实体 dict（repository.resolve_company 形状）或纯字符串（旧调用/测试：
    视作未确认裸名）。申请人 = 工商登记名 + 用户确认的关联申请人（patent_applicants）：
    分公司专利常登记在母公司等关联主体名下，GP assignee 无信用代码可对，归属只能用户
    显式确认——宽匹配发现候选噪音极大（实测能捞出外国大学），绝不自动归属。
    名字去引号（会破坏检索表达式）、截断 120，申请人去重保序。
    """
    if isinstance(identity, str):
        entity, name = {}, identity
    else:
        entity = identity or {}
        name = str(entity.get('name') or '')
    name = name.replace('"', '').strip()[:120]
    applicants = []
    for item in [name, *(entity.get('patent_applicants') or [])]:
        text = str(item or '').replace('"', '').strip()[:120]
        if text and text not in applicants:
            applicants.append(text)
    confirmed = bool(str(entity.get('credit_code') or '').strip())
    return name, applicants, confirmed


def _fetch(url, proxy):
    import httpx

    kwargs = dict(timeout=TIMEOUT, follow_redirects=False, trust_env=True)
    if proxy:
        kwargs['proxy'] = proxy
    with httpx.Client(**kwargs) as client:
        response = client.get(url, headers={'User-Agent': 'Mozilla/5.0'})
        response.raise_for_status()
        if len(response.content) > MAX_BYTES:
            raise ValueError('来源响应超过上限')
        return response.json()


def _parse(payload):
    """→ (total, 首页清单 [(标题, 公告号, 申请日)])。计数缺失按解析失败处理，不猜。"""
    results = (payload or {}).get('results') or {}
    total = results.get('total_num_results')
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError('接口未返回有效命中计数')
    cluster = (results.get('cluster') or [{}])[0]
    items = []
    for entry in (cluster.get('result') or [])[:LISTING_LIMIT]:
        patent = entry.get('patent') or {}
        title = str(patent.get('title') or '').strip()
        number = str(patent.get('publication_number') or '').strip()
        filed = str(patent.get('filing_date') or '').strip()
        if title or number:
            items.append((title, number, filed))
    return total, items


def _draft(value, url, text):
    """同 collectors._signal 的形状，但 source_class='platform'：Google Patents 是公开
    商业检索平台，不是官方登记渠道；platform 可独立支撑维度分（models.SOLO_EVIDENCE）。"""
    spec = RULES['patent_activity']
    return dict(rule='patent_activity', dimension=spec.dimension, value=value, unit=spec.unit,
                source_class='platform', observed_at=date.today().isoformat(), url=url, text=text)


def collect(identity, on_status=None):
    """两口径两请求：全量（country=CN）→ 近三年（after=filing:三年前）。

    申请人集 = 工商登记名 + 用户确认的关联申请人（见 _applicants）：多申请人 OR 并集
    一条查询（2026-12-10 实测 OR 语法可用），专利族口径按同族去重，母子主体同挂一件
    专利不会重复计数。

    全量检索失败 → failed（含直连与代理两侧的错误摘要）；近三年失败 → 降级 scale-only
    partial（信号照常落库，句子切换「仅规模口径」变体，不报取不到的数字）。
    """
    keyword, applicants, confirmed = _applicants(identity)
    if not keyword:
        return _outcome('failed', '请先确定要查询公司名称。')
    base_url = _query_url(' OR '.join(f'assignee:"{name}"' for name in applicants))
    base_payload, proxy_used, throttled, errors = None, None, False, []
    for proxy in _proxy_chain():
        try:
            base_payload = _fetch(base_url, proxy)
            proxy_used = proxy
            break
        except Exception as exc:
            response = getattr(exc, 'response', None)
            code = getattr(response, 'status_code', None) if response is not None else None
            throttled = throttled or code in (429, 503)
            errors.append(f'{proxy}: {type(exc).__name__}')
            logger.info('Google Patents 经 %s 访问失败: %s', proxy, exc)
    if base_payload is None:
        if throttled:
            # 429/503 是 Google 的限流页（2026-12-09 实测触发过）：代理与通路都没问题，
            # 换个出口或稍后重试即可，不该引导用户去修代理。
            return _outcome('failed', 'Google 检索被限流（HTTP 429/503）：本出口 IP 请求过密。'
                            '稍后重试，或换一个代理出口（环境变量 JOBSCOPE_PATENT_PROXY）后再采集。')
        return _outcome('failed', 'Google Patents 接口无法访问（已尝试：' + '；'.join(errors)
                        + '）。patents.google.com 需经代理访问：请确认本机代理可用，或用环境变量 '
                        + f'{PROXY_ENV} 指定代理地址后重试。')
    try:
        total, items = _parse(base_payload)
    except ValueError as exc:
        return _outcome('failed', f'Google Patents 返回结构异常（{exc}），本轮未采集。')
    if total <= 0:
        if confirmed:
            related = f'与已确认关联申请人（{"、".join(applicants[1:])}）' if len(applicants) > 1 else ''
            return _outcome('completed', f'Google Patents 按确认主体工商登记名「{keyword}」{related}'
                            '在中国专利文档里精确匹配 0 条：这是登记名口径的真 0，不是岗位侧简称偏差。'
                            '若专利登记在其他关联主体（如母公司）名下，先确认关联申请人'
                            '（对话里给出主体全名，或 POST /api/companies/{公司名}/patent-applicants）后重采，'
                            '本轮不产出专利信号。')
        return _outcome('completed', f'Google Patents 按申请人精确匹配「{keyword}」在中国专利文档里命中 0 条；'
                        '申请人名与登记名不一致、或该公司没有中国专利文档时都会 0 命中，'
                        '不构成正面或负面结论，本轮不产出专利信号。')

    three_years_ago = (date.today() - timedelta(days=3 * 365 + 1)).strftime('%Y%m%d')
    recent_total, recent_ok = None, False
    try:
        if on_status:
            on_status('近三年检索')
        time.sleep(REQUEST_GAP)
        recent_total, _recent_items = _parse(_fetch(_query_url(
            ' OR '.join(f'assignee:"{name}"' for name in applicants), three_years_ago), proxy_used))
        recent_ok = True
    except Exception:
        logger.exception('Google Patents 近三年口径检索失败「%s」', keyword)

    value = {'total': total}
    if recent_ok:
        value['recent_3y'] = recent_total
    listing = '\n'.join(f'- {number}（{filed} 申请）：{title}' for title, number, filed in items) or '（首页未返回清单）'
    via = f'经代理 {proxy_used}'
    searched = '、'.join(f'「{name}」' for name in applicants)
    union_note = ('多申请人 OR 并集检索，按专利族去重、不会因母子主体同挂一件专利而重复计数；'
                  if len(applicants) > 1 else '')
    text = (f'Google Patents 按申请人精确匹配 {searched} 检索中国专利文档（country=CN）：命中 {total} 条。'
            f'{union_note}计数是专利族口径（Google Patents 按同族去重），与国知局公布公告的逐件计数不同；'
            '申请人按登记名精确文本匹配，短名或关联主体与登记名不一致时会少计。')
    if recent_ok:
        text += f'近三年（{three_years_ago[:4]} 年起申请）命中 {recent_total} 条。'
    else:
        text += '近三年口径本轮未取到。'
    text += f'接口{via}访问。首页清单（按相关性，公告号尾缀 A/U/S/B 对应公布/实用新型/外观/授权）：\n{listing}'
    draft = _draft(value, base_url, text)
    if not recent_ok:
        return _outcome('partial', f'Google Patents 命中 {total} 条（近三年口径未取到，已按全量口径落信号）。', [draft])
    return _outcome('completed', f'Google Patents 命中 {total} 条，其中近三年 {recent_total} 条。', [draft])
