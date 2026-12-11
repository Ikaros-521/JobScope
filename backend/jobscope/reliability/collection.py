"""Shared signal collection and task persistence, independent of HTTP endpoints."""
import importlib
import logging

from ..browser_queue import QUEUE_WAIT, task_progress
from ..repository import now
from .sources import SIGNAL_SOURCES, SignalSourceStore, contains_key

logger = logging.getLogger(__name__)


class SourceUnavailable(ValueError):
    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


# 社交流「只落证据、不产信号」的行允许落的证据 kind（白名单，采集器不许自行发明 kind）：
# web_review 是评价原文，web_company_profile 是名录站的企业信息快照。
REVIEW_MATERIAL_KINDS = ('web_review', 'web_company_profile')


def validate_source(store, source_id):
    """Validate before scheduling; revalidate at execution time to respect disable actions."""
    if source_id not in SIGNAL_SOURCES:
        raise SourceUnavailable('未登记的信号来源', 400)
    reason = store.unavailable_reason(source_id)
    if reason:
        raise SourceUnavailable(reason)


def collect_source(repo, data_dir, company, source_id, credit_code='', *, task=None, wait=QUEUE_WAIT):
    """Collect once, save canonical evidence/signals, and finalize exactly one task.

    Invalid manual requests raise before creating a task. A research task already queued
    when its source is disabled is finalized as skipped without calling the collector.
    Exceptions never copy SDK/HTTP messages, headers, or credentials into task records.
    wait：浏览器来源排队等浏览器的上限（秒）；对话内调用给短预算，页面与一键调研用默认值。
    """
    store = SignalSourceStore(repo)
    try:
        validate_source(store, source_id)
    except SourceUnavailable as exc:
        if task is None:
            raise
        task.update(status='skipped', message=str(exc), count=0, updated_at=now())
        repo.update_task(task)
        return dict(status=task['status'], message=task['message'], signals=[], task=task)

    if task is None:
        identity = repo.resolve_company(company, credit_code)
        task = repo.create_task('signal_' + source_id, identity['name'])
    else:
        identity = None
    saved = []
    status, message = 'failed', '信号采集失败，请检查来源配置与本地依赖后重试。'
    try:
        from . import collectors, llm_industry, local, paid, patents
        from .service import persist_outcome
        identity = identity or repo.resolve_company(company, credit_code)
        spec = SIGNAL_SOURCES[source_id]
        from_local = spec['transport'] == 'local'
        from_paid = spec['transport'] == 'http_api' and spec['tier'] == 'paid'
        from_llm = spec['transport'] == 'llm'
        from_web = spec['transport'] == 'web_api'
        if from_local:
            outcome = local.collect(source_id, identity['name'], repo=repo, identity=identity)
        elif from_web:
            # 免费网络接口（无密钥）：Google Patents 一类，检索快、无需人工介入。
            # 传实体不传名：专利申请人集（登记名+确认的关联申请人）与确认态都在实体上。
            outcome = patents.collect(identity)
        elif from_paid:
            outcome = paid.collect(source_id, identity['name'], client=store.client(source_id))
        elif from_llm:
            # 模型判断的上下文 = 已存材料（快照/公告等，不含岗位列表噪声）；判断全文存证据。
            # 两个 llm 来源各喂各的：行业判断读快照/公告（评价原文是噪声，会挤掉真材料）；
            # 舆情提炼（rubric-11）只读 web_review 评价材料，样本闸门在 reviews_llm 里挡。
            materials = repo.evidence(company=identity['name'], include_job_postings=False)
            if source_id == 'llm_reviews':
                from . import reviews_llm
                outcome = reviews_llm.collect(identity['name'],
                                              [item for item in materials if item.get('kind') == 'web_review'])
            else:
                outcome = llm_industry.collect(identity['name'],
                                               [item for item in materials if item.get('kind') != 'web_review'])
        else:
            # 按 transport 判定而不是 FLOWS 成员：社交流（social.py）在 collectors.collect 里
            # 懒加载注册，模块级 FLOWS 表不含它们，按表判会漏传浏览器模块。
            browser_module = importlib.import_module('..browser', __package__) if spec['transport'] == 'browser_page' else None
            outcome = collectors.collect(source_id, identity['name'], browser_module=browser_module, data_dir=data_dir,
                                         repo=repo, identity=identity, wait=wait, turn=task_progress(repo, task))
        key = store.stored(source_id).get('key', '') if from_paid else ''
        # Inspect nested strings before persistence, including credentials with JSON escapes.
        if key and contains_key(outcome, key):
            raise ValueError('unsafe source response')
        status = outcome['status']
        # cancelled：浏览器排队中被用户取消（browser_queue），本轮没执行，属正常终态而非异常。
        if status not in {'completed', 'partial', 'identity_pending', 'needs_login', 'needs_verification', 'backoff',
                          'unsupported', 'failed', 'skipped', 'cancelled'}:
            raise ValueError('invalid collector status')
        message = str(outcome['message'])
        kind = (local.DERIVED_KIND if from_local else paid.PAID_KIND if from_paid
                else 'llm_judgment' if from_llm else 'disclosure')
        # Keep successful records if one later signal cannot be saved; count only saved signals.
        for signal in outcome['signals']:
            if signal.get('review'):
                # 社交流（social.py）「只落证据、不产信号」的行。web_review 是评价原文：条数由本地
                # 统计（local.py → employee_review_sample）聚出，方向由 llm_reviews 手动提炼——原文、
                # 计数、判断三层分开。web_company_profile 是名录站的企业信息快照（职友集的公司概况/
                # 工资统计/工商信息），不是员工评价，上面两条评价通路都不读它。证据身份含内容哈希，
                # 同页重采幂等不重复计数。
                kind = signal.get('kind') or 'web_review'
                if kind not in REVIEW_MATERIAL_KINDS:
                    raise ValueError('invalid review material kind')
                evidence = repo.save_evidence(dict(title=signal.get('title') or f"{identity['name']} 评价材料",
                                                   company=identity['name'], kind=kind,
                                                   text=signal.get('text') or '', url=signal.get('url', '')),
                                              source_id)
                saved.append(evidence)
                continue
            saved.extend(persist_outcome(repo, identity, source_id, {**outcome, 'signals': [signal]}, kind))
    except ModuleNotFoundError:
        status, message = 'unsupported', '采集模块或可选依赖尚未安装，本轮未完成信号采集。'
    except Exception:
        logger.exception('信号采集失败：%s「%s」', source_id, company)
        status = 'partial' if saved else 'failed'
        message = ('部分信号已保存，其余信号采集或保存失败，请检查来源后重试。' if saved
                   else '信号采集失败，请检查来源配置与本地依赖后重试。')
    finally:
        task.update(status=status, message=message, count=len(saved), updated_at=now())
        repo.update_task(task)
    return dict(status=status, message=message, signals=saved, task=task)
