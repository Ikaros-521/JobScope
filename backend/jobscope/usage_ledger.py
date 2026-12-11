"""模型调用用量台账：每次模型调用落一行，5 小时 / 周度配额窗口据此结算。

为什么要记账：订阅制渠道的配额没有开放查询接口，JobScope 只能按「自己发出去的调用」
结算——余量 = 渠道上用户填的限额 − 台账在当前窗口内的消耗。口径是「仅本实例发出的调用」，
同一密钥在其他客户端的用量不计入，浮窗里明示，不冒充服务商后台的数字。

窗口语义：自窗口内首条调用起算、到期整窗重置（订阅制 5 小时窗的通行做法）。窗口一旦起算
不被后续调用续期，所以必须从历史顺推而不能从现在倒推——倒推会把「上一窗尾巴上的调用」
误并进当前窗（见 current_window 的用例）。

写入分两步：上游受理（响应头 2xx）即记一笔请求，流正常收尾再回填 token。用户中途停止的流
停在第一步——请求已经发出、渠道照常计费，按请求计量的配额必须算上它。

响应观测列（2026-12-11 批次 5）：每次调用另记「哪个功能发起的（feature）、用的哪档推理、等多久
出第一个 token / 第一段正文、整轮多久、出了多少字、结局如何」。没有这些，首字等待与中途慢滴
分不开，慢滴熔断的阈值和「按功能设推理档」都无从谈起。status 口径：ok=正常收尾；stopped=用户
停止；failed=上游受理后断掉或没给出可用正文（已计费）；rejected=没被受理（4xx/5xx/连接失败，
不计配额，不进分位）；open=开了账没闭合（进程中途退出）。统计见 latency_snapshot。
"""
import logging
import math
from collections import Counter
from datetime import datetime, timedelta, timezone

from .reasoning import LEVEL_LABELS
from .repository import now

logger = logging.getLogger(__name__)

FIVE_HOURS = timedelta(hours=5)
ONE_WEEK = timedelta(days=7)
# 台账只服务窗口结算与近期回看：周窗最长 7 天，留 5 倍余量足够，其余到期清掉防止无限增长。
RETENTION = timedelta(days=35)
# 起算后这么久之内不外推：窗口刚开时一两次大调用会把「燃烧速率」放大到失真。
MIN_ELAPSED = {FIVE_HOURS: timedelta(minutes=15), ONE_WEEK: timedelta(hours=2)}
UNITS = ('requests', 'tokens')
# 响应观测列（2026-12-11 批次 5）：建表语句里有，老库按这张表逐列补齐。
# 都带默认值或可空——旧行读出来就是「未观测」，不会和新行混淆。
_OBSERVATION_COLUMNS = (
    ('feature', "TEXT NOT NULL DEFAULT ''"),
    ('reasoning', "TEXT NOT NULL DEFAULT ''"),
    ('status', "TEXT NOT NULL DEFAULT ''"),
    ('error', "TEXT NOT NULL DEFAULT ''"),
    ('first_token_ms', 'INTEGER'),
    ('first_text_ms', 'INTEGER'),
    ('duration_ms', 'INTEGER'),
    ('output_chars', 'INTEGER'),
    ('reasoning_chars', 'INTEGER'),
    ('reasoning_tokens', 'INTEGER'),
)
# 台账 feature（直接调传输层的「模块.函数」）→ 界面名称。新功能不必登记，没登记的原样显示键名。
FEATURE_LABELS = {
    'chat.answer_question': '岗位 / 公司问答',
    'chat_memory.extract_memories': '对话记忆提取',
    'chat_memory.consolidate_memories': '对话记忆整理',
    'company_merge.adjudicate': '公司主体归并',
    'compress_runs.summarise_messages': '上下文压缩摘要',
    'compress_runs.refine': '上下文压缩精修',
    'experience.filter_candidates': '面经候选初筛',
    'experience.analyze_experience': '面经提炼',
    'gap_narrative.generate': '空窗期叙事',
    'general_agent._loop': '全局对话',
    'interview.build_question_plan': '面试出题计划',
    'interview.review_segment': '面试逐题点评',
    'interview.generate_reference_answer': '面试参考答案',
    'interview.generate_report': '面试复盘总评',
    'interview_runs._turn_execute': '模拟面试对话轮',
    'knowledge.chat': '知识库问答',
    'outreach.generate': '触达话术',
    'prep_plan_adjust.adjust': '备战计划调整',
    'prep_plan_llm.analyze': '备战计划生成',
    'reliability.extract.extract': '可靠性信号抽取',
    'reliability.llm_industry.collect': '行业判断',
    'reliability.reviews_llm.collect': '评价提炼',
    'research.providers.request_json': '联网检索',
    'resume_workshop.optimize_resume': '简历优化',
    'semantic._llm': '语义拆解',
    'settings._probe': '渠道连接测试',
    'transcript.label_speakers': '逐字稿说话人标注',
    'transcript.extract_qa': '逐字稿问答拆解',
    'transcript.review_question': '逐字稿逐题点评',
    'transcript.generate_retro_report': '逐字稿复盘总评',
}
STATUS_LABELS = dict(ok='正常', stopped='用户停止', failed='断流 / 无有效正文', rejected='上游拒收',
                     open='未收尾', other='早期记录（未观测）')
