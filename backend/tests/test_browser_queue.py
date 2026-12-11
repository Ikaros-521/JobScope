"""项目浏览器会话队列（2026-12-11 易用性批次 2，杠杆 A）。

改造前 13 个入口都是「非阻塞抢 browser._lock，抢不到立刻回 backoff」：生产库 892 个任务里 158 个
被弹回。现在全部经 browser_queue 领号排队。这里钉死四件事：
- 队列本体：先来后到、优先道、位次回调、排队上限（超时仍是 backoff）、取消、停止要求、卡死告警；
- 各条流程真的走队列（采集 / 收藏导入 / 信号采集 / 单条详情读），排队位写进任务消息；
- 接口：队列可见、可取消；任务耗时（updated_at）补齐；重启后排队中的任务被启动清扫收尾；
- 静态守卫：任何人都不许再绕过队列直接抢浏览器会话锁。
全部用例 tmp_path 隔离、不起真浏览器（conftest 会话级把 DrissionPage.Chromium 换成必报错的桩）。
"""
import ast
import json
import logging
import re
import sys
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobscope import browser, browser_queue
from jobscope.browser_queue import (BrowserBusy, QueueExit, SessionQueue, TurnCancelled, busy_message, queue_turn,
                                    task_progress, wait_message)
from jobscope.main import create_app
from jobscope.repository import Repository


def wait_until(predicate, timeout=5.0, interval=0.01):
    """轮询到条件成立；超时返回 False（不抛，断言留给用例本身，信息更全）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class Recorder:
    """记录领到号的顺序、并发峰值。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.order = []
        self.active = 0
        self.peak = 0

    def enter(self, name):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.order.append(name)

    def leave(self):
        with self.lock:
            self.active -= 1


class Job:
    """一个领号后进任务体 30ms 的作业；positions 记录它排队时被报到的 (位次, 正在执行者)。"""

    def __init__(self, queue, recorder, name, **options):
        self.queue, self.recorder, self.name, self.options = queue, recorder, name, options
        self.positions = []
        self.status = None
        self.error = None
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)

    def _on_wait(self, position, active_label):
        self.positions.append((position, active_label))

    def _run(self):
        try:
            with self.queue.turn(label=self.name, on_wait=self._on_wait, **self.options):
                self.recorder.enter(self.name)
                time.sleep(0.03)
                self.recorder.leave()
            self.status = 'done'
        except QueueExit as exc:
            self.error, self.status = exc, exc.status
        except BaseException as exc:  # pragma: no cover - 用例自身出错时给出可读信息
            self.error, self.status = exc, 'crashed'

    @property
    def reported_positions(self):
        return [position for position, _ in self.positions]


@contextmanager
def holder_then(queue, *waiters):
    """先让一个「长任务」占住号，按给定顺序把 waiters 排进队列并确认它们都已入队，再放行长任务。

    入队顺序由本线程控制（每个都等到它真的出现在等待队列里才起下一个），确定可复现；
    返回长任务线程与 waiters（它们都已 start）。"""
    release = threading.Event()
    entered = threading.Event()

    def hold():
        with queue.turn(label='长任务'):
            entered.set()
            release.wait(15)
            time.sleep(0.03)

    holder = threading.Thread(target=hold, daemon=True, name='长任务')
    holder.start()
    assert entered.wait(5), '长任务没有拿到号'
    try:
        for index, job in enumerate(waiters, start=1):
            job.thread.start()
            assert wait_until(lambda: len(queue.snapshot()['waiting']) == index), f'{job.name} 没有入队'
        yield holder
    finally:
        release.set()


def settle(jobs, timeout=10):
    for job in jobs:
        job.thread.join(timeout)
        assert not job.thread.is_alive(), f'{job.name} 没有结束'


# ---------------------------------------------------------------- 队列本体

def test_turns_are_serial_and_first_come_first_served():
    queue, recorder = SessionQueue(), Recorder()
    jobs = [Job(queue, recorder, f'作业{index}') for index in range(7)]
    with holder_then(queue, *jobs) as holder:
        pass
    holder.join(10)
    settle(jobs)
    assert [job.status for job in jobs] == ['done'] * 7
    assert recorder.order == [job.name for job in jobs]        # 夹具里的「长任务」不计入
    assert recorder.peak == 1, '同一时刻只允许一个作业持有浏览器'
    assert queue.snapshot() == {'active': None, 'waiting': [], 'stuck': False}


