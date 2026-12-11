"""评估适配的流式运行管理：后台线程跑语义管线，SSE 重放进度与最终报告。

与 chat_runs 同一套模式但职责单一：一个 job 同时最多一个活动 run，重复发起返回
既有 run 供前端续接（切走再切回、刷新页面均适用，事件日志从头发放可重建进度态）。
事件序列 start → stage/group… → done|error|cancelled → end；done 携带完整报告
（worker 先落库再推送，前端拿到的就是已持久化的那份）。取消是合作式：管线在下个
阶段/组边界退出，进行中的单次模型调用不可打断（UI 有说明）。
"""
import logging
import time
import uuid

from .chat_runs import RunHandle
from .run_registry import RunRegistry
from .semantic import RunCancelled, analyze_pipeline
from .settings import ModelSettings, use_config

logger = logging.getLogger(__name__)


class AnalyzeManager:
    """In-process registry of analyze runs; one active run per job.

    注册表与查重走 run_registry 基座（2026-11-28）：按 job 键查重与登记在同一把锁内，
    并发双击不再起两份。"""

    def __init__(self, repo):
        self.repo = repo
        self._registry = RunRegistry()

    def get(self, run_id):
        return self._registry.get(run_id)

    def active_for_job(self, job_id):
        return self._registry.find(lambda handle: getattr(handle, 'job_id', '') == job_id and not handle.done)

    def start(self, job, resume, company_evidence):
        """已有活动 run 时原样返回（reused=True），不并发起第二份。"""
        job_id = job['id']
        handle, reused = self._registry.start(
            build=lambda: self._new_handle(job),
            conflict=lambda handle: getattr(handle, 'job_id', '') == job_id and not handle.done,
            start_payload=lambda handle: dict(run_id=handle.id, job_id=job_id),
            target=self._execute, args=(job, resume, company_evidence))
        return handle, reused

    def _new_handle(self, job):
        handle = RunHandle(uuid.uuid4().hex, '', None)
        handle.job_id = job['id']
        handle.error = None
        return handle

    def _execute(self, handle, job, resume, company_evidence):
        started = time.time()
        try:
            # worker 线程收不到请求中间件设置的线程级模型配置（contextvar 不跨线程），
            # 必须显式组装生效配置（含「分析」功能绑定），否则回落环境变量 → 地址为空。
            extra_facts = self.repo.preference_statements()
            with use_config(ModelSettings(self.repo).effective()):
                report = analyze_pipeline(job, resume, company_evidence,
                                          on_event=lambda kind, payload: handle.push(kind, payload),
                                          should_stop=handle.cancel.is_set,
                                          extra_facts=extra_facts, overrides=self.repo.list_overrides(job['id']))
            logger.info('评估适配完成 job=%s「%s」用时=%.0fs', job['id'], job['title'], time.time() - started)
            self.repo.save_report(report)
            handle.push('done', report)
        except RunCancelled:
            logger.info('评估适配已取消 job=%s「%s」用时=%.0fs', job['id'], job['title'], time.time() - started)
            handle.push('cancelled', dict(run_id=handle.id))
        except ValueError as exc:
            logger.warning('评估适配失败 job=%s「%s」：%s', job['id'], job['title'], exc)
            handle.error = str(exc)
            handle.push('error', dict(message=str(exc)))
        except Exception:  # 未预期异常也要让前端解锁，不能让 run 卡在“分析中”。
            logger.exception('评估适配异常 job=%s「%s」', job['id'], job['title'])
            handle.error = '评估适配发生意外错误，详情见运行日志'
            handle.push('error', dict(message=handle.error))
        finally:
            handle.finish()

    def try_start(self, job):
        """单岗位自动评估的闸门串：完整 JD + 已存简历才起 run。

        与 analyze_preconditions 同一套前置，但不抛 HTTP——自动触发跳过而不是报错。
        返回 'started' | 'reused' | 'skipped_no_jd' | 'skipped_no_resume'。"""
        repo = self.repo
        status = job.get('description_status')
        if status == 'listing' or (job.get('source') == 'boss' and status != 'complete'):
            return 'skipped_no_jd'
        pinned = repo.pinned_resume_version(job['id'])
        if pinned and pinned['markdown'].strip():
            resume = dict(text=pinned['markdown'], format='text', revision=pinned['id'],
                          label=f"存档《{pinned['title']}》")
        else:
            resume = repo.resume()
        if not resume['text'].strip():
            return 'skipped_no_resume'
        company_evidence = repo.evidence(company=job['company'], include_job_postings=False)
        handle, reused = self.start(job, resume, company_evidence)
        return 'reused' if reused else 'started'

    def auto_analyze_for_stars(self, job_ids):
        """标星即评估（批次 2 D2，拍板项 1 按推荐默认开）：新收藏岗位后台起评估 run。

        四道闸：设置开关（auto_analyze_on_star，默认开）/ 已绑定分析模型 / 完整 JD /
        每日上限 AUTO_ANALYZE_DAILY_CAP。已有报告的岗位跳过（不重评）；run 是后台
        线程，这里只起跑并返回本轮启动数。

        会从没有请求上下文的线程进来（收藏同步的 worker、Agent 线程）：先显式绑定设置中心的
        生效配置再判闸——否则「已绑定分析模型」这道闸读线程级环境变量兜底恒为假，
        自动评估在这些入口被静默跳过（2026-12-11，与 D1 同类）。"""
        from datetime import datetime, timezone
        from .settings import ModelSettings, SystemSettingsStore, purpose_configured, use_config
        repo = self.repo
        with use_config(ModelSettings(repo).effective()):
            if not SystemSettingsStore(repo).effective().get('auto_analyze_on_star', True):
                return 0
            if not purpose_configured('analysis'):
                return 0
            today_prefix = datetime.now(timezone.utc).date().isoformat()
            started = 0
            for job_id in list(dict.fromkeys(job_ids))[:AUTO_ANALYZE_MAX_JOBS]:
                if started >= AUTO_ANALYZE_DAILY_CAP - repo.count_reports_since(today_prefix):
                    break
                job = repo.job(job_id)
                if job is None or repo.list_reports(job['id'])[0]:
                    continue
                if self.try_start(job) in ('started', 'reused'):
                    started += 1
            return started

    def stream(self, run_id):
        return self._registry.stream(run_id)

    def cancel(self, run_id):
        handle = self._registry.get(run_id)
        if handle is None:
            raise ValueError('运行不存在或已结束')
        handle.cancel.set()
        return handle.snapshot()


