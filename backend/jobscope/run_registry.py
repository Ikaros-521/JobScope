"""后台 run 注册表基座（2026-11-28 审计 P1-3 收敛）。

此前 6 个 run 管理器（analyze/interview/prep_plan×2/transcript/chat）各抄一份
`_runs/_lock/_register/stream`，且「查活动」与「登记」分两次拿锁——并发双击可起两个
run。本基座统一：查重、登记、起线程一次性完成，SSE 重放生成器只写一份。

- `RunRegistry.start()`：查活动（或按资源键 find_conflict）→ 登记 → 补 start 帧 →
  起线程，全程同一把锁；build()/after_register() 在锁内运行，只放快速初始化与
  「必须先于 worker 的落库」（如逐字稿翻状态）。
- `event_stream(handle)`：事件日志从头重放，无进展 15s 发 ping，done 后补 end 帧
  （与旧 6 份实现逐行同款）。chat_runs.RunManager 因压缩互斥/审批等更复杂的持锁
  语义不迁注册表，只复用本生成器；knowledge 的导入任务是任务式注册表且已整段
  持锁，不迁。
- `sse_frame` 原驻 chat_runs，现移到这里作单一来源（chat_runs 再导出保持兼容）。
"""
import json
import threading
import time


def sse_frame(event, data):
    return f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'


import asyncio
import json
import threading
import time

# 异步事件流的轮询节奏：每条在看的流 20 次/秒唤醒（持锁只 microseconds），增量
# 到达浏览器的额外延迟 ≤50ms 不可感；无进展 15s 发 ping（300 次轮询）。
STREAM_POLL_SECONDS = 0.05
STREAM_PING_POLLS = 300


def sse_frame(event, data):
    return f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'


def event_stream(handle):
    """SSE 事件流（async 生成器，2026-12-05 审计 P2）：旧同步版在 Starlette 里经
    iterate_in_threadpool 跑——每条在看的流占死一个请求线程池名额（默认 40），
    多页签直播与同步端点并发时互相饿死。异步版轮询事件日志，零线程占用；
    断线重连仍从第 0 帧重放重建进度态，无进展 15s 发 ping，done 后补 end 帧。
    契约不变：event_stream(handle) 返回生成器工厂，路由拿到后再调用一次。"""

    async def generator():
        index = 0
        polls = 0
        while True:
            with handle.condition:
                if index < len(handle.events):
                    frames = handle.events[index:]
                    index = len(handle.events)
                    polls = 0
                else:
                    frames = []
                done = handle.done
            if frames:
                for kind, payload in frames:
                    yield sse_frame(kind, payload)
                if done:
                    break
                continue
            if done:
                break
            polls += 1
            if polls >= STREAM_PING_POLLS:
                polls = 0
                yield ': ping\n\n'
            await asyncio.sleep(STREAM_POLL_SECONDS)
        yield sse_frame('end', dict(ok=True))
    return generator


class RunRegistry:
    """进程内 run 注册表：默认「全局同时一个活动 run」，传 conflict 谓词可按资源键查重。

    conflict(handle) 命中即视为冲突：start 原样返回既有 run（reused=True）供前端续接，
    不执行 build——调用方据此决定「复用」还是「抛忙碌错」。
    """

    def __init__(self, capacity=100, keep_seconds=3600):
        self._runs = {}
        self._lock = threading.RLock()
        self._capacity = capacity
        self._keep_seconds = keep_seconds

    def get(self, run_id):
        return self._runs.get(run_id)

    def find(self, predicate):
        with self._lock:
            return next((handle for handle in self._runs.values() if predicate(handle)), None)

    def active(self):
        return self.find(lambda handle: not handle.done)

    def _sweep_locked(self):
        if len(self._runs) <= self._capacity:
            return
        for run_id, stale in list(self._runs.items()):
            if stale.done and not getattr(stale, 'pending_approval', False) \
                    and time.time() - stale.created > self._keep_seconds:
                self._runs.pop(run_id, None)

    def start(self, *, build, target, args=(), conflict=None,
              start_payload=None, after_register=None):
        """查重 → build → 登记 → after_register → push start 帧 → 起线程，同一把锁内完成。

        reused=True 时 build/after_register 不会执行，返回既有 handle；调用方要抛忙碌错
        就拿 reused 自行抛（interview/transcript 的语义）。target 的第一个实参是 handle，
        其后依次是 args。
        """
        with self._lock:
            if conflict is not None:
                existing = next((handle for handle in self._runs.values() if conflict(handle)), None)
            else:
                existing = next((handle for handle in self._runs.values() if not handle.done), None)
            if existing is not None:
                return existing, True
            handle = build()
            self._sweep_locked()
            self._runs[handle.id] = handle
            if after_register is not None:
                after_register(handle)
            if start_payload is not None:
                handle.push('start', start_payload(handle))
        # contextvar 不跨线程（2026-12-11，D1 同类）：在提交线程取生效配置全典，带到工作线程重新挂载。
        # 不带的话，经注册表起线程的 run 管理器在请求线程里发起时读不到设置中心绑定的渠道，
        # 只剩环境变量兜底——空窗叙事/触达话术/简历优化三个管理器因此静默退回规则版或报「尚未配置」。
        # 管理器自己的 use_config(ModelSettings(...).effective()) 照旧生效（内层覆盖、退出还原）。
        from .settings import get_active_configs, use_config
        config = get_active_configs()

        def run():
            with use_config(config):
                target(handle, *args)

        thread = threading.Thread(target=run, daemon=True)
        handle.thread = thread
        thread.start()
        return handle, False

    def stream(self, run_id):
        handle = self._runs.get(run_id)
        if handle is None:
            raise ValueError('运行不存在或已结束')
        return event_stream(handle)
