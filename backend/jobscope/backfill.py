"""全库预消化回填（2026-12-09 决策队列 B2）：把「人做判断之前的处理」前置给机器。

漏斗基线（2026-12-08 只读实测）：854 岗 / 星标 2.9% / 已投 0.8% / 评估报告 0.35%——
塌陷点在人工筛选：采集已饱和（594/598 公司有调研），但评估/可靠度只覆盖用户碰过的
少数岗位。本模块把两类回填做成同一骨架：串行单线程、tasks 表进度、条目边界合作式
取消、同类同时只允许一个活动回填。

- reliability（免费层）：逐公司重算求职参考。纯本地（本地统计→规则打分→措辞模板），
  不联网不用模型；ReliabilityService.recompute 幂等（输入没变不产生重复历史快照）。
  只重算缺报告或超 TTL 的公司。一次全量让所有岗位卡片都有可靠度带，决策队列的
  「按分排序」才对所有岗位有意义。
- analyze（LLM 慢层）：逐岗位评估适配，显式发起、无每日上限但严格串行、可取消。
  与收藏页 /api/analyze/batch（50/次 + 每日上限的并发突发）互补：回填一次只有一条
  管线在跑，不撞渠道限流。编排走 semantic.analyze_pipeline 同步模式（on_event=None），
  与流式 run 共用同一份生成编排，不另起第二套代码路径。
"""
import logging
import threading

from .repository import now

logger = logging.getLogger(__name__)

# 可靠度回填的新鲜度门槛：missing 或 computed_at 早于该天数才重算。参考分口径
# （rubric/wording 版本）变化会体现在 payload 版本字段，TTL 只兜「信号变了没人打开过」。
RELIABILITY_TTL_DAYS = 3


class BackfillRegistry:
    """进程内回填注册表：kind → (cancel Event, task)。同类并发发起拒绝，不排队。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._active: dict[str, tuple[threading.Event, dict]] = {}

    def begin(self, kind, task):
        """占位成功返回 (cancel, True)；已有活动回填返回 (None, False)。"""
        with self._lock:
            if kind in self._active:
                return None, False
            cancel = threading.Event()
            self._active[kind] = (cancel, task)
            return cancel, True

    def finish(self, kind):
        with self._lock:
            self._active.pop(kind, None)

    def cancel(self, kind):
        with self._lock:
            entry = self._active.get(kind)
        if entry is None:
            return False
        entry[0].set()
        return True

    def active_kinds(self):
        with self._lock:
            return sorted(self._active)


def _progress(repo, task, done, total, extra=''):
    """进度按批写任务表（每 10 条收口一次，不逐条刷库）；count 字段沿用既有前端口径。"""
    message = f'回填中 {done}/{total}' + (f'：{extra}' if extra else '')
    task.update(status='running', message=message, count=done, updated_at=now())
    repo.update_task(task)


def run_reliability_backfill(repo, task, cancel):
    """逐公司重算求职参考（免费层）。返回摘要 dict，状态语义由调用方写任务。"""
    from .reliability.service import ReliabilityService
    companies = repo.company_id_names()
    total = len(companies)
    if total == 0:
        return dict(total=0, done=0, skipped=0, failed=0, cancelled=False)
    service = ReliabilityService(repo)
    done = skipped = failed = 0
    for index, (company_id, name) in enumerate(companies, 1):
        if cancel.is_set():
            break
        latest = repo.latest_reliability(company_id)
        if _reliability_fresh(latest):
            skipped += 1
        else:
            try:
                service.recompute(name, refresh_local=True)
                done += 1
            except Exception:
                # 单公司失败（如名字异常/材料损坏）不中断全量：如实计数，收尾汇总。
                logger.exception('求职参考回填失败：「%s」', name)
                failed += 1
        if index % 10 == 0 or index == total:
            _progress(repo, task, index, total, f'重算 {done}、已是最新 {skipped}、失败 {failed}')
    return dict(total=total, done=done, skipped=skipped, failed=failed, cancelled=cancel.is_set())


def _reliability_fresh(latest):
    if latest is None:
        return False
    computed_at = str(latest.get('computed_at') or '')
    try:
        from datetime import datetime, timezone
        age = datetime.now(timezone.utc) - datetime.fromisoformat(computed_at)
        return age.total_seconds() < RELIABILITY_TTL_DAYS * 86400
    except (TypeError, ValueError):
        return False


def _needs_assessment(job, report_job_ids):
    """评估回填的岗位闸（与标星即评估同一口径）：完整 JD + 未重复 + 没有报告。"""
    if job.get('duplicate_of'):
        return False
    status = job.get('description_status')
    if status == 'listing' or (job.get('source') == 'boss' and status != 'complete'):
        return False
    return job['id'] not in report_job_ids


def _resume_for_job(repo, job):
    """评估取材口径与 AnalyzeManager.try_start 一致：岗位绑定存档优先，缺省全局简历。"""
    pinned = repo.pinned_resume_version(job['id'])
    if pinned and pinned['markdown'].strip():
        return dict(text=pinned['markdown'], format='text', revision=pinned['id'],
                    label=f"存档《{pinned['title']}》")
    return repo.resume()


def run_analyze_backfill(repo, task, cancel, *, limit=0):
    """逐岗位评估适配（LLM 慢层）。调用方已校验分析模型已绑定；返回摘要 dict。

    use_config 包住整段循环：配置在回填开始时解析一次，中途改渠道下一轮回填才生效
    （串行慢层的可接受语义，见模块 docstring）。"""
    from .semantic import RunCancelled, analyze_pipeline
    from .settings import ModelSettings, use_config
    jobs = [job for job in repo.jobs() if _needs_assessment(job, repo.report_job_ids())]
    if limit > 0:
        jobs = jobs[:limit]
    total = len(jobs)
    if total == 0:
        return dict(total=0, done=0, failed=0, failures=[], cancelled=False)
    done, failures = 0, []
    cancelled = False
    with use_config(ModelSettings(repo).effective()):
        for index, job in enumerate(jobs, 1):
            if cancel.is_set():
                cancelled = True
                break
            try:
                report = analyze_pipeline(job, _resume_for_job(repo, job),
                                          repo.evidence(company=job['company'], include_job_postings=False),
                                          on_event=None, should_stop=cancel.is_set,
                                          extra_facts=repo.preference_statements(),
                                          overrides=repo.list_overrides(job['id']))
                repo.save_report(report)
                done += 1
            except RunCancelled:
                cancelled = True
                break
            except ValueError as exc:
                failures.append(f'「{job.get("title", "")}」{exc}')
                logger.warning('评估回填失败 job=%s「%s」：%s', job['id'], job.get('title'), exc)
            except Exception:
                failures.append(f'「{job.get("title", "")}」意外错误，详情见运行日志')
                logger.exception('评估回填异常 job=%s「%s」', job['id'], job.get('title'))
            if index % 5 == 0 or index == total:
                _progress(repo, task, index, total, f'出分 {done}、失败 {len(failures)}')
    return dict(total=total, done=done, failed=len(failures), failures=failures, cancelled=cancelled)