def test_priority_lane_only_waits_for_the_current_holder():
    """界面快捷操作走优先道：只需等当前持有者做完，不被先来的批处理压在后面。"""
    queue, recorder = SessionQueue(), Recorder()
    first, second = Job(queue, recorder, '批处理A'), Job(queue, recorder, '批处理B')
    quick = Job(queue, recorder, '捕获当前页', priority=True)
    with holder_then(queue, first, second) as holder:
        quick.thread.start()
        assert wait_until(lambda: len(queue.snapshot()['waiting']) == 3)
        snapshot = queue.snapshot()
        assert [(item['label'], item['position'], item['priority']) for item in snapshot['waiting']] == [
            ('捕获当前页', 1, True), ('批处理A', 2, False), ('批处理B', 3, False)]
        # 优先道插进来时，普通道作业的位次如实后移一位。
        assert wait_until(lambda: first.reported_positions == [1, 2] and second.reported_positions == [2, 3])
    holder.join(10)
    settle([quick, first, second])
    assert recorder.order == ['捕获当前页', '批处理A', '批处理B']
    # 长任务与「捕获当前页」先后做完，普通道作业逐步前进到队首。
    assert first.reported_positions[-1] == 1 and max(first.reported_positions) == 2
    assert second.reported_positions[-1] == 1 and max(second.reported_positions) == 3
    assert quick.positions == [(1, '长任务')]


def test_wait_reports_position_and_who_is_running():
    queue, recorder = SessionQueue(), Recorder()
    jobs = [Job(queue, recorder, '甲'), Job(queue, recorder, '乙')]
    with holder_then(queue, *jobs) as holder:
        # 入队即报一次位：排第几、前面是谁在跑。
        assert jobs[0].positions == [(1, '长任务')]
        assert jobs[1].positions == [(2, '长任务')]
    holder.join(10)
    settle(jobs)
    assert jobs[1].reported_positions == [2, 1]


def test_timeout_is_still_backoff_and_the_body_never_runs():
    """排队有上限：超时仍是 backoff（与改造前同一出口，不会比原来差），任务体一行都不执行。"""
    queue, recorder = SessionQueue(), Recorder()
    impatient = Job(queue, recorder, '等不及的', wait=0.05)
    with holder_then(queue, impatient) as holder:
        assert wait_until(lambda: impatient.status == 'backoff'), impatient.status
        error = impatient.error
    holder.join(10)
    assert isinstance(error, BrowserBusy) and error.status == 'backoff'
    assert '等待 1 秒仍未轮到' in str(error)
    assert '等不及的' not in recorder.order
    # 超时离开的号不留在队列里：后面的作业不必多等一个空位。
    assert queue.snapshot()['waiting'] == []
    later = Job(queue, recorder, '后来的')
    later.thread.start()
    settle([later])
    assert later.status == 'done' and recorder.order[-1] == '后来的'


def test_cancel_removes_the_waiting_ticket_and_others_move_up():
    queue, recorder = SessionQueue(), Recorder()
    jobs = [Job(queue, recorder, '甲', task_id='T-甲'), Job(queue, recorder, '乙', task_id='T-乙')]
    assert queue.cancel('不存在') is False
    with holder_then(queue, *jobs) as holder:
        assert queue.cancel('T-甲') is True
        settle([jobs[0]])
        assert jobs[0].status == 'cancelled' and isinstance(jobs[0].error, TurnCancelled)
        assert '排队已取消' in str(jobs[0].error)
        # 甲一让位，乙的位次立刻前移。
        assert wait_until(lambda: jobs[1].reported_positions == [2, 1])
        # 再取消一次 / 取消一个不在队列里的号：如实返回 False，不假装成功。
        assert queue.cancel('T-甲') is False
    holder.join(10)
    settle([jobs[1]])
    assert queue.cancel('T-乙') is False          # 已执行完
    assert jobs[1].status == 'done'
    assert recorder.order == ['乙']


def test_cancel_cannot_touch_a_job_that_already_started():
    queue, recorder = SessionQueue(), Recorder()
    job = Job(queue, recorder, '甲', task_id='T-甲')
    with holder_then(queue, job) as holder:
        pass
    holder.join(10)
    assert wait_until(lambda: job.status == 'done')
    assert queue.cancel('T-甲') is False


def test_should_stop_interrupts_while_waiting():
    queue, recorder = SessionQueue(), Recorder()
    stop = threading.Event()
    job = Job(queue, recorder, '对话侧小批量', should_stop=stop.is_set)
    with holder_then(queue, job) as holder:
        stop.set()
        settle([job])
    holder.join(10)
    assert job.status == 'interrupted' and isinstance(job.error, TurnCancelled)
    assert '停止要求' in str(job.error)
    assert '对话侧小批量' not in recorder.order