# 出字速度只在输出够长的调用上才有意义：几十毫秒里出十几个 token，商的噪声比信号大。
SPEED_MIN_TOKENS = 30
SPEED_MIN_MS = 500
SLOWEST_LIMIT = 6


def parse_ts(value):
    """台账时间戳（repository.now() 的 UTC ISO）→ 带时区 datetime；解析不了返回 None。"""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def token_fields(usage):
    """兼容 OpenAI（prompt/completion）与 Anthropic（input/output）字段名；缺项为 None。"""
    if not isinstance(usage, dict):
        return dict(prompt_tokens=None, completion_tokens=None, total_tokens=None, cached_tokens=None)
    prompt = usage.get('prompt_tokens', usage.get('input_tokens'))
    completion = usage.get('completion_tokens', usage.get('output_tokens'))
    total = usage.get('total_tokens')
    if total is None and isinstance(prompt, int) and isinstance(completion, int):
        total = prompt + completion
    details = usage.get('prompt_tokens_details')
    cached = details.get('cached_tokens') if isinstance(details, dict) else None
    if cached is None:
        cached = usage.get('cache_read_input_tokens')
    to_int = lambda value: value if isinstance(value, int) and not isinstance(value, bool) else None
    return dict(prompt_tokens=to_int(prompt), completion_tokens=to_int(completion),
                total_tokens=to_int(total), cached_tokens=to_int(cached))


