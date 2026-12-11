"""Shared OpenAI Chat Completions / Anthropic Messages transport."""
import logging
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit, urlunsplit

import httpx

from .reasoning import body_for, default_level

logger = logging.getLogger(__name__)

# complete()/stream_complete() 的瞬时错误有界重试（2026-12-05）：429/5xx/网络异常最多
# 重试 TRANSIENT_RETRY_MAX 次，退避尊重 Retry-After（封顶 TRANSIENT_RETRY_CAP）。
# 流式仅在尚未发出任何增量时重试——已流出的内容重发会拼出重复文本。Agent 轮次
# （tool_turn/stream_turn）在循环层有自己的分策重试，不走这里的兜底。
# 2026-11 生产库信号抽取 16 次失败中可归类的为 502 网关 / 输出触顶 / 超时，
# 均为此处有界退避可吸收的瞬时错误（当时 29 个调用点各自裸奔、一次即失败）。
TRANSIENT_RETRY_MAX = 2
TRANSIENT_RETRY_BASE = 0.5
TRANSIENT_RETRY_CAP = 6.0

# 进程级共享连接池（2026-12-08 去等待）：此前每次模型调用新建 httpx.Client 再销毁，
# Agent 一轮 5~15 次工具轮累计 0.3~4s 纯 TCP/TLS 握手开销。Client 线程安全、可并发
# 复用；keepalive 拉长到 60s 覆盖 Agent 轮间间隔；超时逐请求覆盖（各调用点 timeout 不同）。
_SHARED_CLIENT: httpx.Client | None = None
_SHARED_CLIENT_LOCK = threading.Lock()


def _shared_client():
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None:
        with _SHARED_CLIENT_LOCK:
            if _SHARED_CLIENT is None:
                _SHARED_CLIENT = httpx.Client(
                    follow_redirects=False, trust_env=False,
                    limits=httpx.Limits(max_connections=64, max_keepalive_connections=16,
                                        keepalive_expiry=60.0))
    return _SHARED_CLIENT


def _transient_failure(exc):
    """429/5xx/网络层异常视为瞬时；其余 4xx 是确定性失败，重试只会原样再炸。"""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _transient_delay(retries, exc):
    delay = min(TRANSIENT_RETRY_BASE * (2 ** retries), TRANSIENT_RETRY_CAP)
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            retry_after = float(exc.response.headers.get('retry-after') or 0)
        except (TypeError, ValueError):
            retry_after = 0
        if retry_after > 0:
            delay = max(delay, min(retry_after, TRANSIENT_RETRY_CAP))
    return delay

# 上游嫌 max_tokens 超限的 400 里，真实上限写在响应体措辞中（2026-11-21 复盘 400：渠道填 256000、
# Z.ai 真实上限 131072，报错原因全在 body 里而旧日志不带 body，排障卡壳）。
_CAP_PATTERNS = (
    re.compile(r'at most (\d+)'),                                # OpenAI 系：supports at most 16384 completion tokens
    re.compile(r'限制数值范围\[1,\s*(\d+)\]'),                    # Z.ai 系：限制数值范围[1,131072]
    re.compile(r'max(?:imum)?[ _-]?(?:output|completion)?[ _-]?tokens?[^\d]{0,40}(\d{3,})', re.I),
)
# complete() 钳制重试时记下的实测输出上限：(端点, 模型) -> 上限；渠道测试据此回写渠道配置。
learned_caps = {}

# 用量台账挂点：create_app 挂上 UsageLedger（见 usage_ledger.py）；未挂（纯函数用例、脚本）时
# 下面四个辅助全部是空操作，调用点不必关心有没有台账。
usage_sink = None
# 本线程内模型调用的归属（会话 id）：worker 挂 use_config 的同一处挂上，台账才能按会话回看。
_usage_trace = ContextVar('jobscope_usage_trace', default=None)


@contextmanager
def usage_trace(**fields):
    """把本线程内的模型调用归属到某个会话（台账 conversation_id 列）。"""
    token = _usage_trace.set(fields)
    try:
        yield
    finally:
        _usage_trace.reset(token)


def _caller_feature():
    """发起这次模型调用的功能：传输层之外第一层调用帧的「模块.函数」（如 interview.review_segment）。

    台账据此按功能回看响应速度。取直接调用传输层的那一帧——35 个调用点不必各自报备，新增功能
    自动归属；共享助手（chat.answer_question 等）归在助手自己的函数下。
    """
    frame = sys._getframe(1)
    while frame is not None and os.path.basename(frame.f_code.co_filename) == 'model_transport.py':
        frame = frame.f_back
    if frame is None:
        return ''
    parts = frame.f_globals.get('__name__', '').split('.')
    return '.'.join(parts[1:] if parts[:1] == ['jobscope'] else parts) + '.' + frame.f_code.co_name


def _reasoning_level(config):
    """本次调用实际生效的推理档位键（与 _apply_reasoning 并入请求体的那一档同解）；渠道没配档位返回 ''。"""
    mapping = config.get('reasoning') or {}
    if not isinstance(mapping, dict) or not mapping:
        return ''
    level = config.get('reasoning_level')
    return level if level in mapping else default_level(mapping, config.get('reasoning_default') or '')


def _usage_fields(config, purpose):
    trace = _usage_trace.get() or {}
    return dict(channel_id=config.get('saved_channel_id') or '', model=config.get('model') or '',
                purpose=purpose, conversation_id=trace.get('conversation_id') or '',
                feature=_caller_feature(), reasoning=_reasoning_level(config))


