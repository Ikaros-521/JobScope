"""一键完备（公司多平台检索）的启动函数（2026-12-11 自 api_reliability 的路由体抽出）。

抽出来的原因：同一个管线现在有两个入口——岗位页 / 横评 / 资料库的显式「一键完备」，以及
标星、已投递触发的自动预消化（predigest.py，易用性批次 4 杠杆 D）。两条路必须走同一份
编排，不许各写一套再漂移。路由层只做 HTTP 映射（ResearchRejected / SourceUnavailable → 状态码）。

管线语义与抽出前逐字一致（既有用例是行为快照）：
岗位渠道（公告 + 快查 + 岗位板）→ 补完整 JD → 逐信号来源 → 材料抽取 → 重算求职参考。
每一步单独隔离失败；worker 线程自己绑定设置中心的模型配置（contextvar 不跨线程，D1）。

auto=True（自动预消化）与手动入口的两点差别：
- local_first：worker 一上来先用本地已存材料把求职参考算一遍（不联网、不调模型）——用户点开
  详情时参考已经在，后面的浏览器步骤排队慢慢补；
- 调用方传 with_industry_llm=False：AI 行业判断是 manual_only 来源（消耗模型额度），自动路径不追加。
"""
import logging
import threading

from . import collect_service
from .models import CompanyResearchInput
from .repository import now

logger = logging.getLogger(__name__)