def reasoning_tokens_of(usage):
    """渠道回传的推理 token 数（OpenAI 系放在 completion_tokens_details / output_tokens_details 里）；没回传返回 None。"""
    if not isinstance(usage, dict):
        return None
    for key in ('completion_tokens_details', 'output_tokens_details'):
        details = usage.get(key)
        value = details.get('reasoning_tokens') if isinstance(details, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


class UsageLedger:
    def __init__(self, repo):
        self.repo = repo
        with repo.connection() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS model_usage_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    channel_id TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    purpose TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    total_tokens INTEGER,
                    cached_tokens INTEGER,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    feature TEXT NOT NULL DEFAULT '',
                    reasoning TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    first_token_ms INTEGER,
                    first_text_ms INTEGER,
                    duration_ms INTEGER,
                    output_chars INTEGER,
                    reasoning_chars INTEGER,
                    reasoning_tokens INTEGER);
                CREATE INDEX IF NOT EXISTS idx_model_usage_channel_time ON model_usage_log(channel_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_model_usage_conversation ON model_usage_log(conversation_id, created_at);
            ''')
            # 改造前建的库逐列补齐（ALTER TABLE 只能加列，重复启动时已补过的跳过）。
            present = {row['name'] for row in conn.execute('PRAGMA table_info(model_usage_log)')}
            for column, declaration in _OBSERVATION_COLUMNS:
                if column not in present:
                    conn.execute(f'ALTER TABLE model_usage_log ADD COLUMN {column} {declaration}')

    def open(self, *, channel_id='', model='', purpose='', conversation_id='', feature='', reasoning='', at=None):
        """上游已受理：先记一笔请求（token 待回填）。返回行 id，供 close() 回填。"""
        if not self.repo.data_dir.exists():
            return None  # 挂着本台账的应用早已退出、数据目录已被清（测试的临时目录）：静默跳过
        with self.repo.connection() as conn:
            cursor = conn.execute(
                'INSERT INTO model_usage_log (created_at,channel_id,model,purpose,conversation_id,feature,reasoning,status) '
                'VALUES (?,?,?,?,?,?,?,?)',
                (at or now(), channel_id[:100], model[:300], purpose[:60], conversation_id[:100], feature[:100],
                 reasoning[:32], 'open'))
            return cursor.lastrowid

    def close(self, row_id, usage, *, timing=None, output_chars=None, reasoning_chars=None, status='ok', error=''):
        """流收尾：回填 token 与观测列。渠道没回传 usage 时留空——按 token 计量的窗口把它计为「未计量」。"""
        fields = token_fields(usage)
        timing = timing if isinstance(timing, dict) else {}
        with self.repo.connection() as conn:
            conn.execute(
                'UPDATE model_usage_log SET prompt_tokens=?,completion_tokens=?,total_tokens=?,cached_tokens=?,'
                'reasoning_tokens=?,first_token_ms=?,first_text_ms=?,duration_ms=?,output_chars=?,reasoning_chars=?,'
                'status=?,error=? WHERE id=?',
                (fields['prompt_tokens'], fields['completion_tokens'], fields['total_tokens'], fields['cached_tokens'],
                 reasoning_tokens_of(usage), timing.get('first_token_ms'), timing.get('first_text_ms'),
                 timing.get('duration_ms'), output_chars, reasoning_chars or 0, status or 'ok', error[:60], row_id))

    def record(self, *, channel_id='', model='', purpose='', usage=None, conversation_id='', feature='', reasoning='',
               timing=None, output_chars=None, reasoning_chars=None, status='ok', error='', at=None):
        """非流式调用（或没被上游受理的流式轮次）：一次写全（请求 + token + 观测）。"""
        row_id = self.open(channel_id=channel_id, model=model, purpose=purpose, conversation_id=conversation_id,
                           feature=feature, reasoning=reasoning, at=at)
        self.close(row_id, usage, timing=timing, output_chars=output_chars, reasoning_chars=reasoning_chars,
                   status=status, error=error)

    def prune(self, before=None):
        """清掉保留期之外的行；返回删除条数。"""
        cutoff = (before or datetime.now(timezone.utc) - RETENTION).isoformat()
        with self.repo.connection() as conn:
            return conn.execute('DELETE FROM model_usage_log WHERE created_at<?', (cutoff,)).rowcount

    def events(self, channel_id, since, until=None):
        """某渠道在 [since, until) 内的调用，按时间升序：[(时刻, 请求, token 合计或 None), ...]。

        只取结算要用的三列；时间戳解析不了的行丢弃（台账只由本模块写入，正常不会出现）。
        被上游拒收的轮次（status=rejected）没被计费，不计入；早期未观测的行（status 为空）照旧计入。
        """
        with self.repo.connection() as conn:
            rows = conn.execute(
                "SELECT created_at,total_tokens FROM model_usage_log WHERE channel_id=? AND created_at>=? AND created_at<? "
                "AND status<>'rejected' ORDER BY created_at",
                (channel_id, since.isoformat(), (until or since + RETENTION * 2).isoformat())).fetchall()
        events = []
        for row in rows:
            at = parse_ts(row['created_at'])
            if at is not None:
                events.append((at, 1, row['total_tokens']))
        return events


def current_window(events, now, span):
    """从历史顺推出 now 时刻所在的窗口。

    返回 dict(start, end, events)；当前没有进行中的窗口返回 None（下一次调用会开启新窗）。
    events 为 (时刻, 请求权重, token) 升序序列；落在 now 之后的条目忽略。
    """
    start, end, inside = None, None, []
    for event in events:
        at = event[0]
        if at > now:
            continue
        if end is None or at >= end:
            start, end, inside = at, at + span, []
        inside.append(event)
    if end is None or now >= end:
        return None
    return dict(start=start, end=end, events=inside)


def window_status(limit, unit, window, now, span):
    """把窗口内的调用折算成用量，并按当前节奏线性外推到窗口结束。

    status：idle=窗口内还没有调用；exhausted=已用尽；tight=照当前节奏撑不到重置；ok=其余。
    exhaust_at 是外推的耗尽时刻（仅 tight 给出）。pace 是实际速率与匀速用完的比值。
    """
    events = window['events'] if window else []
    requests = sum(event[1] for event in events)
    tokens = sum(event[2] for event in events if event[2] is not None)
    unmeasured = sum(1 for event in events if event[2] is None)
    used = tokens if unit == 'tokens' else requests
    remaining = max(0, limit - used)
    result = dict(limit=limit, unit=unit, used=used, remaining=remaining,
                  fraction=1.0 if limit <= 0 else round(remaining / limit, 4),
                  requests=requests, unmeasured=unmeasured, status='idle',
                  start=None, reset_at=None, reset_in=None, exhaust_at=None, pace=None)
    if not window:
        return result
    elapsed, left = (now - window['start']).total_seconds(), (window['end'] - now).total_seconds()
    result.update(status='exhausted' if remaining <= 0 else 'ok', start=window['start'].isoformat(),
                  reset_at=window['end'].isoformat(), reset_in=int(left))
    if used <= 0 or elapsed < MIN_ELAPSED[span].total_seconds():
        return result
    burn = used / elapsed
    result['pace'] = round(burn * span.total_seconds() / limit, 2)
    # 撑不到重置：按当前速率烧完剩余额度所需时间短于剩余窗口。
    if remaining > 0 and remaining / burn < left:
        result.update(status='tight', exhaust_at=(now + timedelta(seconds=remaining / burn)).isoformat())
    return result


def channel_quota(channel, events, now=None):
    """一条渠道的双窗口快照。events 是该渠道保留期内的全部调用（顺推要用完整历史）。"""
    now = now or datetime.now(timezone.utc)
    config = channel.get('quota') if isinstance(channel.get('quota'), dict) else {}
    unit = config.get('unit') if config.get('unit') in UNITS else 'requests'
    result = dict(channel_id=channel.get('id', ''), name=channel.get('name', ''), unit=unit, five_hour=None, weekly=None)
    for key, span in (('five_hour', FIVE_HOURS), ('weekly', ONE_WEEK)):
        limit = config.get(key)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            continue
        window = current_window(events, now, span)
        result[key] = window_status(limit, unit, window, now, span)
    return result


def quota_snapshot(repo, channels, now=None):
    """全部配置了配额的渠道的余量快照：GET /api/usage/quota 的载荷。"""
    now = now or datetime.now(timezone.utc)
    ledger = UsageLedger(repo)
    since = now - RETENTION
    result = []
    for channel in channels:
        if not isinstance(channel.get('quota'), dict) or not channel['quota']:
            continue
        try:
            events = ledger.events(channel.get('id', ''), since, now)
        except Exception:
            # 台账读不出来不该让浮窗整个失败：这一渠道留空，前端显示「暂不可得」。
            logger.warning('用量台账读取失败 channel=%s', channel.get('id'), exc_info=True)
            events = []
        result.append(channel_quota(channel, events, now))
    return dict(server_time=now.isoformat(), windows=dict(five_hour=int(FIVE_HOURS.total_seconds()), weekly=int(ONE_WEEK.total_seconds())), channels=result)


def percentile(values, pct):
    """最近秩分位：升序后取第 ceil(pct·n) 个。小样本下读数一定是真实出现过的值，不做线性插值。"""
    ordered = sorted(value for value in values if value is not None)
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * pct) - 1))]


def _speed(row):
    """单次调用的出字速度（token/秒）= 输出 token ÷（整轮 − 首 token），推理 token 计在输出里。

    没回传用量、非流式（没有首 token 刻度）或输出太短的调用返回 None——短输出的商是噪声。
    """
    tokens, first, total = row.get('completion_tokens'), row.get('first_token_ms'), row.get('duration_ms')
    if not isinstance(tokens, int) or tokens < SPEED_MIN_TOKENS or first is None or total is None:
        return None
    active = total - first
    return round(tokens * 1000 / active, 1) if active >= SPEED_MIN_MS else None


def _wait_ms(row):
    """用户等了多久才见到东西：流式看第一段正文，非流式（整份一次返回）就是整轮。"""
    return row['first_text_ms'] if isinstance(row.get('first_text_ms'), int) else row.get('duration_ms')


def _stats(group):
    """一组调用的响应统计。正文首字取所有出过正文的；整轮与出字速度只取正常收尾的——
    停止 / 断流的时长是半截，进了分位会把「用户没耐心」算成「模型慢」。"""
    def column(name, rows):
        return [row[name] for row in rows if isinstance(row.get(name), int)]

    finished = [row for row in group if row.get('status') == 'ok']
    first_text, first_token = column('first_text_ms', group), column('first_token_ms', group)
    durations = column('duration_ms', finished)
    speeds = [speed for speed in (_speed(row) for row in finished) if speed is not None]
    # 推理占比：渠道回传了推理 token 就按 token 算；没回传的按流式记下的推理 / 输出字数估。
    token_rows = [row for row in group if isinstance(row.get('reasoning_tokens'), int)
                  and isinstance(row.get('completion_tokens'), int) and row['completion_tokens'] > 0]
    output = sum(row.get('output_chars') or 0 for row in group)
    reasoning = sum(row.get('reasoning_chars') or 0 for row in group)
    if token_rows:
        share, basis = sum(row['reasoning_tokens'] for row in token_rows) / sum(row['completion_tokens'] for row in token_rows), 'tokens'
    else:
        share, basis = (reasoning / (output + reasoning), 'chars') if output + reasoning else (None, None)
    return dict(
        calls=len(group), ok=len(finished),
        stopped=sum(row.get('status') == 'stopped' for row in group),
        failed=sum(row.get('status') == 'failed' for row in group),
        rejected=sum(row.get('status') == 'rejected' for row in group),
        first_text_n=len(first_text), first_text_p50=percentile(first_text, 0.5), first_text_p90=percentile(first_text, 0.9),
        first_token_p50=percentile(first_token, 0.5),
        duration_p50=percentile(durations, 0.5), duration_p90=percentile(durations, 0.9),
        speed_n=len(speeds), speed_p50=percentile(speeds, 0.5), speed_p10=percentile(speeds, 0.1),
        reasoning_share=round(min(1.0, share), 3) if share is not None else None, reasoning_basis=basis)


def _latency_report(rows, *, hours, since, now, limit):
    """台账行 → 响应观测载荷（纯函数，便于直接对统计口径写用例）。"""
    grouped = {}
    for row in rows:
        grouped.setdefault((row.get('purpose') or '', row.get('feature') or ''), []).append(row)
    features = []
    for (purpose, feature), members in grouped.items():
        by_level = {}
        for row in members:
            by_level.setdefault(row.get('reasoning') or '', []).append(row)
        models = Counter(row.get('model') or '' for row in members)
        features.append(dict(
            purpose=purpose, feature=feature, label=FEATURE_LABELS.get(feature, feature or '早期记录（未归属）'),
            models=[model or '未命名模型' for model, _ in models.most_common(2)], **_stats(members),
            levels=[dict(level=level, label=LEVEL_LABELS.get(level, level) or '未配档位', **_stats(level_rows))
                    for level, level_rows in sorted(by_level.items(), key=lambda item: (-len(item[1]), item[0]))]))
    features.sort(key=lambda item: (-item['calls'], item['feature']))
    reasons = Counter((row.get('status') or '', row.get('error') or '') for row in rows
                      if row.get('status') in ('failed', 'rejected'))
    waits = sorted((row for row in rows if _wait_ms(row) is not None), key=_wait_ms, reverse=True)
    report = _stats(rows)
    report.update(
        hours=hours, since=since.isoformat(), server_time=now.isoformat(), counted=len(rows) - report['rejected'],
        statuses=[dict(status=status, label=STATUS_LABELS.get(status, status), count=count)
                  for status, count in Counter(row.get('status') or 'other' for row in rows).most_common()],
        failure_reasons=[dict(status=status, error=error, count=count) for (status, error), count in reasons.most_common(6)],
        features=features,
        slowest=[dict(
            at=row.get('created_at'), feature=row.get('feature') or '', model=row.get('model') or '',
            label=FEATURE_LABELS.get(row.get('feature'), row.get('feature') or '早期记录（未归属）'),
            level=row.get('reasoning') or '', status=row.get('status') or '', error=row.get('error') or '',
            wait_ms=_wait_ms(row), first_token_ms=row.get('first_token_ms'), first_text_ms=row.get('first_text_ms'),
            duration_ms=row.get('duration_ms'), completion_tokens=row.get('completion_tokens'),
            reasoning_tokens=row.get('reasoning_tokens'), output_chars=row.get('output_chars'))
            for row in waits[:limit]])
    return report


def latency_snapshot(repo, hours=24, now=None, limit=SLOWEST_LIMIT):
    """近 N 小时的模型响应观测：GET /api/usage/latency 的载荷。

    口径：调用数含被拒收的轮次（不烧配额，但用户照样等了）；正文首字 = 请求发出到第一段可见正文，
    推理先行的等待单列为 first_token（首 token 含推理）；整轮耗时与出字速度只统计正常收尾的调用。
    只读台账（仅本实例发出的调用），与配额浮窗同源。
    """
    hours = min(max(int(hours), 1), int(RETENTION.total_seconds() // 3600))
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    with repo.connection() as conn:
        rows = [dict(row) for row in conn.execute(
            'SELECT * FROM model_usage_log WHERE created_at>=? ORDER BY created_at', (since.isoformat(),))]
    return _latency_report(rows, hours=hours, since=since, now=now, limit=limit)