def _failure_reason(exc):
    """台账 error 列：一个机器可读的失败短码。只取状态码与异常类别——上游响应体、密钥都不落库。"""
    if isinstance(exc, httpx.HTTPStatusError):
        return f'http {exc.response.status_code}'
    if isinstance(exc, httpx.TimeoutException):
        return 'timeout'
    if isinstance(exc, httpx.HTTPError):
        return 'transport'
    if isinstance(exc, OutputLimitError):
        return 'output_limit'
    return 'invalid'


def _outcome(clock, output_chars, status, error):
    """台账一行的观测部分：计时三列、输出与推理字数、结局与原因。"""
    if clock is None:
        return dict(status=status, error=error[:60], output_chars=output_chars)
    return dict(timing=clock.fields(), status=status, error=error[:60],
                output_chars=clock.output_chars if output_chars is None else output_chars,
                reasoning_chars=clock.reasoning_chars)


def _usage_open(config, purpose):
    """流式调用被上游受理：先记一笔请求。返回回填句柄；没挂台账或写失败返回 None。"""
    if usage_sink is None:
        return None
    try:
        return usage_sink.open(**_usage_fields(config, purpose))
    except Exception:
        # 台账是旁路：写不进去只记日志，绝不让一次成功的模型调用因记账失败而报废。
        logger.warning('用量台账写入失败（不影响本次调用）purpose=%s', purpose, exc_info=True)
        return None


def _usage_close(handle, usage, *, clock=None, output_chars=None, status='ok', error=''):
    if handle is None:
        return
    try:
        usage_sink.close(handle, usage, **_outcome(clock, output_chars, status, error))
    except Exception:
        logger.warning('用量台账回填失败（不影响本次调用）', exc_info=True)


def _usage_record(config, purpose, usage, *, clock=None, output_chars=None, status='ok', error=''):
    """非流式调用、以及没被上游受理的流式轮次：请求与结局一次记全。"""
    if usage_sink is None:
        return
    try:
        usage_sink.record(**_usage_fields(config, purpose), usage=usage if isinstance(usage, dict) else None,
                          **_outcome(clock, output_chars, status, error))
    except Exception:
        logger.warning('用量台账写入失败（不影响本次调用）purpose=%s', purpose, exc_info=True)


class _CallClock:
    """一次模型调用的墙钟观测（台账的计时与字数列由此而来）。只做计时和计数，任何方法都不抛。

    first_token：上游出了第一个增量（含推理）；first_text：第一段可见正文。两者之差就是
    「推理先行」的时长——思考模型正文迟迟不出，用户等的是这一段。
    """

    def __init__(self):
        self.started = time.perf_counter()
        self.first_token = self.first_text = None
        self.output_chars = self.reasoning_chars = 0

    def token(self):
        if self.first_token is None:
            self.first_token = time.perf_counter()

    def text(self, piece):
        self.token()
        if piece and self.first_text is None:
            self.first_text = time.perf_counter()
        self.output_chars += len(piece)

    def reasoning(self, piece):
        if piece:
            self.token()
            self.reasoning_chars += len(piece)

    def tool(self, piece):
        if piece:
            self.token()
            self.output_chars += len(piece)

    def fields(self):
        """台账的三个计时列（毫秒，自请求发出起算）；没到的刻度为 None。"""
        def ms(mark):
            return None if mark is None else int((mark - self.started) * 1000)
        return dict(first_token_ms=ms(self.first_token), first_text_ms=ms(self.first_text),
                    duration_ms=int((time.perf_counter() - self.started) * 1000))


def parse_max_tokens_cap(message, requested=None):
    """从上游错误体解析 max_tokens 数值上限；识别不出、或命中的只是我们刚发值的回显时返回 None。"""
    if not message:
        return None
    for pattern in _CAP_PATTERNS:
        for match in pattern.finditer(message):
            value = int(match.group(1))
            if value == requested or not 256 <= value <= 2_000_000:
                continue
            return value
    return None


def remember_cap(config, cap):
    key = (endpoint(config['url'], config.get('protocol', 'openai')), str(config.get('model', '')))
    learned_caps[key] = min(cap, learned_caps.get(key, cap))


def learned_cap(config):
    return learned_caps.get((endpoint(config['url'], config.get('protocol', 'openai')), str(config.get('model', ''))))


def _status_detail(exc):
    """HTTPStatusError 的响应体（截断）：400/429 的真实原因都在 body 里，日志必须带出来。"""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            return (exc.response.text or '')[:600]
        except Exception:
            return ''
    return ''


def _log_call(config, purpose, max_tokens):
    """DEBUG 明细：模型/协议/端点/参数。凭证（key）永不进日志。"""
    logger.debug('模型调用[%s] model=%s protocol=%s endpoint=%s max_tokens=%s timeout=%s',
                 purpose, config.get('model'), config.get('protocol', 'openai'),
                 endpoint(config['url'], config.get('protocol', 'openai')), max_tokens)


def output_budget(config, default):
    """单次调用输出上限：渠道级用户自定义（max_output_tokens）优先，未设用调用点语义默认。

    现代模型上下文普遍 1M、输出可达 64K-128K，硬编码小上限会截断长产出（JSON 断半路）。
    用户在设置中心渠道上按所配模型的真实输出上限填写即可全局生效。
    """
    value = config.get('max_output_tokens')
    try:
        return int(value) if value else default
    except (TypeError, ValueError):
        return default


