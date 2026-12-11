"""采集管线编排：页面端点与 Agent 内置工具共用同一条通路。

main.py 的 /api/collect、/api/company/lookup、/api/company-research、/api/browser/collect
与 general_agent 的 company_web_lookup / collect_jobs 工具都委托到这里，采集路由、落库
口径、任务状态机只有这一份事实。模块按名懒加载（importlib 每次调用时查 sys.modules，
测试替身依旧有效）；这里不感知 HTTP，缺依赖抛 ModuleNotFoundError 由调用方翻译。
"""
import importlib
import logging

from .browser_queue import QUEUE_WAIT, task_progress


logger = logging.getLogger(__name__)


def _module(name):
    return importlib.import_module("." + name, __package__)


def execute_lookup(repo, data_dir, channel, company, task=None, wait=QUEUE_WAIT, priority=False):
    """企查查/天眼查公开页快查：卡片按解析出的精确主体名归档成证据（identity 去重，重复查询幂等）。

    返回 (outcome, saved)：outcome 是 company_lookup.collect 的原始结果（状态与卡片），
    saved 是落库后的证据 payload，调用方按会话范围决定哪些可引用。
    wait：浏览器被占用时的排队上限（秒）；对话内调用给短预算，页面 / 一键调研用默认值。
    priority：走优先道（用户正守着快查面板等结果时为 True，只需等当前持有者做完）。
    """
    if task is None:
        task = repo.create_task(channel, company)
    logger.info('公司快查开始：%s「%s」', channel, company)
    outcome = _module('company_lookup').collect(channel, company, browser_module=_module('browser'), data_dir=data_dir,
                                                wait=wait, priority=priority,
                                                turn=task_progress(repo, task, working='快查进行中'))
    saved = []
    for card in outcome.get('cards', []):
        saved.append(repo.save_evidence(dict(title=card['name'], company=card['name'], kind='web_company_profile',
                                             text=card['text'], url=card.get('url', '')), channel))
    # 卡片并入终态更新（2026-12-09 B5）：单次原子写，消费方轮询到终态即可取卡片，
    # 不存在「状态已终态、卡片还没挂上」的读穿窗口。
    task.update(status=outcome.get('status', 'failed'), message=outcome.get('message', '快查未完成'),
                count=len(saved), cards=outcome.get('cards', []))
    repo.update_task(task)
    logger.info('公司快查结束：%s「%s」状态=%s 卡片=%s', channel, company, outcome.get('status'), len(saved))
    return outcome, saved


def persist_collection(repo, task, result):
    jobs = [repo.save_job(item, task["source"]) for item in result.get("jobs", [])]
    evidence_count = 0
    for item in result.get("evidence", []):
        evidence = repo.save_evidence(item, task["source"])
        if item.get("kind") != "job_posting":
            evidence_count += 1
        for job in jobs:
            if item.get("url") and item.get("url") == job["url"] and item.get("company") == job["company"]:
                repo.link_evidence(job["id"], evidence["id"])
    task.update(status=result.get("status", "failed"), message=result.get("message", "采集完成"), count=len(jobs) + evidence_count)
    repo.update_task(task)
    logger.info('采集落库完成：%s「%s」状态=%s 岗位=%s 证据=%s', task['source'], task['query'],
                task['status'], len(jobs), evidence_count)
    return {"task": task, "jobs": [repo.job(job["id"]) for job in jobs]}


def execute_collection(repo, data_dir, source, query, task, location='', limit=10, use_browser=False, wait=QUEUE_WAIT):
    connectors = _module("connectors")
    logger.info('采集开始：%s「%s」城市=%s 上限=%s', source, query, location, limit)
    # 浏览器被占用时排队（先来后到），排队位写进任务消息；wait 是排队上限，对话内调用给短预算。
    turn = {**task_progress(repo, task), 'wait': wait}
    if use_browser or source in connectors.BROWSER_SOURCES:
        result = _module("browser").collect(source, query, location=location, limit=limit, data_dir=data_dir, turn=turn)
        return persist_collection(repo, task, result)
    result = connectors.collect(source, query, location=location, limit=limit, cache_dir=data_dir / "cache")
    if result.get('status') in ('needs_verification', 'needs_login') and source in _module("browser").PAGES:
        # 直连被风控/要求登录（BOSS 直连每次必触发验证）：自动降级走项目浏览器通道。浏览器没开会
        # 拉起窗口，需人工登录/验证时页面顶到前台——用户完成后重试即可，不该只收到一句提示。
        logger.info('直连被拦（%s），自动降级项目浏览器通道：%s「%s」', result.get('status'), source, query)
        result = _module("browser").collect(source, query, location=location, limit=limit, data_dir=data_dir, turn=turn)
    return persist_collection(repo, task, result)


def run_collection(repo, data_dir, source, query, location, limit, use_browser=False, wait=QUEUE_WAIT):
    task = repo.create_task(source, query)
    try:
        return execute_collection(repo, data_dir, source, query, task, location, limit, use_browser, wait)
    except Exception:
        logger.exception('采集失败：%s「%s」', source, query)
        task.update(status="failed", message="采集未完成，请检查来源状态及本地依赖后重试")
        repo.update_task(task)
        return {"task": task, "jobs": []}


# 一键补数据收尾步的每家详情上限：jd 具体度闸门要 3 条完整 JD，留足余量又控制时长（每条 2s 间隔）。
DETAIL_BATCH_LIMIT = 10


def company_pending_details(repo, company, sources=None):
    """该公司实体（名+别名）名下、支持详情读取（boss/智联）且尚未完整的岗位。

    company-research 的岗位渠道只存列表摘要；jd_specificity 与薪资分层要的完整 JD 得逐条读
    详情页。实体口径与 reliability/local.py 一致：别名并集规范化精确比对，绝不模糊匹配。
    sources（2026-12-11）：资料库检索带渠道勾选时只补所选渠道的岗位——用户本轮没勾 boss
    就不该看到浏览器打开 boss（待补岗位是历史采集存量，留给勾了该渠道的轮次再补）。"""
    details = _module('job_details')
    entity = repo.resolve_company(company)
    raw = [entity['name'], *(entity.get('aliases') or [])]
    names = {repo.normalise_name(item) for item in raw if str(item or '').strip()}
    allowed = set(details.DETAIL_SOURCES) if sources is None else set(details.DETAIL_SOURCES) & set(sources)
    return [job for job in repo.jobs()
            if repo.normalise_name(job.get('company', '')) in names
            and job.get('source', '') in allowed
            and job.get('description_status') != 'complete'][:DETAIL_BATCH_LIMIT]


def run_company_details(repo, company, task, ids):
    """company-research 的收尾步：渠道串行跑完后，把该公司待补岗位逐条读成完整 JD。

    逐条读取由 browser_queue 领号排队（2026-12-11 批次 2）：岗位档案页的批量补采在跑时，
    两批逐条交错进行，不再跳过本家（此前「批量锁被占就跳过」在 4 周里造成 16 次详情补读丢失）。"""
    details = _module('job_details')
    details.run_batch(repo, task, limit=len(ids), ids=ids,
                      message=f'正在补读「{company}」完整JD，逐条保存，可在中断后继续')