class ResearchRejected(ValueError):
    """启动前的校验没过：带 HTTP 状态码，由路由层转成响应。"""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def start_company_research(repo, data_dir, data: CompanyResearchInput, *, auto=False):
    """排定并启动一次一键完备；返回 {'tasks': [...]}（与端点响应同形）。

    校验失败抛 ResearchRejected / SourceUnavailable，此时不建任务、不起线程。"""
    from .reliability.collection import collect_source, validate_source
    from .reliability.sources import SIGNAL_SOURCES, SignalSourceStore
    company = data.company.strip()
    store = SignalSourceStore(repo)
    # Freeze source IDs before creating any task/thread. Paid sources require explicit selection;
    # unverified GSXT remains a manual option rather than silently running on every research.
    selected = data.signal_sources
    if selected is None:
        # manual_only 来源（AI 行业判断，消耗模型额度）与付费源一样不进默认选择。
        selected = [source for source, spec in SIGNAL_SOURCES.items()
                    if spec['tier'] == 'free' and spec['implemented'] and spec['status'] == 'available'
                    and not spec.get('manual_only') and store.ready(source)]
    if len(set(selected)) != len(selected):
        raise ResearchRejected('信号来源不能重复')
    # validate_source 抛出的 SourceUnavailable 原样冒给路由层（带状态码），这里不包不改。
    for source in selected:
        validate_source(store, source)
    # 一键完备（2026-11-17）：默认研究自动追加 AI 行业判断（manual_only 的额度成本由用户
    # 显式关闭 with_industry_llm 或在设置里禁用来源来豁免）。显式 signal_sources 是用户的
    # 指名选择（含空列表），完全尊重、绝不追加。只在来源当前可用时排队；执行时
    # collect_source 会再校验一次，禁用/未配置模型的任务收尾为 skipped，不阻塞全链。
    if data.signal_sources is None and data.with_industry_llm and store.ready('llm_industry'):
        selected = (*selected, 'llm_industry')
    selected = tuple(sorted(selected, key=lambda source: SIGNAL_SOURCES[source]['transport'] == 'local'))
    # 检索渠道勾选（2026-12-10）：None = 默认全渠道（一键完备/横评不变）；
    # 显式列表只跑所选（资料库把巨潮/快查/岗位渠道做成勾选，空列表 = 纯信号模式）。
    default_plan = ['cninfo', 'qcc', 'tyc', 'boss', 'zhaopin', '51job', 'liepin']
    if data.channels is None:
        plan = default_plan
    else:
        unknown = [channel for channel in data.channels if channel not in default_plan]
        if unknown:
            raise ResearchRejected(f"未知的检索渠道：{'、'.join(unknown)}")
        plan = list(dict.fromkeys(data.channels))
    # Keep existing detail supplementation before signals and local statistics.
    # 待补详情岗位按渠道勾选过滤（2026-12-11）：本轮没勾的渠道不开它的浏览器（含 boss 存量补读）。
    detail_ids = [job['id'] for job in collect_service.company_pending_details(repo, company, sources=plan)]
    # auto 标记落在任务体上：自动预消化的限速按它计数，任务记录里也看得出这一批是谁发起的。
    mark = {'auto': True} if auto else {}
    channel_tasks = [repo.create_task(source, company, **mark) for source in plan]
    tasks = list(channel_tasks)
    detail_task = repo.create_task('job_details', company, **mark) if detail_ids else None
    if detail_task is not None:
        tasks.append(detail_task)
    signal_tasks = [(source, repo.create_task('signal_' + source, company, **mark)) for source in selected]
    tasks.extend(task for _, task in signal_tasks)
    # 材料抽取排在信号采集之后、重算之前：本轮快查卡片与公告要喂给抽取器出 team_size 等
    # 信号，抽取完再重算，报告一次到位（单岗完整路径不再要用户手动点「提取资料数字」）。
    extract_task = repo.create_task('reliability_extract', company, **mark) if data.with_extract else None
    if extract_task is not None:
        tasks.append(extract_task)
    compute_task = repo.create_task('reliability_compute', company, **mark)
    tasks.append(compute_task)

    def fail(task, message):
        task.update(status='failed', message=message, updated_at=now())
        repo.update_task(task)

    def worker():
        # 请求线程的模型配置不跨线程（contextvar）：worker 必须显式绑定，否则线程里只剩环境变量
        # 兜底（mode=disabled），AI 行业判断 / 舆情提炼 / 材料抽取会被静默跳过（2026-12-11 D1：
        # 设置中心绑定的渠道对这条主路径自 11-11 起从未生效）。
        from .settings import ModelSettings, environment, use_config
        try:
            config = ModelSettings(repo).effective()
        except Exception:
            # 读不出配置也不让任务悬在「进行中」：按线程级兜底（环境变量）继续，模型步骤如实 skipped。
            logger.exception('读取模型配置失败，一键调研按环境变量兜底继续：「%s」', company)
            config = environment()
        with use_config(config):
            run_pipeline()

    def run_pipeline():
        logger.info('一键调研开始：「%s」渠道=%s 信号源=%s 待补JD=%s',
                    company, ','.join(plan), ','.join(selected) or '无', len(detail_ids) if detail_task else 0)
        if auto:
            # 本地免费层先算（自动预消化）：只用手头已存材料，毫秒级、不联网不调模型。
            # 失败不阻塞——管线收尾还会再算一次。
            try:
                from .reliability.service import ReliabilityService
                ReliabilityService(repo).recompute(company)
            except Exception:
                logger.exception('本地参考先算失败（不影响后续采集）：「%s」', company)
        try:
            for source, task in zip(plan, channel_tasks):
                try:
                    if source in ('qcc', 'tyc'):
                        collect_service.execute_lookup(repo, data_dir, source, company, task)
                    else:
                        collect_service.execute_collection(repo, data_dir, source, company, task, limit=data.limit)
                except Exception:
                    logger.exception('渠道检索失败：%s「%s」', source, company)
                    fail(task, '该渠道检索失败，已跳过；不影响其他渠道')
            if detail_task is not None:
                try:
                    collect_service.run_company_details(repo, company, detail_task, detail_ids)
                except Exception:
                    logger.exception('完整JD补读失败：「%s」', company)
                    fail(detail_task, '完整JD补读失败，可在岗位档案里单独重试')
            for source, task in signal_tasks:
                try:
                    # collect_source rechecks current settings and reuses this queued task.
                    collect_source(repo, data_dir, company, source, task=task)
                except Exception:
                    logger.exception('信号来源采集失败：%s「%s」', source, company)
                    fail(task, '该信号来源采集失败，已跳过；不影响其他来源')
            if extract_task is not None:
                try:
                    from .reliability.service import run_signal_extract
                    # run_signal_extract reuses this queued task; skipped（无可抽材料）属正常终态。
                    run_signal_extract(repo, company, task=extract_task)
                except Exception:
                    logger.exception('材料抽取失败：「%s」', company)
                    fail(extract_task, '材料抽取失败，可单独重试；不影响已采集的信号')
            try:
                from .reliability.service import ReliabilityService
                ReliabilityService(repo).recompute(company, refresh_local=False)
                compute_task.update(status='completed', message='已按当前保存的材料重算求职参考报告',
                                    count=1, updated_at=now())
                repo.update_task(compute_task)
            except Exception:
                logger.exception('求职参考报告重算失败：「%s」', company)
                fail(compute_task, '求职参考报告重算失败，可单独重新计算')
            logger.info('一键调研完成：「%s」', company)
        finally:
            # Even a helper returning early must not leave a permanently running task.
            for task in tasks:
                if task['status'] in ('running', 'pending'):
                    fail(task, '该步骤未完成，可单独重试')

    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception:
        for task in tasks:
            fail(task, '后台任务未能启动，请重试')
    return {"tasks": tasks}