def test_unbounded_wait_keeps_waiting_until_released():
    """wait=None 一直等（逛即采集这类常驻循环用），号不会被超时收走。"""
    queue, recorder = SessionQueue(), Recorder()
    job = Job(queue, recorder, '等得起', wait=None)
    with holder_then(queue, job):
        time.sleep(0.7)                                 # 远超默认排队上限的小步长，仍在排队
        assert job.thread.is_alive() and job.status is None
    settle([job])
    assert job.status == 'done'


def test_stuck_holder_is_flagged_and_warned_once(caplog, monkeypatch):
    monkeypatch.setattr(browser_queue, 'STUCK_AFTER', 0.05)
    queue, recorder = SessionQueue(), Recorder()
    jobs = [Job(queue, recorder, '排队者甲'), Job(queue, recorder, '排队者乙')]
    with caplog.at_level(logging.WARNING, logger='jobscope.browser_queue'):
        with holder_then(queue, *jobs):
            assert wait_until(lambda: browser_queue_snapshot_stuck(queue)), '持有者超过阈值后应标记疑似卡死'
            # 告警由正在排队的后来者记：它们按小步长醒来，看到持有者超时才记（两个排队者只记一条）。
            assert wait_until(lambda: stuck_warnings(caplog)), '持有者疑似卡死时应记一条告警'
            time.sleep(0.7)                                  # 再过一个轮询周期：同一次卡死不重复告警
        settle(jobs)
    warnings = stuck_warnings(caplog)
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    assert '「长任务」' in warnings[0].getMessage() and '可能已卡死' in warnings[0].getMessage()
    assert '后面还有 2 个' in warnings[0].getMessage()


def browser_queue_snapshot_stuck(queue):
    snapshot = queue.snapshot()
    return snapshot['stuck'] and snapshot['active']['label'] == '长任务'


def stuck_warnings(caplog):
    return [record for record in caplog.records if record.name == 'jobscope.browser_queue']


def test_snapshot_shape():
    queue = SessionQueue()
    with queue.turn(label='正在跑的', task_id='T-0'):
        job = Job(queue, Recorder(), '甲', task_id='T-1')
        job.thread.start()
        assert wait_until(lambda: len(queue.snapshot()['waiting']) == 1)
        snapshot = queue.snapshot()
        assert snapshot['active']['label'] == '正在跑的' and snapshot['stuck'] is False
        assert set(snapshot['active']) == {'label', 'task_id', 'seconds'}
    settle([job])
    assert queue.snapshot() == {'active': None, 'waiting': [], 'stuck': False}


def test_snapshot_waiting_item_fields():
    queue = SessionQueue()
    job = Job(queue, Recorder(), '甲', task_id='T-1', priority=True)
    with holder_then(queue, job):
        item = queue.snapshot()['waiting'][0]
        assert {key: value for key, value in item.items() if key != 'seconds'} == {
            'label': '甲', 'task_id': 'T-1', 'priority': True, 'position': 1}
        assert item['seconds'] >= 0


def test_queue_turn_yields_the_lock_result():
    """跨进程会话锁不排队：轮到后仍拿不到，yield False，由调用方如实回 backoff。"""
    queue = SessionQueue()

    @contextmanager
    def foreign_lock():
        yield False

    with queue_turn(foreign_lock, queue=queue) as acquired:
        assert acquired is False
    assert queue.snapshot()['active'] is None, '另一个进程在用：号照样归还'


def test_queue_turn_releases_the_ticket_when_the_body_raises():
    queue = SessionQueue()
    with pytest.raises(ValueError):
        with queue_turn(lambda: _Lock(True), queue=queue):
            raise ValueError('任务体炸了')
    assert queue.snapshot() == {'active': None, 'waiting': [], 'stuck': False}


def test_messages_name_the_situation():
    assert '排队超过 30 分钟' in busy_message(1800)
    assert '排队超过 1 分钟' in busy_message(60)
    assert '等待 1 秒' in busy_message(0.05)
    assert busy_message(None).startswith('浏览器被其他任务占用')
    assert wait_message(3, 'Boss 收藏导入') == '排队第 3 位，等待浏览器（正在执行：Boss 收藏导入）'
    assert wait_message(1) == '排队第 1 位，等待浏览器'
    assert BrowserBusy('x').status == 'backoff' and TurnCancelled('y').status == 'cancelled'
    assert TurnCancelled('z', status='interrupted').status == 'interrupted'


class _Lock:
    def __init__(self, acquired):
        self.acquired = acquired

    def __enter__(self):
        return self.acquired

    def __exit__(self, *args):
        return False


