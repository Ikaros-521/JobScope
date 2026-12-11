"""管线卫生（2026-12-11 批次 6，杠杆 E）：已投递岗位的软衰减「大概无回音」。

投出去的简历大多数不会有回音。此前已投递岗位只要超过 14 天没有状态变化，就和「设了截止日、
该跟进」的岗位一起每天出现在待跟进里——生产库 11 条超期提醒全部是前者，真正可行动的项反而
被淹没，提醒也就没人看了。

这里不改管线状态机（没有新增状态、不写事件、不加字段），只做一个派生判断，读路径现算、不落库：

    已投递 + 没设截止日 + 距最近一次状态变化超过 QUIET_AFTER_DAYS 天
        → 大概无回音（quiet）

被收起的岗位不再计入待跟进 / 行动处方。「继续跟进」复用既有的截止日：点一下给岗位设一个
FOLLOW_UP_REMIND_DAYS 天后的截止日（前端算日期，走 PATCH /api/jobs 的 pipeline_due）——它立刻
离开无回音栏，到期出现在待办里，可以推进状态、生成跟进话术；想改日期或取消，用现成的「跟进」
弹窗清掉截止日即可。三个输入全是既有字段，所以这里不需要任何「解除」动作。

「大概无回音」是提示不是结论：岗位本身、投递记录、证据都原样保留，不归档、不删除。
"""
from datetime import datetime, timezone

# 与收藏页「超 N 天未跟进」同一阈值：超过它的已投递岗位从「每天提醒」降级为「收起可查」。
QUIET_AFTER_DAYS = 14
# 「继续跟进」给的截止日是几天后：够发一封跟进、等一个回复，又不至于拖成下一轮无回音。
FOLLOW_UP_REMIND_DAYS = 3
# 收起清单最多列这么多条（没变化最久的排前）；没列进来的在收藏夹「已投递」页签仍带标记可见。
QUIET_LIST_CAP = 30


def _age_seconds(job, reference):
    """距最近一次状态变化的秒数；时间缺失或解析不了返回 None（按「刚变化过」处理，不收起）。"""
    try:
        changed = datetime.fromisoformat(str(job.get('pipeline_status_changed_at') or ''))
    except (TypeError, ValueError):
        return None
    if changed.tzinfo is None:
        changed = changed.replace(tzinfo=timezone.utc)
    return (reference - changed).total_seconds()


def quiet_days(job, reference=None):
    """已投递、没设截止日且超过阈值时返回「已多少天没有变化」，否则 None。纯函数，不改入参。"""
    if job.get('pipeline_status') != 'applied' or job.get('pipeline_due'):
        return None
    reference = reference or datetime.now(timezone.utc)
    seconds = _age_seconds(job, reference)
    if seconds is None or seconds <= QUIET_AFTER_DAYS * 86400:
        return None
    return max(0, int(seconds // 86400))


def is_quiet(job, reference=None):
    return quiet_days(job, reference) is not None


def annotate(jobs, reference=None):
    """给岗位列表补 quiet_days 键（只有大概无回音的才有），供列表卡片显示标记。原地补键并返回。"""
    reference = reference or datetime.now(timezone.utc)
    for job in jobs:
        days = quiet_days(job, reference)
        if days is not None:
            job['quiet_days'] = days
    return jobs