def _log_usage(purpose, usage, *, output_chars=None):
    """每次模型调用的 token 用量（INFO：token 消耗全透明——输出额度/成本排障要看得见）。

    兼容 OpenAI/Anthropic 字段名。渠道流式没回传 usage 时不静默：落一行带输出字数
    的兜底（量级参考，非精确 token），让「这次调用烧了多少」永远有迹可查。
    同一笔记录进进程内用量聚合（_USAGE_COUNTS，/api/model-usage 可查）。
    """
    _count_usage(purpose, usage, output_chars)
    prompt = usage.get('prompt_tokens', usage.get('input_tokens')) if usage else None
    completion = usage.get('completion_tokens', usage.get('output_tokens')) if usage else None
    if prompt is None and completion is None:
        logger.info('模型调用[%s] tokens 用量未回传（渠道未提供 usage）输出≈%s 字',
                    purpose, output_chars if output_chars is not None else '?')
        return
    total = usage.get('total_tokens')
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    logger.info('模型调用[%s] tokens 输入=%s 输出=%s 总计=%s', purpose,
                prompt if prompt is not None else '?',
                completion if completion is not None else '?',
                total if total is not None else '?')


def _apply_reasoning(body, config):
    """把当前推理档位的参数片段并入请求体（见 reasoning.py）；渠道没配映射时请求体一字不变。"""
    body.update(body_for(config.get('reasoning'), config.get('reasoning_level'), config.get('reasoning_default')))
    thinking = body.get('thinking')
    budget = thinking.get('budget_tokens') if isinstance(thinking, dict) else None
    if config.get('protocol') != 'anthropic' or not isinstance(budget, int) or thinking.get('type') != 'enabled':
        return
    # Anthropic 硬性约束：max_tokens 必须大于思考预算。小输出的调用（摘要、抽取）按需抬高
    # 输出上限给推理留位，封顶仍服从渠道的输出上限；实在放不下就提前说清楚，不丢给上游报 400。
    if body.get('max_tokens', 0) <= budget:
        lifted = min(budget + 1024, output_budget(config, 32768))
        if lifted <= budget:
            raise ValueError(f'推理档位的思考预算（{budget} tokens）不小于该渠道的单次输出上限（{lifted}）：请调高渠道的最大输出或降低推理档位')
        body['max_tokens'] = lifted


# 用量聚合（2026-12-05 审计遗留）：token 消耗此前只有日志行，无任何可查的数。
# 进程内累计、按用途分桶；Agent 轮次的明细仍在 research_runs 的事件里，这里是总量视图。
_USAGE_LOCK = threading.Lock()
_USAGE_COUNTS = {}


def _count_usage(purpose, usage, output_chars):
    with _USAGE_LOCK:
        entry = _USAGE_COUNTS.setdefault(purpose, dict(calls=0, prompt_tokens=0, completion_tokens=0,
                                                       total_tokens=0, usage_missing=0, output_chars=0))
        entry['calls'] += 1
        prompt = usage.get('prompt_tokens', usage.get('input_tokens')) if usage else None
        completion = usage.get('completion_tokens', usage.get('output_tokens')) if usage else None
        if prompt is None and completion is None:
            entry['usage_missing'] += 1
            entry['output_chars'] += int(output_chars or 0)
            return
        try:
            prompt = int(prompt or 0)
            completion = int(completion or 0)
            total = usage.get('total_tokens')
            entry['prompt_tokens'] += prompt
            entry['completion_tokens'] += completion
            entry['total_tokens'] += int(total) if total is not None else prompt + completion
        except (TypeError, ValueError):
            pass  # 渠道给了非数值 usage：明细行照发，聚合跳过这笔


def usage_summary():
    """按用途返回本进程的模型调用用量聚合快照（purpose -> 计数字典的浅拷贝）。"""
    with _USAGE_LOCK:
        return {purpose: dict(counts) for purpose, counts in _USAGE_COUNTS.items()}


class OutputLimitError(ValueError):
    """Provider responded, but exhausted its output budget before final text."""


class TransportStatusError(ValueError):
    """上游返回 HTTP 错误状态：带状态码与响应体（截断），供 Agent 循环按型分策。

    全部为 ValueError 子类——现有 `except ValueError` 调用方（分析管线、旧问答等）
    行为完全不变；只有显式 import 这些子类的调用方（general_agent 错误恢复）会分流。
    """

    def __init__(self, message, *, status=None, body='', retry_after=None):
        super().__init__(message)
        self.status = status
        self.body = body
        # Retry-After 响应头（秒）；上游给出时 429/529 退避取它与指数退避的较大值。
        self.retry_after = retry_after


class RateLimitError(TransportStatusError):
    """429 限流：指数退避后有界重试通常可恢复。"""


class OverloadedError(TransportStatusError):
    """529/overloaded 过载：退避重试，连续失败切备用渠道（对话 Agent 的 fallback 语义）。"""


class ContextOverflowError(TransportStatusError):
    """400 且响应体命中上下文超长词表：本地字符估算漏了真实 token 占用，先压缩再重试。"""


# 上下文超长的 body 词表：OpenAI「context length」、Anthropic「prompt is too long /
# too many tokens」、国内网关的中文措辞都收进来；匹配在 lower() 之后做，中文原样命中。
_CONTEXT_OVERFLOW_PATTERNS = (
    'context length', 'context_length_exceeded', 'prompt is too long', 'too many tokens',
    'maximum context', '上下文长度', '上下文过长', '超出上下文', '超过上下文',
)