# ---------------------------------------------------------------- 任务记录

def test_task_progress_writes_queue_position_then_clears_it(tmp_path):
    repo = Repository(tmp_path)
    task = repo.create_task('boss', 'Python')
    progress = task_progress(repo, task, working='收藏导入进行中')
    assert set(progress) == {'task_id', 'on_wait', 'on_start'} and progress['task_id'] == task['id']
    progress['on_wait'](2, '别的任务')
    stored = repo.task(task['id'])
    assert stored['queue_position'] == 2 and stored['status'] == 'running'
    assert stored['message'] == '排队第 2 位，等待浏览器（正在执行：别的任务）'
    progress['on_start']()
    stored = repo.task(task['id'])
    assert 'queue_position' not in stored and stored['message'] == '收藏导入进行中'
    # 不给 working 就只清位次、不动消息（调用方自己写进度）。
    quiet = task_progress(repo, task)
    quiet['on_wait'](1, '')
    assert repo.task(task['id'])['message'] == '排队第 1 位，等待浏览器'
    quiet['on_start']()
    assert repo.task(task['id'])['message'] == '排队第 1 位，等待浏览器'


def test_task_progress_never_fails_the_job_when_the_record_cannot_be_written():
    class Broken:
        def update_task(self, task):
            raise RuntimeError('库忙')

    task = dict(id='T-1', status='running', message='')
    progress = task_progress(Broken(), task)
    progress['on_wait'](1, '')                                   # 不抛
    progress['on_start']()
    assert 'queue_position' not in task


def test_update_task_stamps_updated_at_and_drops_stale_queue_position(tmp_path):
    repo = Repository(tmp_path)
    task = repo.create_task('boss', 'Python')
    assert task['updated_at'], '新建任务就有 updated_at（耗时 = updated_at − created_at）'
    first = task['updated_at']
    task.update(queue_position=4, message='排队第 4 位，等待浏览器')
    repo.update_task(task)
    assert repo.task(task['id'])['queue_position'] == 4
    time.sleep(0.005)
    task.update(status='cancelled', message='排队已取消', count=0)
    repo.update_task(task)
    stored = repo.task(task['id'])
    assert 'queue_position' not in stored, '终态任务不许带着过期位次'
    assert stored['status'] == 'cancelled' and stored['updated_at'] >= first


def test_queued_tasks_left_by_a_restart_are_swept_interrupted(tmp_path):
    """队列在内存里，重启即清：排队中的任务状态仍是 running，由启动清扫标成中断，不留僵尸。"""
    repo = Repository(tmp_path)
    task = repo.create_task('boss', 'Python')
    task.update(queue_position=2, message='排队第 2 位，等待浏览器')
    repo.update_task(task)
    stored = next(item for item in Repository(tmp_path).tasks() if item['id'] == task['id'])
    assert stored['status'] == 'failed' and '上次进程中断' in stored['message']


# ---------------------------------------------------------------- 真流程走队列

@contextmanager
def hold_browser(label='别的任务'):
    """在后台线程里占住进程级浏览器队列，直到用例放行——模拟「浏览器正被别的任务占用」。"""
    release = threading.Event()
    entered = threading.Event()

    def holder():
        with browser_queue.QUEUE.turn(label=label):
            entered.set()
            release.wait(15)

    thread = threading.Thread(target=holder, daemon=True, name='queue-holder')
    thread.start()
    assert entered.wait(5), '没能占住浏览器队列'
    try:
        yield
    finally:
        release.set()
        thread.join(15)


def boss_payload(seed, count=5):
    return {'code': 0, 'zpData': {'jobList': [
        {'encryptJobId': f'B{seed}J{index:03d}', 'jobName': f'岗位{seed}-{index}', 'brandName': '甲公司',
         'cityName': '杭州', 'salaryDesc': '20K', 'jobExperience': '3年', 'jobDegree': '本科'}
        for index in range(count)]}}


