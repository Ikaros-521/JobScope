"""模型调用用量台账：每次模型调用落一行，5 小时 / 周度配额窗口据此结算。

为什么要记账：订阅制渠道的配额没有开放查询接口，JobScope 只能按「自己发出去的调用」
结算——余量 = 渠道上用户填的限额 − 台账在当前窗口内的消耗。口径是「仅本实例发出的调用」，
同一密钥在其他客户端的用量不计入，浮窗里明示，不冒充服务商后台的数字。

窗口语义：自窗口内首条调用起算、到期整窗重置（订阅制 5 小时窗的通行做法）。窗口一旦起算
不被后续调用续期，所以必须从历史顺推而不能从现在倒推——倒推会把「上一窗尾巴上的调用」
误并进当前窗（见 current_window 的用例）。

写入分两步：上游受理（响应头 2xx）即记一笔请求，流正常收尾再回填 token。用户中途停止的流
停在第一步——请求已经发出、渠道照常计费，按请求计量的配额必须算上它。
"""
import logging
from datetime import datetime, timedelta, timezone

from .repository import now

logger = logging.getLogger(__name__)

FIVE_HOURS = timedelta(hours=5)
ONE_WEEK = timedelta(days=7)
# 台账只服务窗口结算与近期回看：周窗最长 7 天，留 5 倍余量足够，其余到期清掉防止无限增长。
RETENTION = timedelta(days=35)
# 起算后这么久之内不外推：窗口刚开时一两次大调用会把「燃烧速率」放大到失真。
MIN_ELAPSED = {FIVE_HOURS: timedelta(minutes=15), ONE_WEEK: timedelta(hours=2)}
UNITS = ('requests', 'tokens')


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
                    conversation_id TEXT NOT NULL DEFAULT '');
                CREATE INDEX IF NOT EXISTS idx_model_usage_channel_time ON model_usage_log(channel_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_model_usage_conversation ON model_usage_log(conversation_id, created_at);
            ''')

    def open(self, *, channel_id='', model='', purpose='', conversation_id='', at=None):
        """上游已受理：先记一笔请求（token 待回填）。返回行 id，供 close() 回填。"""
        if not self.repo.data_dir.exists():
            return None  # 挂着本台账的应用早已退出、数据目录已被清（测试的临时目录）：静默跳过
        with self.repo.connection() as conn:
            cursor = conn.execute(
                'INSERT INTO model_usage_log (created_at,channel_id,model,purpose,conversation_id) VALUES (?,?,?,?,?)',
                (at or now(), channel_id[:100], model[:300], purpose[:60], conversation_id[:100]))
            return cursor.lastrowid

    def close(self, row_id, usage):
        """流正常收尾：回填 token。渠道没回传 usage 时留空——按 token 计量的窗口把它计为「未计量」。"""
        fields = token_fields(usage)
        with self.repo.connection() as conn:
            conn.execute(
                'UPDATE model_usage_log SET prompt_tokens=?,completion_tokens=?,total_tokens=?,cached_tokens=? WHERE id=?',
                (fields['prompt_tokens'], fields['completion_tokens'], fields['total_tokens'], fields['cached_tokens'], row_id))

    def record(self, *, channel_id='', model='', purpose='', usage=None, conversation_id='', at=None):
        """非流式调用：一次写全（请求 + token）。"""
        row_id = self.open(channel_id=channel_id, model=model, purpose=purpose, conversation_id=conversation_id, at=at)
        self.close(row_id, usage)

    def prune(self, before=None):
        """清掉保留期之外的行；返回删除条数。"""
        cutoff = (before or datetime.now(timezone.utc) - RETENTION).isoformat()
        with self.repo.connection() as conn:
            return conn.execute('DELETE FROM model_usage_log WHERE created_at<?', (cutoff,)).rowcount

    def events(self, channel_id, since, until=None):
        """某渠道在 [since, until) 内的调用，按时间升序：[(时刻, 请求, token 合计或 None), ...]。

        只取结算要用的三列；时间戳解析不了的行丢弃（台账只由本模块写入，正常不会出现）。
        """
        with self.repo.connection() as conn:
            rows = conn.execute(
                'SELECT created_at,total_tokens FROM model_usage_log WHERE channel_id=? AND created_at>=? AND created_at<? ORDER BY created_at',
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
