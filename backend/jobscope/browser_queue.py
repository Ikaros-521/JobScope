"""项目浏览器会话的先来后到队列（2026-12-11 易用性批次 2，杠杆 A）。

项目浏览器是进程内只能串行使用的共享资源（反爬要求同一时刻只有一个采集在导航）。
改造前每个入口都是「非阻塞抢锁，抢不到立刻回 backoff」：锁强制串行没错，错的是把重试
转嫁给用户——生产库 892 个任务里 158 个因此被弹回（11-24 一批 29 家公司并发研究，
qcc 28 / tyc 27 / 智联 27 / 51job 26 个被弹回），批量研究无法无人值守跑完。

现在所有要用项目浏览器的作业都从 QUEUE 领号排队：
- 先来后到（FIFO）；用户正等结果的交互操作（界面快捷操作、快查面板、单条「读取完整职责」）走
  优先道，只需等当前持有者做完，不被后面的批处理插到看不见的位置；
- 排队位经 on_wait 回调写进任务记录（task_progress），界面能看到「排队第 N 位，等待浏览器」；
- 排队有上限（wait 秒），超时仍是 backoff——与改造前同一个出口，任何路径都不会比原来差；
- 排队中可按任务号取消（cancel），对话侧的停止要求（should_stop）在排队期同样生效；
- 持有者超过 STUCK_AFTER 秒未结束（可能卡死）由排队者记一条告警，snapshot 带 stuck 标记。

队列在内存里，重启即清：排队中的任务状态仍是 running，由 Repository 启动清扫统一标成
「上次进程中断」，不会留下永远排队的僵尸。跨进程的会话锁（browser.session_lock）不排队：
轮到之后仍拿不到，说明是另一个进程在用，如实回 backoff。"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager

logger = logging.getLogger(__name__)

# 排队上限（秒）。后台作业给足：生产库里最大的一次批量是 29 家公司同时研究——一小时内发起
# 172 个浏览器类任务（boss / 智联 / 51job / 猎聘各 29 个 + 详情补读 24 个），单来源 4~127 秒，
# 串行做完要 1~2 小时。上限定 2 小时，这种批量才能无人值守跑完；真正的卡死靠 STUCK_AFTER
# 告警 + 取消 + 重启（启动清扫收尾），不靠把上限压短。
QUEUE_WAIT = 7200.0
# 界面快捷操作（请求线程里等结果的）：优先道，只需等当前持有者。
QUICK_WAIT = 120.0
# 对话内 Agent 工具：用户正盯着这一轮，等太久不如如实说「浏览器被占用」。
AGENT_WAIT = 60.0
# 自动拉起浏览器：Chrome 启动 + 首页加载本身就要几秒到二十秒。
START_WAIT = 60.0
# 持有者超过这个时长未结束即疑似卡死（收藏导入逐条读详情可以跑到二十分钟以上，所以阈值放到
# 半小时；只告警不抢占——Python 抢不掉一个卡在 CDP 调用上的线程）。
STUCK_AFTER = 1800.0
_TICK = 0.5

QUEUE_CANCELLED_MESSAGE = '排队已取消，本任务未执行。'
QUEUE_STOPPED_MESSAGE = '已按停止要求中止：本任务还在排队，未执行。'
OTHER_PROCESS_MESSAGE = '另一个进程正在使用项目浏览器，请稍后重试。'


class QueueExit(Exception):
    """没轮到就离开队列。status 是写给调用方的任务状态，str() 是给用户的说明。"""
    status = 'backoff'


class BrowserBusy(QueueExit):
    """排队超时：与改造前「忙则弹回」同一出口（backoff），只是先替用户排了队。"""
    status = 'backoff'


class TurnCancelled(QueueExit):
    """排队中被取消。界面取消 = cancelled；对话侧的停止要求 = interrupted（与既有口径一致）。"""

    def __init__(self, message=QUEUE_CANCELLED_MESSAGE, status='cancelled'):
        super().__init__(message)
        self.status = status


def busy_message(wait):
    if wait is None:
        return '浏览器被其他任务占用，本任务未执行；请稍后重试。'
    if wait >= 60:
        return f'浏览器排队超过 {int(wait // 60)} 分钟仍未轮到，本任务未执行；请稍后重试。'
    return f'项目浏览器被其他任务占用，等待 {max(1, int(wait))} 秒仍未轮到，本任务未执行；请稍后重试。'


def wait_message(position, active_label=''):
    ahead = f'（正在执行：{active_label}）' if active_label else ''
    return f'排队第 {position} 位，等待浏览器{ahead}'


class Turn:
    """一张排队号：waiting 期间在 SessionQueue._waiting 里，轮到后成为 _active。"""

    __slots__ = ('label', 'task_id', 'priority', 'since', 'started', 'cancelled', 'warned')

    def __init__(self, label='', task_id='', priority=False):
        self.label = label
        self.task_id = task_id
        self.priority = priority
        self.since = time.time()
        self.started = 0.0
        self.cancelled = False
        self.warned = False


class SessionQueue:
    """单持有者 + 两条等待道（优先 / 普通）的号队。状态变更都在 _cv 内完成；
    用户回调（on_wait / should_stop）与日志一律在锁外调用。"""

    def __init__(self):
        self._cv = threading.Condition()
        self._active: Turn | None = None
        self._waiting: list[Turn] = []

    def _order(self):
        """出队顺序：优先道内部先来后到，整体排在普通道前面。sorted 是稳定排序。"""
        return sorted(self._waiting, key=lambda turn: not turn.priority)

    def _next(self):
        order = self._order()
        return order[0] if order else None

    def _position(self, ticket):
        order = self._order()
        return order.index(ticket) + 1 if ticket in order else 0

    def _active_label(self):
        return self._active.label if self._active is not None else ''

    @contextmanager
    def turn(self, *, label='', task_id='', wait=QUEUE_WAIT, priority=False,
             on_wait=None, on_start=None, should_stop=None):
        """领号并等轮到自己。wait=None 表示一直等（须配 should_stop 才能被叫停）。

        on_wait(position, active_label)：位次变化时调用（入队时先报一次），position 从 1 起。
        on_start()：轮到自己、拿到持有权的瞬间调用。
        抛 QueueExit（BrowserBusy / TurnCancelled）时一定没有拿到持有权，调用方的任务体不会执行。
        """
        ticket = Turn(label, task_id, priority)
        with self._cv:
            self._waiting.append(ticket)
            reported, active = self._position(ticket), self._active_label()
        if on_wait is not None:
            on_wait(reported, active)
        try:
            self._await_turn(ticket, wait, should_stop, on_wait, reported)
        except BaseException:
            self._withdraw(ticket)
            raise
        try:
            if on_start is not None:
                on_start()
            yield ticket
        finally:
            with self._cv:
                self._active = None
                self._cv.notify_all()

    def _ready(self, ticket):
        """锁内调用：是否该立刻回到循环顶部（轮到了，或已被取消）。"""
        return ticket.cancelled or (self._active is None and self._next() is ticket)

    def _take(self, ticket):
        """锁内调用：轮到了就接管持有权。"""
        if ticket.cancelled or self._active is not None or self._next() is not ticket:
            return False
        self._waiting.remove(ticket)
        self._active = ticket
        ticket.started = time.time()
        # 叫醒其余排队者：队首出队后他们的位次都前进了一位，任务消息要跟着更新。
        self._cv.notify_all()
        return True

    def _await_turn(self, ticket, wait, should_stop, on_wait, reported):
        deadline = None if wait is None else time.monotonic() + wait
        while True:
            # 每轮先在锁内读最新状态：回调用的一定是这一轮的值（拿睡之前的旧值会报错位次与人数）。
            with self._cv:
                if self._take(ticket):
                    return
                cancelled = ticket.cancelled
                expired = deadline is not None and time.monotonic() >= deadline
                holder = self._active
                position, active = self._position(ticket), self._active_label()
                behind = len(self._waiting)
            if cancelled:
                raise TurnCancelled(QUEUE_CANCELLED_MESSAGE)
            if expired:
                raise BrowserBusy(busy_message(wait))
            if should_stop is not None and should_stop():
                raise TurnCancelled(QUEUE_STOPPED_MESSAGE, status='interrupted')
            if on_wait is not None and position != reported:
                reported = position
                on_wait(position, active)
            if holder is not None and time.time() - holder.started > STUCK_AFTER:
                # 多个排队者会同时醒来看到同一个卡死的持有者：认领「第一个发现者」要在锁内做，
                # 否则两个线程都读到「还没告警过」，同一次卡死记两条。
                with self._cv:
                    first_to_notice = not holder.warned
                    holder.warned = True
                if first_to_notice:
                    logger.warning('浏览器任务「%s」已持续 %.0f 分钟未结束，可能已卡死；后面还有 %s 个任务在排队。'
                                   '请查看项目浏览器窗口，长时间无进展可重启应用（排队中的任务会被启动清扫标为中断）。',
                                   holder.label, (time.time() - holder.started) / 60, behind)
            with self._cv:
                # 固定小步长醒来：should_stop 是外部可调用对象，只能轮询；代价是每 0.5 秒一次空转。
                # 回调期间状态可能已经变了（轮到自己 / 被取消）：睡之前再确认一次，别白等一个小步长。
                if not self._ready(ticket):
                    self._cv.wait(_TICK if deadline is None else
                                  min(_TICK, max(0.0, deadline - time.monotonic())))

    def _withdraw(self, ticket):
        with self._cv:
            if ticket in self._waiting:
                self._waiting.remove(ticket)
            self._cv.notify_all()

    def cancel(self, task_id):
        """取消一个还在排队的任务（按任务号）。已开始执行或不在队列里返回 False。"""
        if not task_id:
            return False
        with self._cv:
            ticket = next((item for item in self._waiting if item.task_id == task_id), None)
            if ticket is None:
                return False
            ticket.cancelled = True
            # 立刻让位：后面任务的位次马上前移；它的线程醒来后看到 cancelled 自行退出。
            self._waiting.remove(ticket)
            self._cv.notify_all()
        return True

    def snapshot(self):
        """队列现状（纯内存，供界面浮条轮询）：正在执行的一个 + 排队中的全部。"""
        with self._cv:
            active = self._active
            clock = time.time()
            return {
                'active': dict(label=active.label, task_id=active.task_id,
                               seconds=round(clock - active.started, 1)) if active is not None else None,
                'waiting': [dict(label=turn.label, task_id=turn.task_id, priority=turn.priority,
                                 position=index + 1, seconds=round(clock - turn.since, 1))
                            for index, turn in enumerate(self._order())],
                'stuck': active is not None and clock - active.started > STUCK_AFTER,
            }


QUEUE = SessionQueue()


@contextmanager
def queue_turn(lock, queue=None, **options):
    """排队 + 拿锁。lock 是零参可调用对象，返回上下文管理器（如 lambda: session_lock(data_dir)）；
    yield 的是锁的获取结果（拿不到 = 另一个进程在用，由调用方如实回 backoff）。
    queue 仅供单测换上独立的新队，生产路径一律用进程级单例 QUEUE。"""
    with (queue or QUEUE).turn(**options):
        with lock() as acquired:
            yield acquired


def task_progress(repo, task, *, working=None, task_id=None):
    """把排队进度写进任务记录，返回可直接展开进 queue_turn(...) 的关键字参数。

    排队中：queue_position = 位次，message = 「排队第 N 位…」；轮到时清掉 queue_position，
    working 给了就把消息换成进行中文案（不给则由调用方自己写进度）。进度写入是界面反馈，
    写不进去（库忙）只记日志，绝不让作业因此失败。"""
    identity = task['id'] if task_id is None else task_id

    def publish():
        try:
            repo.update_task(task)
        except Exception:
            logger.warning('排队进度写入任务记录失败 task=%s', identity, exc_info=True)

    def on_wait(position, active_label):
        task.update(queue_position=position, message=wait_message(position, active_label))
        publish()

    def on_start():
        task.pop('queue_position', None)
        if working is not None:
            task['message'] = working
        publish()

    return dict(task_id=identity, on_wait=on_wait, on_start=on_start)