def wire_fake_chromium(monkeypatch, recorder=None):
    """给 browser.collect / 收藏导入一套假 Chrome：每次 new_tab 得到一个只回一页的标签页。"""
    import DrissionPage
    counter = [0]

    class Tab:
        def __init__(self):
            self.listen = self
            with counter_lock:
                counter[0] += 1
                self.index = counter[0]

        def get(self, url, timeout=0):
            if recorder is not None:
                recorder.enter('页面')
            time.sleep(0.03)
            if recorder is not None:
                recorder.leave()

        def run_js(self, script, *args):
            return None

        def wait(self, timeout=0, raise_err=False):
            body = json.dumps(boss_payload(self.index))
            return types.SimpleNamespace(response=types.SimpleNamespace(body=body))

        def start(self, *args, **kwargs):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    class Chromium:
        def __init__(self, endpoint):
            pass

        def new_tab(self):
            return Tab()

    counter_lock = threading.Lock()
    monkeypatch.setattr(DrissionPage, 'Chromium', Chromium)
    monkeypatch.setattr(browser, '_has_driver', lambda: True)
    monkeypatch.setattr(browser, '_chrome', lambda: 'chrome')
    monkeypatch.setattr(browser, '_connection', lambda data_dir=None: 4321)
    monkeypatch.setattr(browser, 'session_lock', lambda data_dir=None: _Lock(True))
    return counter


