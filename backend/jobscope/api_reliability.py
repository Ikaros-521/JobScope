"""求职参考与采集编排的路由层（2026-11-17 自 main.py 拆出的第一刀）。

这一簇共用同一批依赖（repo、data_dir、collect_service 编排）与同一批产品概念：
一键完备（company-research）、求职参考报告、信号采集/抽取、横评对照、工资基线、来源健康。
main.py 只保留设置、岗位档案、导入、对话等其余端点，并在装配时调用本模块的 register()。

拆分纪律：
- 端点行为、路径、状态码与拆分前完全一致；865 个既有测试就是行为快照，不许漂移。
- reliability 子模块保持函数级 import（包 __init__ 零导入），浏览器与模型依赖不进无关请求路径。
- 这里不做任何 HTTP 之外的新逻辑；要改管线语义去 collect_service / reliability 层。
"""
import logging
import threading

from fastapi import HTTPException, Query
from fastapi import Path as PathParam

from .models import (CompanyResearchInput, ConfirmIdentityInput, PatentApplicantsInput, ReliabilityInput,
                     SignalCollectInput, SignalExtractInput, WageBaselineImportInput)
from .repository import Repository, now

logger = logging.getLogger(__name__)


def register(app, repo, data_dir):
    """把本簇端点挂到 app 上；依赖经 create_app 闭包传入，与 main.py 原装配一致。"""

    @app.post("/api/company-research")
    def company_research(data: CompanyResearchInput):
        # 管线本体在 research_pipeline.start_company_research（2026-12-11 抽出）：显式「一键完备」与
        # 标星 / 已投递的自动预消化（predigest.py）共用同一份编排，这里只做 HTTP 映射。
        from .research_pipeline import ResearchRejected, start_company_research
        from .reliability.collection import SourceUnavailable
        try:
            return start_company_research(repo, data_dir, data)
        except (ResearchRejected, SourceUnavailable) as exc:
            raise HTTPException(exc.status_code, str(exc)) from None

    # 来源健康度（2026-11-17）：任务状态分三桶，口径与页面 Badge 一致——completed/success 算成功；
    # needs_login / needs_verification / backoff / partial / skipped / degraded / unsupported，以及
    # running（采集进行中）与 cancelled（用户取消）都是「未完成」（要用户动手、来源整体不可用、
    # 进行中或中途停下）——落失败桶会让一次日常采集就把来源显示成挂了；其余（failed）算失败。
    # 消息原样引用任务记录，这里不产出任何新的诊断结论，也不猜失败原因。
    HEALTH_OK = {'completed', 'success'}
    HEALTH_ATTENTION = {'needs_login', 'needs_verification', 'backoff', 'partial', 'skipped', 'degraded',
                        'unsupported', 'running', 'cancelled'}

    @app.get('/api/sources/health')
    def sources_health():
        """按最近 100 次任务聚合各来源的成功/未完成/失败分布与最近结果。

        没有任务记录的来源不出现（没跑过就不装作健康或异常）；stats 按「最近一次任务时间」倒序，
        最近成功时间取窗口内最后一次成功任务。"""
        stats: dict[str, dict] = {}
        for task in reversed(repo.tasks()):
            item = stats.setdefault(task['source'], dict(source=task['source'], total=0, ok=0, attention=0,
                                                         failed=0, last_run_at='', last_ok_at='',
                                                         last_status='', last_message=''))
            item['total'] += 1
            item['last_run_at'] = task.get('created_at', '')
            item['last_status'] = task.get('status', '')
            item['last_message'] = task.get('message', '')
            status = task.get('status', '')
            if status in HEALTH_OK:
                item['ok'] += 1
                item['last_ok_at'] = task.get('created_at', '')
            elif status in HEALTH_ATTENTION:
                item['attention'] += 1
            else:
                item['failed'] += 1
        result = sorted(stats.values(), key=lambda item: item['last_run_at'], reverse=True)
        return {'window': '最近 100 次任务', 'sources': result}

    # 求职参考分析。路径挂在 /api/companies/{company}/... 与 /api/reliability/... 之下，
    # 与 /api/companies 列表端点按完整路径匹配，不受注册顺序影响。
    # 参数化路径一律带长度上限，percent-decode 由 Starlette 完成，取值先过实体归一的规范化再使用：
    # 写路径（POST 重算、POST 采集）用 resolve_company 确保实体存在，读路径（GET）用 find_company
    # 同口径查找、查不到就是没有，绝不因为一次拼错的查询留下 companies 行；
    # 出站 URL 由 collectors 用 urlencode 拼接，这里不存在原样插值。
    # reliability 子模块全部走函数级 import：包的 __init__ 保持零导入，浏览器与模型依赖
    # 就不会被打进不需要它们的请求路径。

    @app.post('/api/companies/{company}/reliability')
    def recompute_reliability(company: str = PathParam(min_length=1, max_length=300), data: ReliabilityInput | None = None):
        from .reliability.service import ReliabilityService
        try:
            return ReliabilityService(repo).recompute(company, data.credit_code if data else '')
        except ValueError as exc:
            # reliability 层抛的 ValueError 都是写给用户看的中文说明（空公司名、措辞命中禁用词）。
            raise HTTPException(422, str(exc)) from exc

    @app.get('/api/companies/{company}/reliability')
    def read_reliability(company: str = PathParam(min_length=1, max_length=300), credit_code: str = Query('', max_length=40)):
        from .reliability.service import ReliabilityService
        try:
            # peek 而不是 latest：GET 是读操作，查一个拼错的名字不该写出 companies 行。
            return {'report': ReliabilityService(repo).peek(company, credit_code)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get('/api/companies/{company}/reliability/history')
    def company_reliability_history(company: str = PathParam(min_length=1, max_length=300), credit_code: str = Query('', max_length=40)):
        """单公司的历史快照与相邻差分。路径只收一个公司：趋势永远只对比这家公司自己的历史，
        没有任何跨公司对比、排名或榜单的入口（红线测试钉住这一点）。"""
        from .reliability.service import ReliabilityService
        try:
            return {'history': ReliabilityService(repo).history(company, credit_code)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def run_in_background(task, action, working_message):
        """单来源采集 / 抽取的后台执行（2026-12-11 D3）。

        任务在响应前就建好（前端立刻轮询得到「采集中/抽取中」）；worker 线程显式绑定模型配置
        （llm 来源与抽取靠它，见 company_research 的 D1 说明）；未预期异常也把任务收尾成
        failed，不留永远「采集中」的僵尸。返回 {task, queued}。"""
        from .settings import ModelSettings, use_config
        task.update(message=working_message, updated_at=now())
        repo.update_task(task)

        def worker():
            try:
                with use_config(ModelSettings(repo).effective()):
                    action()
            except Exception:
                logger.exception('后台采集/抽取失败 task=%s', task['id'])
                task.update(status='failed', message='采集或抽取未完成，请检查来源配置后重试', updated_at=now())
                repo.update_task(task)

        try:
            threading.Thread(target=worker, daemon=True, name='signal-action').start()
        except Exception:
            task.update(status='failed', message='后台任务未能启动，请重试', updated_at=now())
            repo.update_task(task)
        return {'task': task, 'queued': True}

    @app.post('/api/companies/{company}/signals/collect')
    def collect_company_signals(data: SignalCollectInput, company: str = PathParam(min_length=1, max_length=300),
                                wait: bool = Query(False)):
        """单来源信号采集。默认后台执行：入参校验（400/409/422）仍在请求内同步完成，其余立即
        返回 {task, queued}，调用方轮询 /api/tasks/{id} 到终态。

        2026-12-11 D3：浏览器与模型来源要 4~127 秒，原先在请求线程里同步跑完再返回——前端干等、
        线程池被占（p90 92~127 秒）。wait=true 仅供脚本 / 自动化显式等完整结果（同一条
        collect_source 管线，不另起编排），界面不得使用（tests/test_frontend_style.py 守卫）。"""
        from .reliability.collection import SourceUnavailable, collect_source, validate_source
        from .reliability.sources import SignalSourceStore
        try:
            validate_source(SignalSourceStore(repo), data.source)
            task = repo.create_task('signal_' + data.source, repo.resolve_company(company, data.credit_code)['name'])
        except SourceUnavailable as exc:
            raise HTTPException(exc.status_code, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

        def run():
            return collect_source(repo, data_dir, company, data.source, data.credit_code, task=task)

        if wait:
            try:
                return run()
            except SourceUnavailable as exc:
                raise HTTPException(exc.status_code, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        return run_in_background(task, run, '采集中')

    @app.post('/api/companies/{company}/identity')
    def confirm_company_identity(data: ConfirmIdentityInput, company: str = PathParam(min_length=1, max_length=300)):
        """主体确认（2026-12-04）：用户从候选中选定公司后绑定统一社会信用代码。

        名字只是搜索词，信用代码才是身份——绑定后实体进入 confirmed 态，信号采集按码选卡、
        归并扫描按码互斥，同名不同城的两家公司从此各自独立。绑定只写强键实体，绝不合并同名
        不同码的实体（错合并比漏合并更糟）。search_keyword 是发起检索的原始搜索词（岗位侧
        公司名常是简称），一并登记为别名，岗位侧按短名采集/读报告都解析到这家实体。"""
        try:
            entity = repo.confirm_identity(company, data.credit_code, data.search_keyword)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {'entity': entity, 'state': 'confirmed',
                'message': f'已确认主体「{entity["name"]}」（统一社会信用代码 {entity["credit_code"]}），'
                           '后续采集将按信用代码对准这家公司。'}

    @app.get('/api/companies/{company}/identity')
    def read_company_identity(company: str = PathParam(min_length=1, max_length=300)):
        """实体身份确认态（只读）：confirmed / unconfirmed / None（库里没有该实体）。"""
        return repo.identity_state(company)

    @app.post('/api/companies/{company}/patent-applicants')
    def confirm_patent_applicants(data: PatentApplicantsInput, company: str = PathParam(min_length=1, max_length=300)):
        """专利申请人确认（2026-12-10）：分公司专利常登记在母公司等关联主体名下。

        GP assignee 没有信用代码可对，归属主体由用户显式确认，整表替换（空数组=清空）；
        主体未确认（未绑码）时拒绝登记。落库后 Google Patents 按「登记名 + 这些申请人」
        OR 并集检索（专利族口径天然去重，母子主体同挂一件专利不重复计数）。"""
        try:
            entity = repo.set_patent_applicants(company, data.names)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        names = entity.get('patent_applicants') or []
        listing = '、'.join(names) if names else '（空，仅按工商登记名检索）'
        return {'entity': entity, 'patent_applicants': names,
                'message': f'已登记「{entity["name"]}」的专利申请人 {len(names)} 项：{listing}。'
                           '后续 Google Patents 采集按登记名与这些申请人并集检索。'}

    @app.post('/api/companies/{company}/signals/extract')
    def extract_company_signals(data: SignalExtractInput, company: str = PathParam(min_length=1, max_length=300),
                                wait: bool = Query(False)):
        """把已存材料喂给抽取器：手动导入的公告与材料不会自己变成信号。

        管线在 reliability.service.run_signal_extract（与 Agent 的 signal_extract 工具共用），
        这里只做 HTTP 包装；identity 是管线给工具层的内部信息，不进响应。
        默认后台执行并立即返回 {task, queued}（2026-12-11 D3：一次模型调用 8~130 秒）；
        wait=true 仅供脚本 / 自动化，语义同采集端点。"""
        from .reliability.service import run_signal_extract
        try:
            task = repo.create_task('reliability_extract', repo.resolve_company(company, data.credit_code)['name'])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

        def run():
            result = run_signal_extract(repo, company, data.credit_code, limit=data.limit, max_tokens=data.max_tokens,
                                        task=task)
            result.pop('identity', None)
            return result

        if wait:
            try:
                return run()
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        return run_in_background(task, run, '抽取中')

    @app.get('/api/reliability/sources')
    def reliability_sources():
        from .reliability.sources import SignalSourceStore
        return {'sources': SignalSourceStore(repo).public()}

    # ── 工资基线（2026-11-17）：人社局工资指导价位的手动导入，pay 维度的同城对照兜底 ──

    @app.get('/api/wage-baselines')
    def list_wage_baselines():
        return {'baselines': repo.wage_baselines()}

    @app.post('/api/wage-baselines/import')
    def import_wage_baselines(data: WageBaselineImportInput):
        from .reliability.wage_baseline import parse
        rows, errors = parse(data.csv)
        saved = repo.save_wage_baselines(rows) if rows else 0
        return {'saved': saved, 'errors': errors}

    @app.delete('/api/wage-baselines/{baseline_id}')
    def delete_wage_baseline(baseline_id: str = PathParam(min_length=1, max_length=40)):
        if not repo.delete_wage_baseline(baseline_id):
            raise HTTPException(404, '工资基线不存在或已删除')
        return {'deleted': baseline_id}

    @app.get('/api/reliability/compare')
    def reliability_compare(q: str = Query('', max_length=300), page_size: int = Query(50, ge=1, le=100),
                            companies: str = Query('', max_length=2000),
                            own_min: int = Query(0, ge=0, le=10), city_min: int = Query(0, ge=0, le=10)):
        """横评页的只读数据源，两种取法共用一条路径（可靠性面保持在登记过的七条上）：

        - 不带 companies：候选列表。实体表全量（含未算过的公司），分数照实 null，按名称排序。
        - 带 companies（'|' 分隔，≤8 家）：各家的岗位分层概要（职类构成 + 职类×经验×学历逐层
          报价对照）。薪资依赖岗位构成，公司级中位数跨公司不可比——分层口径与 job_stats.pay_analysis
          完全同源（同层同城、本公司 ≥2 条且同层 ≥5 条才给中位数），页面数字与报告口径一致。
          每家按实体口径（名称+别名）聚岗位，与候选列表的 jobs_count 同口径——主体归并后
          别名名下的岗位立即计入分层。
          own_min/city_min 是横评页「对比口径」下拉的入图门槛（0=用默认值）：只放宽哪些层
          出中位数，数据与报告同源，**不影响任何报告数字与分数**。
        """
        if companies.strip():
            from .reliability import job_stats
            names = [name.strip() for name in companies.split('|') if name.strip()][:8]
            all_jobs = repo.jobs()
            rows = []
            for name in names:
                identity = repo.find_company(name)
                if identity:
                    keys = {Repository.normalise_name(value) for value
                            in [identity['name'], *(identity.get('aliases') or [])] if str(value or '').strip()}
                else:
                    keys = {Repository.normalise_name(name)}
                breakdown = dict(own_min=own_min, city_min=city_min) if own_min > 0 or city_min > 0 else {}
                rows.append(dict(company=name, **job_stats.stratum_breakdown(all_jobs, keys, **breakdown)))
            return {'companies': rows}
        return repo.compare_page(q, page_size)