def classify_transport_error(exc, message):
    """把 httpx.HTTPStatusError 归类为带元数据的 TransportStatusError 子类。

    状态码优先、body 词表兜底；识别不出返回 None（调用方维持通用 ValueError 文案）。
    message 沿用调用点现有文案，保证日志与最终失败提示不变。
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    status = exc.response.status_code
    body = _status_detail(exc)
    lower = body.lower()
    retry_after = None
    try:
        raw = exc.response.headers.get('retry-after')
        retry_after = float(raw) if raw and float(raw) > 0 else None
    except (TypeError, ValueError):
        retry_after = None
    if status == 429:
        return RateLimitError(message, status=status, body=body, retry_after=retry_after)
    if status == 529 or 'overloaded' in lower:
        return OverloadedError(message, status=status, body=body, retry_after=retry_after)
    if status == 400 and any(pattern in lower for pattern in _CONTEXT_OVERFLOW_PATTERNS):
        return ContextOverflowError(message, status=status, body=body)
    return TransportStatusError(message, status=status, body=body, retry_after=retry_after)


def endpoint(url, protocol='openai', purpose='llm'):
    from .chat import validate_model_url
    parsed = urlsplit(validate_model_url(url.strip()))
    path = parsed.path.rstrip('/')
    explicit_endpoint = False
    for suffix in ('/chat/completions', '/messages', '/embeddings', '/models'):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            explicit_endpoint = True
            break
    if not path and not explicit_endpoint:
        path = '/v1'
    suffix = '/models' if purpose == 'models' else '/embeddings' if purpose == 'embedding' else '/messages' if protocol == 'anthropic' else '/chat/completions'
    return urlunsplit((parsed.scheme, parsed.netloc, path + suffix, parsed.query, parsed.fragment))


def headers(config):
    result = {'Content-Type': 'application/json'}
    if config.get('protocol') == 'anthropic':
        result['anthropic-version'] = '2023-06-01'
        if config.get('key'):
            result['x-api-key'] = config['key']
    elif config.get('key'):
        result['Authorization'] = 'Bearer ' + config['key']
    return result


def stream_complete(config, system, user, *, max_tokens=1800, temperature=None, timeout=45, on_delta=None):
    """Streaming complete(): text deltas reach on_delta as they arrive.

    Returns (content, usage) with the same semantics as complete(); the returned
    content is the full text and remains the only input to downstream validation.
    """
    from .chat import validate_model_url
    import json
    protocol = config.get('protocol', 'openai')
    body = dict(model=config['model'], messages=[dict(role='user', content=user)], max_tokens=max_tokens, stream=True)
    if protocol == 'anthropic':
        body['system'] = system
    else:
        if system:
            body['messages'].insert(0, dict(role='system', content=system))
        # OpenAI 兼容流式默认不回传用量，必须显式要——token 消耗透明靠它（主流网关均支持）。
        body['stream_options'] = {'include_usage': True}
    if temperature is not None:
        body['temperature'] = temperature
    _apply_reasoning(body, config)
    text, usage = '', {}
    finish_reason = ''
    emitted = False
    usage_handle = None
    clock = _CallClock()

    def _settle_open_usage(status='ok', error=''):
        # 开过的账就地闭合并清掉句柄（此刻还没有 usage 就按未实测记账）：失败 / 重试 / 正文不合格
        # 都不留悬空行，同一笔也不会被下一轮的时钟重复回填。
        nonlocal usage_handle
        handle, usage_handle = usage_handle, None
        if handle is not None:
            _usage_close(handle, usage, clock=clock, status=status, error=error)

    def _reject(error):
        # 连响应头都没等到 2xx 的轮次：不计配额，但留一行给「失败原因」计数——用户照样等了。
        _usage_record(config, 'complete', None, clock=clock, status='rejected', error=error)

    def _settle_or_reject(error):
        if usage_handle is None:
            _reject(error)
        else:
            _settle_open_usage('failed', error)

    def _forward(piece):
        # 已发过增量就绝不再重试整轮：重发会拼出重复文本，宁可直接失败。
        nonlocal emitted
        emitted = True
        clock.text(piece)
        if on_delta:
            on_delta(piece)

    _log_call(config, 'complete', max_tokens)
    for round_index in range(TRANSIENT_RETRY_MAX + 1):
        try:
            clock = _CallClock()  # 每轮各自计时：请求发出 → 响应头 → 逐段正文
            with _shared_client().stream('POST', validate_model_url(endpoint(config['url'], protocol)), headers=headers(config), json=body, timeout=timeout) as response:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    # 与 agent_stream 同理：先 read() 再取 body，日志才能带出 4xx 响应体。
                    try:
                        exc.response.read()
                    except Exception:
                        pass
                    logger.error('模型调用失败[stream_complete] model=%s status=%s 响应体=%s',
                                 config.get('model'), exc.response.status_code, _status_detail(exc))
                    _reject(_failure_reason(exc))
                    if round_index < TRANSIENT_RETRY_MAX and not emitted and _transient_failure(exc):
                        time.sleep(_transient_delay(round_index, exc))
                        text, usage, finish_reason = '', {}, ''
                        continue
                    _settle_open_usage('failed', _failure_reason(exc))
                    raise ValueError('模型请求失败，请检查服务配置后重试') from None
                # 台账从上游 2xx 接受时开账。上一轮若开过账，走到这里之前都已就地闭合并清掉句柄；
                # 这一句只是兜底，防止同一笔被新一轮的时钟重复回填。
                _settle_open_usage('failed', 'retry')
                usage_handle = _usage_open(config, 'complete')
                for payload in _sse_payloads(response):
                    data = json.loads(payload)
                    if protocol == 'anthropic':
                        usage = data.get('usage', usage) or usage
                        if data.get('type') == 'message_delta':
                            finish_reason = data.get('delta', {}).get('stop_reason') or finish_reason
                        if data.get('type') == 'content_block_delta':
                            delta = data.get('delta') or {}
                            if delta.get('type') == 'text_delta' and isinstance(delta.get('text'), str):
                                text += delta['text']
                                _forward(delta['text'])
                            elif delta.get('type') == 'thinking_delta' and isinstance(delta.get('thinking'), str):
                                clock.reasoning(delta['thinking'])
                    else:
                        if data.get('usage'):
                            usage = data['usage']
                        choices = data.get('choices') or []
                        if not choices:
                            continue
                        finish_reason = choices[0].get('finish_reason') or finish_reason
                        delta = choices[0].get('delta') or {}
                        if isinstance(delta.get('content'), str):
                            text += delta['content']
                            _forward(delta['content'])
                        # 推理增量不外发，但计入观测（首 token 时刻、推理字数）。
                        for key in ('reasoning_content', 'reasoning'):
                            if isinstance(delta.get(key), str):
                                clock.reasoning(delta[key])
            break
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            reason = _failure_reason(exc)
            if round_index < TRANSIENT_RETRY_MAX and not emitted:
                delay = _transient_delay(round_index, None)
                logger.warning('模型调用网络异常（%s），%.1fs 后重试[stream_complete] model=%s',
                               type(exc).__name__, delay, config.get('model'))
                time.sleep(delay)
                text, usage, finish_reason = '', {}, ''
                _settle_or_reject(reason)
                continue
            _settle_or_reject(reason)
            logger.exception('模型调用失败[stream_complete] model=%s', config.get('model'))
            raise ValueError('模型请求失败，请检查服务配置后重试') from None
        except (json.JSONDecodeError, KeyError, TypeError, IndexError):
            _settle_or_reject('invalid')
            logger.exception('模型调用失败[stream_complete] model=%s', config.get('model'))
            raise ValueError('模型请求失败，请检查服务配置后重试') from None
    if not isinstance(text, str) or not text.strip():
        truncated = finish_reason in ('max_tokens', 'length')
        _settle_open_usage('failed', 'output_limit' if truncated else 'empty')
        if truncated:
            logger.warning('模型输出触达单次上限[stream_complete] max_tokens=%s finish_reason=%s usage=%s',
                           max_tokens, finish_reason, usage)
            raise OutputLimitError('模型输出触达单次上限（max_tokens），未生成完整回答；与账户余额无关，可重试一次。')
        raise ValueError('模型返回格式无效')
    _settle_open_usage()
    _log_usage('complete', usage, output_chars=len(text))
    return text, usage


def _message_content(data, protocol):
    """非流式响应体里的正文文本；结构不对抛 ValueError / KeyError / IndexError / TypeError。"""
    if protocol == 'anthropic':
        blocks = data['content']
        if not isinstance(blocks, list) or any(not isinstance(block, dict) for block in blocks):
            raise ValueError('模型返回结构无效')
        return ''.join(block['text'] for block in blocks if block.get('type') == 'text' and isinstance(block.get('text'), str))
    return data['choices'][0]['message']['content']


def _reasoning_ate_budget(data, protocol):
    """正文为空且 finish_reason 是触顶：思考模型把输出预算全花在了推理上。结构读不出按「不是」处理。"""
    if not isinstance(data, dict):
        return False
    try:
        truncated = data.get('stop_reason') == 'max_tokens' if protocol == 'anthropic' else \
            (data.get('choices') or [{}])[0].get('finish_reason') in ('length', 'max_tokens')
        return bool(truncated) and not str(_message_content(data, protocol) or '').strip()
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return False


def complete(config, system, user, *, max_tokens=1800, temperature=None, timeout=600):
    from .chat import validate_model_url
    _log_call(config, 'complete', max_tokens)
    protocol = config.get('protocol', 'openai')
    body = dict(model=config['model'], messages=[dict(role='user', content=user)], max_tokens=max_tokens)
    if protocol == 'anthropic':
        body['system'] = system
    elif system:
        body['messages'].insert(0, dict(role='system', content=system))
    if temperature is not None:
        body['temperature'] = temperature
    _apply_reasoning(body, config)
    budget = max_tokens
    data = None
    clock = _CallClock()
    try:
        for round_index in range(TRANSIENT_RETRY_MAX + 1):
            try:
                for attempt in (1, 2):
                    body['max_tokens'] = budget
                    response = _shared_client().post(validate_model_url(endpoint(config['url'], protocol)), headers=headers(config), json=body, timeout=timeout)
                    if response.status_code >= 400:
                        # 400 常带着「max_tokens 超限」实锤：按它说的上限钳制重试一次，别整条调用失败。
                        detail = (getattr(response, 'text', '') or '')[:600]
                        cap = parse_max_tokens_cap(detail, requested=budget)
                        if attempt == 1 and response.status_code == 400 and cap and cap < budget:
                            remember_cap(config, cap)
                            logger.warning('上游拒绝 max_tokens=%s，按其上限 %s 钳制重试[model=%s]：%s',
                                           max_tokens, cap, config.get('model'), detail)
                            budget = cap
                            continue
                        # 思考模型把预算全花在推理上、正文为空，被上游包成 5xx（Z.ai "empty reply …
                        # whole output spent on reasoning"，2026-11-21 抽取管线实测）：同参数重试必然再炸，
                        # 提升预算重试一次；真实网关故障的 5xx 不带这个特征，照旧快速失败。
                        if attempt == 1 and response.status_code >= 500 and 'empty reply' in detail.lower():
                            lifted = min(max(budget * 4, 8192), output_budget(config, 32768))
                            if lifted > budget:
                                logger.warning('上游 5xx 空回复（思考耗尽预算），max_tokens %s→%s 重试一次[model=%s]：%s',
                                               budget, lifted, config.get('model'), detail)
                                budget = lifted
                                continue
                    response.raise_for_status()
                    if len(response.content) > 2000000:
                        raise ValueError('模型响应超过上限')
                    data = response.json()
                    # 思考模型把预算全花在推理上、正文为空，上游却回 200 + finish_reason=length（2026-12-11 D4：
                    # 对话记忆提取 max_tokens=600 → reasoning_tokens=600）：同参数重试必然再空，与上面
                    # 5xx「empty reply」同一套自愈——提升预算重试一次，封顶仍服从渠道的输出上限。
                    if attempt == 1 and _reasoning_ate_budget(data, protocol):
                        lifted = min(max(budget * 4, 8192), output_budget(config, 32768))
                        if lifted > budget:
                            logger.warning('模型输出触顶且正文为空（推理吃光预算），max_tokens %s→%s 重试一次[model=%s] usage=%s',
                                           budget, lifted, config.get('model'), data.get('usage'))
                            budget = lifted
                            continue
                    break
                break
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if round_index < TRANSIENT_RETRY_MAX:
                    delay = _transient_delay(round_index, None)
                    logger.warning('模型调用网络异常（%s），%.1fs 后重试[complete] model=%s',
                                   type(exc).__name__, delay, config.get('model'))
                    time.sleep(delay)
                    continue
                raise
            except httpx.HTTPStatusError as exc:
                if round_index < TRANSIENT_RETRY_MAX and _transient_failure(exc):
                    delay = _transient_delay(round_index, exc)
                    logger.warning('模型调用 HTTP %s，%.1fs 后重试[complete] model=%s',
                                   exc.response.status_code, delay, config.get('model'))
                    time.sleep(delay)
                    continue
                raise
    except (httpx.HTTPError, ValueError) as exc:
        # 没拿到可用响应（拒收 / 超时 / 连接失败）：是否计费无从得知，沿用「不计配额」的旧口径，
        # 只留一行给「失败原因」计数——用户照样等了。
        _usage_record(config, 'complete', None, clock=clock, status='rejected', error=_failure_reason(exc))
        detail = _status_detail(exc)
        logger.exception('模型调用失败[complete] model=%s%s', config.get('model'),
                         f' status={exc.response.status_code} 响应体={detail}' if detail else '')
        raise
    usage = data.get('usage') if isinstance(data, dict) else None
    try:
        content = _message_content(data, protocol)
    except (KeyError, IndexError, TypeError, ValueError):
        _usage_record(config, 'complete', usage, clock=clock, status='failed', error='invalid')
        raise ValueError('模型返回结构无效') from None
    truncated = data.get('stop_reason') == 'max_tokens' if protocol == 'anthropic' else (data.get('choices') or [{}])[0].get('finish_reason') in ('length', 'max_tokens')
    if truncated:
        # 截断一律可见：非空半截内容（如断在半路的 JSON）也打 WARNING——上层重试/软校验兜底，
        # 但排障时必须一眼看到「输出=上限」的实锤（2026-11-21 线上就是静默半截 JSON）。
        logger.warning('模型输出触达单次上限[complete] max_tokens=%s usage=%s（内容非空属截断半成品）', max_tokens, data.get('usage'))
    if not isinstance(content, str) or not content.strip():
        # 上游 200 但没有可用正文（推理吃光预算 / 空回复）：token 已经烧了，照实记账后再报错。
        _usage_record(config, 'complete', usage, clock=clock, status='failed',
                      output_chars=len(content) if isinstance(content, str) else 0,
                      error='output_limit' if truncated else 'empty')
        if truncated:
            raise OutputLimitError('模型输出触达单次上限（max_tokens），未生成完整回答；与账户余额无关，可重试一次。')
        raise ValueError('模型返回格式无效')
    _usage_record(config, 'complete', usage, clock=clock, output_chars=len(content))
    _log_usage('complete', data.get('usage') or {}, output_chars=len(content))
    return content, data.get('usage', {})


def tool_turn(config, messages, tools, *, timeout=60, max_tokens=None):
    """Canonical OpenAI messages in/out; convert native Anthropic tool blocks.

    max_tokens=None 用渠道预算默认（output_budget(config, 8000)）；Agent 循环在
    OutputLimitError 后传升级值重试（输出截断升级）。
    """
    from .chat import validate_model_url
    _log_call(config, 'agent_turn', 4096)
    import json
    protocol = config.get('protocol', 'openai')
    body = _turn_body(config, messages, tools, stream=False, max_tokens=max_tokens)
    clock = _CallClock()
    usage = None
    try:
        response = _shared_client().post(validate_model_url(endpoint(config['url'], protocol)), headers=headers(config), json=body, timeout=timeout)
        response.raise_for_status()
        if len(response.content) > 2000000:
            raise ValueError('响应超过上限')
        data = response.json()
        usage = data.get('usage', {}) if isinstance(data, dict) else None
        calls, text = [], ''
        if protocol == 'anthropic':
            for block in data['content']:
                if block['type'] == 'text':
                    text += block['text']
                elif block['type'] == 'tool_use':
                    calls.append(dict(id=block['id'], type='function', function=dict(name=block['name'], arguments=json.dumps(block['input'], ensure_ascii=False))))
        else:
            message = data['choices'][0]['message']
            text = message.get('content') or ''
            calls = message.get('tool_calls') or []
        truncated = ((data.get('stop_reason') == 'max_tokens') if protocol == 'anthropic'
                     else (data.get('choices') or [{}])[0].get('finish_reason') in ('length', 'max_tokens'))
        assistant, usage = _validate_turn(calls, text, data.get('usage', {}), truncated=truncated)
        _usage_record(config, 'agent_turn', usage, clock=clock, output_chars=_turn_chars(calls, text))
        _log_usage('agent_turn', usage, output_chars=len(text))
        return assistant, usage
    except httpx.HTTPStatusError as exc:
        _usage_record(config, 'agent_turn', None, clock=clock, status='rejected', error=_failure_reason(exc))
        logger.error('模型调用失败[agent_turn] model=%s status=%s 响应体=%s',
                     config.get('model'), exc.response.status_code, _status_detail(exc))
        message = 'Agent 模型调用失败或返回格式无效；请确认所选模型支持工具调用及当前协议。'
        raise (classify_transport_error(exc, message) or ValueError(message)) from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
        # 传输层没回（超时 / 连接失败）按「没被受理」记；上游 200 而结构或工具调用不合格是「受理后失败」。
        _usage_record(config, 'agent_turn', usage, clock=clock,
                      status='rejected' if isinstance(exc, httpx.HTTPError) else 'failed', error=_failure_reason(exc))
        logger.exception('模型调用失败[agent_turn] model=%s', config.get('model'))
        raise ValueError('Agent 模型调用失败或返回格式无效；请确认所选模型支持工具调用及当前协议。') from None


def _turn_chars(calls, text):
    """一轮工具调用的输出字数：正文 + 工具名与参数（推理字数另记，不计入）。"""
    return len(text) + sum(len(call['function']['name']) + len(call['function']['arguments']) for call in calls)


def _turn_body(config, messages, tools, *, stream, max_tokens=None):
    """Shared request body for tool turns. OpenAI messages in/out; Anthropic gets native blocks."""
    import json
    protocol = config.get('protocol', 'openai')
    budget = output_budget(config, 8000) if max_tokens is None else max_tokens
    body = dict(model=config['model'], max_tokens=budget, stream=bool(stream))
    _apply_reasoning(body, config)
    if protocol == 'anthropic':
        body['system'] = '\n'.join(m['content'] for m in messages if m['role'] == 'system')
        converted = []
        for message in messages:
            role = message['role']
            if role == 'system':
                continue
            if role == 'tool':
                role, blocks = 'user', [dict(type='tool_result', tool_use_id=message['tool_call_id'], content=message['content'])]
            elif role == 'assistant':
                blocks = [dict(type='text', text=message['content'])] if message.get('content') else []
                blocks += [dict(type='tool_use', id=call['id'], name=call['function']['name'], input=json.loads(call['function']['arguments'])) for call in message.get('tool_calls', [])]
            else:
                blocks = [dict(type='text', text=message['content'])]
            if converted and converted[-1]['role'] == role:
                converted[-1]['content'].extend(blocks)
            else:
                converted.append(dict(role=role, content=blocks))
        body.update(messages=converted, tools=[dict(name=t['name'], description=t['description'], input_schema=t['parameters']) for t in tools])
    else:
        body.update(messages=messages, tools=[dict(type='function', function=t) for t in tools])
        if stream:
            # 同 stream_complete：OpenAI 兼容流式要显式要用量，token 消耗才可记录。
            body['stream_options'] = {'include_usage': True}
    return body


def _validate_turn(calls, text, usage, truncated=False):
    """解析层只做格式与 schema 校验（ZCode 对齐）：数量不在这里截断——合法 fan-out 无上限，
    失控检测由 Agent 循环的签名熔断（同名同参连续重复）负责，硬停止只留给资源与安全边界。
    truncated=True 且没有工具调用（正文可能半截或全空）：预算被思考/长输出耗尽的实锤，
    抛 OutputLimitError 让 Agent 循环升级预算重试——与 complete() 的截断语义对齐；
    Agent 侧已流出半截时由 on_restart 重置实时气泡再重打，不会拼接两段。
    正文非空但带工具调用的截断走参数校验的自然失败路径，不在这里掺和。"""
    import json
    if not isinstance(text, str) or not isinstance(calls, list):
        raise ValueError('响应格式无效')
    if truncated and not calls:
        raise OutputLimitError('模型输出触达单次上限（max_tokens），未生成完整回答；与账户余额无关，可重试一次。')
    for call in calls:
        if not isinstance(call['id'], str) or len(call['id']) > 200 or not isinstance(call['function']['name'], str):
            raise ValueError('工具调用结构无效')
        args = call['function']['arguments']
        if not isinstance(args, str) or len(args) > 12000 or not isinstance(json.loads(args), dict):
            raise ValueError('工具参数无效或过大')
    if len({c['id'] for c in calls}) != len(calls) or (not calls and not text.strip()):
        raise ValueError('模型没有返回有效回答或工具调用')
    return dict(role='assistant', content=text[:20000] or None, **({'tool_calls': calls} if calls else {})), usage


def _sse_payloads(response):
    """Yield JSON payloads from an SSE body; stops at the [DONE] sentinel."""
    for line in response.iter_lines():
        if not isinstance(line, str):
            line = line.decode('utf-8', 'replace')
        line = line.strip()
        if not line.startswith('data:'):
            continue
        payload = line[5:].strip()
        if payload == '[DONE]':
            return
        if payload:
            yield payload


def stream_turn(config, messages, tools, *, on_delta=None, on_reasoning=None, should_stop=None, timeout=60, register_abort=None, max_tokens=None):
    """Streaming tool_turn: content and reasoning deltas go to the callbacks as they arrive.

    Returns (assistant_message, usage, reasoning) with the same message shape as tool_turn.
    should_stop is polled between chunks: when the user stops the run the stream is
    abandoned immediately; the partial turn either validates truncated or raises,
    and the caller discards the outcome either way.
    register_abort(fn) -> unregister lets the caller close this response from the
    cancelling thread, so a stop also interrupts the wait for the *next* chunk
    (thinking models can sit silent between chunks for tens of seconds).
    """
    from .chat import validate_model_url
    import json
    protocol = config.get('protocol', 'openai')
    body = _turn_body(config, messages, tools, stream=True, max_tokens=max_tokens)
    _log_call(config, 'agent_stream', 4096)
    text, reasoning, usage = '', '', {}
    finish_reason = ''
    calls, openai_calls = [], {}
    usage_handle = None
    anthropic_tools = {}
    clock = _CallClock()
    stopped = False
    try:
        with _shared_client().stream('POST', validate_model_url(endpoint(config['url'], protocol)), headers=headers(config), json=body, timeout=timeout) as response:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                # 流式响应的 body 出了 with 就读不到，且 .text 在未 read() 时抛 ResponseNotRead
                # （_status_detail 吞成空串，分类词表与排障日志双双失明）——先显式读进来。
                try:
                    exc.response.read()
                except Exception:
                    pass
                logger.error('模型调用失败[agent_stream] model=%s status=%s 响应体=%s',
                             config.get('model'), exc.response.status_code, _status_detail(exc))
                _usage_record(config, 'agent_stream', None, clock=clock, status='rejected', error=_failure_reason(exc))
                message = 'Agent 模型调用失败或返回格式无效；请确认所选模型支持工具调用及当前协议。'
                raise (classify_transport_error(exc, message) or ValueError(message)) from None
            usage_handle = _usage_open(config, 'agent_stream')

            def _abort():
                # 用户停止：另一线程关掉响应，等下一块的 iter_lines 立刻醒来。记下「是停止」，
                # 台账才不会把用户掐断记成断流。
                nonlocal stopped
                stopped = True
                response.close()

            unregister = register_abort(_abort) if register_abort else None
            try:
                for payload in _sse_payloads(response):
                    if should_stop is not None and should_stop():
                        stopped = True
                        break
                    data = json.loads(payload)
                    if protocol == 'anthropic':
                        usage = data.get('usage', usage) or usage
                        kind = data.get('type')
                        if kind == 'content_block_start':
                            block = data.get('content_block') or {}
                            if block.get('type') == 'tool_use':
                                anthropic_tools[data.get('index')] = dict(id=block.get('id'), name=block.get('name'), arguments='')
                                clock.tool(str(block.get('name') or ''))
                        elif kind == 'content_block_delta':
                            delta = data.get('delta') or {}
                            if delta.get('type') == 'text_delta' and isinstance(delta.get('text'), str):
                                text += delta['text']
                                clock.text(delta['text'])
                                if on_delta:
                                    on_delta(delta['text'])
                            elif delta.get('type') == 'thinking_delta' and isinstance(delta.get('thinking'), str):
                                reasoning += delta['thinking']
                                clock.reasoning(delta['thinking'])
                                if on_reasoning:
                                    on_reasoning(delta['thinking'])
                            elif delta.get('type') == 'input_json_delta' and isinstance(delta.get('partial_json'), str):
                                pending = anthropic_tools.get(data.get('index'))
                                if pending:
                                    pending['arguments'] += delta['partial_json']
                                    clock.tool(delta['partial_json'])
                        elif kind == 'message_delta':
                            finish_reason = data.get('delta', {}).get('stop_reason') or finish_reason
                            usage.update(data.get('usage') or {})
                    else:
                        choices = data.get('choices') or []
                        if data.get('usage'):
                            usage = data['usage']
                        if not choices:
                            continue
                        finish_reason = choices[0].get('finish_reason') or finish_reason
                        delta = choices[0].get('delta') or {}
                        if isinstance(delta.get('content'), str):
                            text += delta['content']
                            clock.text(delta['content'])
                            if on_delta:
                                on_delta(delta['content'])
                        for key in ('reasoning_content', 'reasoning'):
                            if isinstance(delta.get(key), str):
                                reasoning += delta[key]
                                clock.reasoning(delta[key])
                                if on_reasoning:
                                    on_reasoning(delta[key])
                        for item in delta.get('tool_calls') or []:
                            index = item.get('index', 0)
                            slot = openai_calls.setdefault(index, dict(id='', type='function', function=dict(name='', arguments='')))
                            if isinstance(item.get('id'), str):
                                slot['id'] = item['id']
                            function = item.get('function') or {}
                            if isinstance(function.get('name'), str):
                                slot['function']['name'] += function['name']
                                clock.tool(function['name'])
                            if isinstance(function.get('arguments'), str):
                                slot['function']['arguments'] += function['arguments']
                                clock.tool(function['arguments'])
            finally:
                if unregister:
                    unregister()
    except (httpx.HTTPError, json.JSONDecodeError, KeyError, TypeError, IndexError) as exc:
        # 不含裸 ValueError：with 内已把 HTTP 状态错误分类成 TransportStatusError 子类再抛出，
        # 这里再包一层会把类型信息抹掉（429/529/超长的分策就失效了）。分类异常按原样穿透。
        # 已开的账就地闭合（断流通常拿不到 usage，按未实测记账），不留悬空行；连响应头都没等到的
        # 记一笔 rejected。用户掐断的（stopped）不记成断流。
        if usage_handle is not None:
            _usage_close(usage_handle, usage, clock=clock, status='stopped' if stopped else 'failed', error=_failure_reason(exc))
        else:
            _usage_record(config, 'agent_stream', None, clock=clock, status='rejected', error=_failure_reason(exc))
        logger.exception('模型调用失败[agent_stream] model=%s', config.get('model'))
        raise ValueError('Agent 模型调用失败或返回格式无效；请确认所选模型支持工具调用及当前协议。') from None
    if protocol == 'anthropic':
        for slot in anthropic_tools.values():
            calls.append(dict(id=slot['id'], type='function', function=dict(name=slot['name'], arguments=slot['arguments'])))
    else:
        calls = [openai_calls[index] for index in sorted(openai_calls)]
    outcome = dict(status='stopped' if stopped else 'failed', error='stopped' if stopped else 'invalid')
    try:
        assistant, usage = _validate_turn(calls, text, usage, truncated=finish_reason in ('length', 'max_tokens'))
    except OutputLimitError:
        _usage_close(usage_handle, usage, clock=clock, status='failed', error='output_limit')
        raise
    except ValueError:
        _usage_close(usage_handle, usage, clock=clock, **outcome)
        raise
    _usage_close(usage_handle, usage, clock=clock, status='stopped' if stopped else 'ok')
    _log_usage('agent_stream', usage, output_chars=len(text))
    return assistant, usage, reasoning