def test_ten_concurrent_collections_all_finish_without_backoff(tmp_path, monkeypatch):
    """10 个采集同时发起：全部完成、0 个 backoff，同一时刻只有一个在用浏览器（改造前是抢不到就弹回）。"""
    recorder = Recorder()
    wire_fake_chromium(monkeypatch, recorder)
    outputs = [None] * 10
    threads = [threading.Thread(target=lambda index=index: outputs.__setitem__(
        index, browser.collect('boss', f'关键词{index}', limit=5, data_dir=tmp_path)), daemon=True)
        for index in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert all(not thread.is_alive() for thread in threads)
    assert [output['status'] for output in outputs] == ['completed'] * 10
    assert all(len(output['jobs']) == 5 for output in outputs)
    assert recorder.peak == 1, '浏览器被并发使用：队列没有把作业串行化'
    assert len(recorder.order) == 10


def test_collection_queues_behind_a_busy_browser_and_reports_its_position(tmp_path, monkeypatch):
    wire_fake_chromium(monkeypatch)
    with TestClient(create_app(tmp_path)) as client:
        repo = client.app.state.repo
        with hold_browser('别的任务'):
            started = client.post('/api/browser/collect', json=dict(source='boss', query='Python', limit=5)).json()
            task_id = started['task']['id']
            assert started['task']['status'] == 'running'
            assert wait_until(lambda: (repo.task(task_id) or {}).get('queue_position') == 1)
            assert repo.task(task_id)['message'] == '排队第 1 位，等待浏览器（正在执行：别的任务）'
        assert wait_until(lambda: repo.task(task_id)['status'] != 'running')
        final = repo.task(task_id)
    assert final['status'] == 'completed' and final['count'] == 5, final
    assert 'queue_position' not in final and final['updated_at'] >= final['created_at']


def test_queue_endpoints_show_the_queue_and_cancel_a_waiting_task(tmp_path, monkeypatch):
    pages = wire_fake_chromium(monkeypatch)
    with TestClient(create_app(tmp_path)) as client:
        repo = client.app.state.repo
        with hold_browser('别的任务'):
            task_id = client.post('/api/browser/collect', json=dict(source='boss', query='Python', limit=5)).json()['task']['id']
            assert wait_until(lambda: client.get('/api/browser/queue').json()['waiting'])
            snapshot = client.get('/api/browser/queue').json()
            assert snapshot['active']['label'] == '别的任务' and snapshot['stuck'] is False
            assert [(item['label'], item['position'], item['task_id'], item['priority']) for item in snapshot['waiting']] == [
                ('BOSS 直聘采集「Python」', 1, task_id, False)]
            # 不在队列里的任务：409，不假装取消成功。
            assert client.post('/api/browser/queue/T-不存在/cancel').status_code == 409
            assert client.post(f'/api/browser/queue/{task_id}/cancel').json() == {'task_id': task_id, 'cancelled': True}
            assert wait_until(lambda: repo.task(task_id)['status'] != 'running')
            final = repo.task(task_id)
        assert client.post(f'/api/browser/queue/{task_id}/cancel').status_code == 409      # 已结束
        assert client.get('/api/browser/queue').json() == {'active': None, 'waiting': [], 'stuck': False}
    assert final['status'] == 'cancelled' and '排队已取消' in final['message']
    assert final['count'] == 0 and 'queue_position' not in final
    assert pages[0] == 0, '排队中被取消的采集不许开页面'


def test_signal_collection_reports_queue_position_and_can_be_cancelled(tmp_path, monkeypatch):
    from jobscope.reliability import collectors
    from jobscope.reliability.collection import collect_source
    repo = Repository(tmp_path)
    calls = []

    def fake_flow(tab, keyword, on_status=None, data_dir=None, **kwargs):
        calls.append(keyword)
        return [], 'completed', '读完了', False

    monkeypatch.setitem(collectors.FLOWS, 'qcc_web', fake_flow)
    monkeypatch.setattr(collectors, '_open_tab', lambda browser_module, data_dir: object())
    monkeypatch.setattr(browser, 'status', lambda data_dir=None: {'installed': True, 'running': True, 'message': ''})
    monkeypatch.setattr(browser, '_connection', lambda data_dir=None: 9333)
    monkeypatch.setattr(browser, 'session_lock', lambda data_dir=None: _Lock(True))
    outcome = {}
    with hold_browser('别的任务'):
        worker = threading.Thread(target=lambda: outcome.update(
            collect_source(repo, tmp_path, '甲公司', 'qcc_web')), daemon=True)
        worker.start()
        assert wait_until(lambda: browser_queue.QUEUE.snapshot()['waiting'])
        task_id = browser_queue.QUEUE.snapshot()['waiting'][0]['task_id']
        # 入队（内存）与进度落库之间有一拍：等到任务记录真的带上位次再断言。
        assert wait_until(lambda: (repo.task(task_id) or {}).get('queue_position') == 1)
        stored = repo.task(task_id)
        assert stored['message'] == '排队第 1 位，等待浏览器（正在执行：别的任务）'
        assert browser_queue.QUEUE.snapshot()['waiting'][0]['label'] == '企查查公开页采集「甲公司」'
        assert browser_queue.QUEUE.cancel(task_id) is True
        worker.join(10)
    assert not worker.is_alive()
    assert outcome['status'] == 'cancelled' and outcome['signals'] == []
    assert calls == [], '排队中被取消的采集不许执行任务体'
    assert repo.task(task_id)['status'] == 'cancelled'


def test_signal_collection_runs_after_the_browser_frees_up(tmp_path, monkeypatch):
    """占用的任务结束后，排队的信号采集自动接着跑完（改造前这里是 backoff，要人工重点一次）。"""
    from jobscope.reliability import collectors
    from jobscope.reliability.collection import collect_source
    repo = Repository(tmp_path)
    monkeypatch.setitem(collectors.FLOWS, 'qcc_web',
                        lambda tab, keyword, on_status=None, data_dir=None, **kwargs: ([], 'completed', '读完了', False))
    monkeypatch.setattr(collectors, '_open_tab', lambda browser_module, data_dir: object())
    monkeypatch.setattr(browser, 'status', lambda data_dir=None: {'installed': True, 'running': True, 'message': ''})
    monkeypatch.setattr(browser, '_connection', lambda data_dir=None: 9333)
    monkeypatch.setattr(browser, 'session_lock', lambda data_dir=None: _Lock(True))
    outcome = {}
    with hold_browser():
        worker = threading.Thread(target=lambda: outcome.update(
            collect_source(repo, tmp_path, '甲公司', 'qcc_web')), daemon=True)
        worker.start()
        assert wait_until(lambda: browser_queue.QUEUE.snapshot()['waiting'])
    worker.join(10)
    assert outcome['status'] == 'completed', outcome
    assert outcome['task']['status'] == 'completed' and 'queue_position' not in outcome['task']


def test_favorites_import_waits_for_the_browser_instead_of_bouncing(tmp_path, monkeypatch):
    from jobscope import boss_import
    wire_fake_chromium(monkeypatch)
    monkeypatch.setattr(boss_import, '_open_favorites', lambda tab: 'login')
    repo = Repository(tmp_path)
    task = repo.create_task('boss', 'Boss 收藏导入')
    outcome = {}
    with hold_browser():
        worker = threading.Thread(target=lambda: outcome.update(
            boss_import.import_favorites(repo, task, data_dir=tmp_path)), daemon=True)
        worker.start()
        assert wait_until(lambda: repo.task(task['id']).get('queue_position') == 1)
        assert '排队第 1 位，等待浏览器' in repo.task(task['id'])['message']
    worker.join(10)
    # 假收藏页直接撞登录墙：流程真的跑到了（改造前在排队那一步就回了 backoff）。
    assert outcome['status'] == 'needs_login', outcome
    assert 'queue_position' not in repo.task(task['id'])


def test_applied_sync_in_queue_honours_the_agent_stop_request(tmp_path, monkeypatch):
    """对话侧的停止要求在排队期同样生效：按 interrupted 收尾，不占着号等。"""
    from jobscope import boss_import
    repo = Repository(tmp_path)
    task = repo.create_task('boss', 'Boss 投递记录同步')
    stop = threading.Event()
    monkeypatch.setattr(browser, '_connection', lambda data_dir=None: 4321)
    monkeypatch.setattr(browser, 'session_lock', lambda data_dir=None: _Lock(True))
    outcome = {}
    with hold_browser():
        worker = threading.Thread(target=lambda: outcome.update(
            boss_import.import_applied(repo, task, data_dir=tmp_path, should_stop=stop.is_set)), daemon=True)
        worker.start()
        assert wait_until(lambda: browser_queue.QUEUE.snapshot()['waiting'])
        stop.set()
        worker.join(10)
    assert not worker.is_alive()
    assert outcome['status'] == 'interrupted' and '停止要求' in outcome['message']
    # 调用方照常收尾任务：终态记录里不留过期位次。
    task.update(kind='boss_import', status=outcome['status'], message=outcome['message'])
    repo.update_task(task)
    assert 'queue_position' not in repo.task(task['id'])


def test_single_detail_read_is_no_longer_refused_while_a_batch_runs(tmp_path, monkeypatch):
    """页面批量补采在跑时点「读取完整职责」：不再 409，排进队列等当前一条读完。"""
    from jobscope import job_details
    wire_fake_chromium(monkeypatch)
    seen = {}

    def fake_collect(target, data_dir, **options):
        seen.update(options)
        return dict(status='completed', message='已读取',
                    job={**target, 'description_status': 'complete'}, company_evidence=None)

    monkeypatch.setattr(job_details, 'collect_detail', fake_collect)
    with TestClient(create_app(tmp_path)) as client:
        repo = client.app.state.repo
        job = repo.save_job(dict(title='后端工程师', company='甲公司', location='杭州', salary='15-25K',
                                 description='仅列表摘要', description_status='listing', source='boss',
                                 url='https://www.zhipin.com/job_detail/abc123.html'), 'boss')
        assert job_details.batch_lock.acquire(blocking=False)
        try:
            response = client.post(f"/api/jobs/{job['id']}/detail")
            assert response.status_code == 200, response.text
            task_id = response.json()['task']['id']
            assert wait_until(lambda: client.get(f'/api/tasks/{task_id}').json()['task']['status'] == 'completed')
        finally:
            job_details.batch_lock.release()
    # 用户守着等结果的单条读取走优先道：只需等当前持有者做完，不排在整批后面。
    assert seen['turn']['priority'] is True


def test_quick_lookup_from_the_page_takes_the_priority_lane(tmp_path, monkeypatch):
    """快查面板同样是交互入口：走优先道。公司研究里的批量快查仍是普通道——
    否则一批 29 家公司的研究会把用户手上的操作挤到两小时之后。"""
    from jobscope import collect_service, company_lookup
    lanes = {}

    def fake_collect(channel, company, *, browser_module, priority=False, **options):
        lanes.setdefault(channel, []).append(priority)
        return dict(status='completed', message='解析到 1 家公司。', cards=[])

    monkeypatch.setattr(company_lookup, 'collect', fake_collect)
    with TestClient(create_app(tmp_path)) as client:
        started = client.post('/api/company/lookup', json={'channel': 'tyc', 'company': '甲科技'}).json()
        assert wait_until(lambda: client.app.state.repo.task(started['task']['id'])['status'] == 'completed')
    repo = Repository(tmp_path)
    collect_service.execute_lookup(repo, tmp_path, 'tyc', '甲科技', repo.create_task('tyc', '甲科技'))
    assert lanes == {'tyc': [True, False]}


def test_company_research_details_step_runs_even_if_the_page_batch_holds_its_lock(tmp_path, monkeypatch):
    """公司研究的详情收尾不再因岗位档案页批量在跑而跳过（此前 4 周里 16 次「补读已跳过」）。"""
    from jobscope import collect_service
    details = types.ModuleType('jobscope.job_details')
    details.batch_lock = threading.Lock()
    calls = []

    def fake_run_batch(repo, task, limit=500, ids=None, **options):
        calls.append(list(ids or []))
        task.update(status='completed', message='补读完成', count=len(ids or []))
        repo.update_task(task)

    details.run_batch = fake_run_batch
    monkeypatch.setitem(sys.modules, 'jobscope.job_details', details)
    repo = Repository(tmp_path)
    task = repo.create_task('job_details', '甲公司')
    assert details.batch_lock.acquire(blocking=False)
    try:
        collect_service.run_company_details(repo, '甲公司', task, ['J-1'])
        assert repo.task(task['id'])['status'] == 'completed'
        assert details.batch_lock.locked(), '公司研究的收尾不碰页面批次的锁'
    finally:
        details.batch_lock.release()
    assert calls == [['J-1']]


# ---------------------------------------------------------------- 静态守卫

PACKAGE = Path(__file__).resolve().parents[1] / 'jobscope'
# 直接触碰项目浏览器会话的模块：这些文件里不允许再出现「非阻塞抢锁」或对旧 browser._lock 的引用。
SESSION_MODULES = {'browser.py', 'boss_import.py', 'douyin.py', 'job_details.py', 'company_lookup.py',
                   'reliability/collectors.py'}


def handed_to_queue(tree):
    """queue_turn(...) 第一个参数（那个返回会话锁的 lambda）里的全部节点：它们由队列领号后才执行。"""
    allowed = set()
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and call_name(call.func) == 'queue_turn':
            for argument in call.args:
                allowed.update(id(inner) for inner in ast.walk(argument))
    return allowed


def test_browser_session_is_only_reached_through_the_queue():
    """共享串行资源必须排队（AGENTS.md「响应速度与体验纪律」）：不许再出现绕过队列的
    「非阻塞抢锁、抢不到回 backoff」。browser._lock 已删除，任何残留引用都会在这里被拦下。

    用 AST 找真正的调用与属性访问（文档字符串里的提及不算）：会话锁只允许两种用法——
    作为第一个参数交给 queue_turn（队列领到号后才拿锁；session_turn、快查、信号采集都是
    这一种），以及无头阅读器自己的 reader.lock（另一个锁名，与项目浏览器会话无关）。"""
    offenders = []
    for path in sorted(PACKAGE.rglob('*.py')):
        source = path.read_text(encoding='utf-8')
        name = path.relative_to(PACKAGE).as_posix()
        tree = ast.parse(source)
        queued = handed_to_queue(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr == '_lock'
                    and isinstance(node.value, ast.Name) and node.value.id == 'browser'):
                offenders.append(f'{name}:{node.lineno} 引用已删除的 browser._lock')
            if (name in SESSION_MODULES and isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute) and node.func.attr == 'acquire'
                    and any(keyword.arg == 'blocking' and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value is False for keyword in node.keywords)):
                offenders.append(f'{name}:{node.lineno} 非阻塞抢锁（忙则弹回）')
            if not (isinstance(node, ast.Call) and call_name(node.func) == 'session_lock'):
                continue
            reader = any(keyword.arg == 'name' and isinstance(keyword.value, ast.Constant)
                         and keyword.value.value == 'reader.lock' for keyword in node.keywords)
            if reader or id(node) in queued:
                continue
            offenders.append(f'{name}:{node.lineno} 绕过队列直接调用会话锁')
    assert not offenders, '绕过浏览器队列直接抢会话锁：\n' + '\n'.join(offenders)