# 标星即评估的每日上限（批次 2 D2）：防刷护栏而非精确配额，按 UTC 日前缀近似。
AUTO_ANALYZE_DAILY_CAP = 20
# 单次标星事件最多处理的岗位数（与批量评估入口的 50 对齐）。
AUTO_ANALYZE_MAX_JOBS = 50


def auto_analyze_for_stars(repo, job_ids):
    """标星即评估的领域入口（2026-12-11 D2 下沉）：所有把岗位标星的路径收尾时调用。

    此前钩子只挂在 PATCH /api/jobs 路由层，捕获篮「确认入库并加星」（Boss 收藏同步）与
    Agent 的 favorite_add 都绕过了它——用户最主要的标星路径（BOSS App → 同步）反而从不触发
    自动评估（生产 12-09 同步进来的 13 个收藏只多 1 份报告，收藏页挂着「评估未评 29」）。

    管理器取 repo.analyze_runs（create_app 装配时挂上）：与单岗评估入口同一个注册表、同一份
    复用语义；仓储没有装配（直接拿 Repository 跑脚本/用例）时返回 0。评估是标星的副作用，
    任何异常都不许反过来让标星失败——记日志、返回 0。"""
    manager = getattr(repo, 'analyze_runs', None)
    if manager is None or not job_ids:
        return 0
    try:
        return manager.auto_analyze_for_stars(job_ids)
    except Exception:
        logger.exception('标星即评估未能启动（标星本身已生效）jobs=%s', len(job_ids))
        return 0
