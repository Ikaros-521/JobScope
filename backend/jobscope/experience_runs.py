"""面经分析的运行管理：每条面经同时一个活动 run，discovered → … → done/failed。

与 transcript_runs 同一套模式：RunHandle 事件日志 + SSE 从头重放（断线/刷新重建
进度态），取消是合作式——下载/LLM 流在阶段边界退出并回滚 discovered（已转写内容
保留，重试跳过下载+ASR）；ASR 单次有界本地调用不可中途打断（见 experience.py
docstring）。done 携带已持久化的完整面经记录（先落库再推送）。多条面经可并行起
run，ASR 阶段在 experience._ASR_LOCK 排队。事件序列 start → progress/delta… →
done|error|cancelled → end。
"""
import logging
import time
import uuid

from .chat_runs import RunHandle
from .experience import analyze_experience
from .repository import now
from .run_registry import RunRegistry
from .semantic import RunCancelled
from .settings import ModelSettings, use_config

logger = logging.getLogger(__name__)


class ExperienceManager:
    """In-process registry of experience runs; one active run per experience."""

    def __init__(self, repo):
        self.repo = repo
        self._registry = RunRegistry()
        self._sweep_stale()

    def _sweep_stale(self):
        """启动清扫：上一进程遗留的 processing 状态没有活 run 兜着（run 在进程内，
        服务重启即消失）。转写缓存已随中途落库保留，回滚 discovered 后重试直接跳过
        下载+ASR；分析中断没有值得保留的半成品 markdown。"""
        for item in self.repo.interview_experiences(limit=200):
            if item['status'] not in ('downloading', 'transcribing', 'analyzing'):
                continue
            record = self.repo.get_interview_experience(item['id'])
            if record is None:
                continue
            record['status'] = 'discovered'
            record['error'] = '服务重启打断了分析，可重新发起；已转写内容已保留'
            self.repo.save_interview_experience(record)

    def get(self, run_id):
        return self._registry.get(run_id)

    def active_for_experience(self, experience_id):
        return self._registry.find(lambda handle: getattr(handle, 'experience_id', '') == experience_id and not handle.done)

    def start_analyze(self, record):
        """查重+登记走 run_registry 基座；翻状态在 after_register（锁内、worker 前落库）。

        状态按将走的路径预翻：有转写缓存或 ASR 未装（brief 直达 LLM）= analyzing，
        否则 downloading。忙碌检查先于翻状态由注册表的同一把锁保证。
        """
        from . import asr

        def persist_status(handle):
            # 有转写缓存 / ASR 未装 / 图文帖（note）都直达分析；否则先下载。
            note = record.get('kind') == 'note'
            record['status'] = 'analyzing' if (record.get('transcript') or note or not asr.available()) else 'downloading'
            self.repo.save_interview_experience(record)

        handle, reused = self._registry.start(
            build=lambda: self._new_handle(record),
            conflict=lambda handle: getattr(handle, 'experience_id', '') == record['id'] and not handle.done,
            start_payload=lambda handle: dict(run_id=handle.id, experience_id=record['id'], kind='analyze'),
            after_register=persist_status, target=self._execute, args=(record,))
        if reused:
            raise ValueError('该面经正在分析中，请等待完成或先取消')
        return handle

    def _new_handle(self, record):
        handle = RunHandle(uuid.uuid4().hex, '', None)
        handle.experience_id = record['id']
        handle.error = None
        return handle

    # ---- worker ----

    def _execute(self, handle, record):
        started = time.time()
        try:
            # worker 线程收不到请求中间件挂的线程级模型配置（contextvar 不跨线程）：
            # 必须显式组装生效配置，否则回落环境变量 → 地址为空。
            with use_config(ModelSettings(self.repo).effective()):
                def on_event(kind, data=None):
                    handle.push(kind, data if isinstance(data, dict) else ({} if data is None else {'value': data}))
                record = analyze_experience(self.repo, record, on_event=on_event,
                                            should_stop=handle.cancel.is_set)
            logger.info('面经分析 run 完成 id=%s 用时=%.0fs', record['id'], time.time() - started)
            handle.push('done', dict(kind='analyze', experience=record))
        except RunCancelled:
            record['status'] = 'discovered'
            record['error'] = '已取消；已转写内容保留，可重新发起'
            self.repo.save_interview_experience(record)
            handle.push('cancelled', dict(run_id=handle.id))
        except ValueError as exc:
            logger.warning('面经分析失败 id=%s：%s', record['id'], exc)
            record['status'] = 'failed'
            record['error'] = str(exc)
            self.repo.save_interview_experience(record)
            handle.error = str(exc)
            handle.push('error', dict(message=str(exc)))
        except Exception:
            logger.exception('面经分析异常 id=%s', record['id'])
            record['status'] = 'failed'
            record['error'] = '分析失败，请稍后重试'
            self.repo.save_interview_experience(record)
            handle.error = record['error']
            handle.push('error', dict(message=handle.error))
        finally:
            handle.finish()

    # ---- SSE / 取消：重放生成器单一来源在 run_registry ----

    def stream(self, run_id):
        return self._registry.stream(run_id)

    def cancel(self, run_id):
        handle = self._registry.get(run_id)
        if handle is None:
            raise ValueError('运行不存在或已结束')
        handle.cancel.set()
        aborters = handle.aborters
        if aborters:
            import threading
            threading.Thread(target=lambda: [fn() for fn in aborters], daemon=True).start()
        return handle.snapshot()