def call_name(func):
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ''


def test_queue_budget_covers_a_production_sized_batch():
    """排队上限要盖得住生产库里最大的一次批量（29 家公司同时研究 ≈ 170 个浏览器类任务，
    单来源 4~127 秒，串行 1~2 小时），否则批量的后半段照样被弹回、仍需人工重试。"""
    assert browser_queue.QUEUE_WAIT >= 2 * 3600
    # 用户正在等的交互入口不许跟着排这么久：快捷操作 2 分钟、对话工具 1 分钟。
    assert browser_queue.QUICK_WAIT == 120 and browser_queue.AGENT_WAIT == 60
    assert '排队超过 120 分钟' in busy_message(browser_queue.QUEUE_WAIT)


def test_agent_browser_tools_keep_the_short_queue_budget():
    """对话内的浏览器工具必须显式给短预算（AGENT_WAIT）：用户正盯着这一轮，不能跟着后台批处理
    一起排两小时；排不到就如实回 backoff。逐个调用点钉住，防止回退成默认长排队。"""
    text = (PACKAGE / 'general_agent.py').read_text(encoding='utf-8')
    calls = {
        '公司快查': r"execute_lookup\((?s:.{0,240}?)wait=AGENT_WAIT\)",
        '岗位采集': r"run_collection\((?s:.{0,240}?)wait=AGENT_WAIT\)",
        '投递记录同步': r"import_applied\((?s:.{0,240}?)wait=AGENT_WAIT\)",
        '信号采集': r"collect_source\((?s:.{0,240}?)wait=AGENT_WAIT\)",
        '完整JD补读': r"job_details\.run_batch\((?s:.{0,300}?)wait=AGENT_WAIT\)",
    }
    missing = [label for label, pattern in calls.items() if len(re.findall(pattern, text)) != 1]
    assert not missing, '对话工具丢了短排队预算：' + '、'.join(missing)
