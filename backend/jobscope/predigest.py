"""事件驱动预消化（2026-12-11 易用性批次 4，杠杆 D）：岗位进入管理篮子的那一刻，后台把这家
公司的求职参考先备好。

为什么：147 份参考报告里，星标岗位只覆盖 24/38、已投递 9/22——报告只在用户点开详情或手动
「一键完备」时才有人算；等要看的时候才采，于是要么等 1~2 分钟，要么被推去让 Agent「补齐」
（每次 4~9 分钟）。改成事件驱动 + 补位：标星 / 同步收藏 / 标记已投递时就后台备好，点开详情时
参考已经在（本地层毫秒级先算，浏览器步骤排队慢慢补）；限速挡下的、以及改造前就在篮子里的
存量，由补位循环按同样的节奏慢慢补齐。

digest_tracked_jobs 是「岗位进入管理篮子」的统一副作用入口，做两件事：
- 标星即评估（analyze_runs.auto_analyze_for_stars，原有，每日上限 20）；
- 标星即补齐参考（本模块）：与岗位页「一键完备」同一条管线（research_pipeline.start_company_research）。
  auto 模式 = 本地层先算 + 不追加 AI 行业判断（manual_only 来源，额度成本由用户显式选择）；
  材料抽取保留（每家公司 1 次模型调用，未配置模型时如实 skipped）。

自动访问企查查 / 天眼查 / 岗位板的频率必须有上限（方案 §9 风险 2：预消化会抬高风控暴露），
所以有四道闸（任一不过就跳过：不报错、不排队等）：
- 总开关 auto_research_on_star（设置中心，默认开）；
- 在途去重：这家公司已有在跑 / 排队的检索或信号任务（含手动发起的）；
- 新鲜度：AUTO_RESEARCH_TTL_DAYS 天内跑完过一键完备的公司不重复访问外部站点（失败的给
  FAILED_COOLDOWN 短冷却，见 Repository.researched_companies_since）；
- 限速：每小时最多 AUTO_RESEARCH_HOURLY_CAP 家、每天 AUTO_RESEARCH_DAILY_CAP 家（手动
  「一键完备」不计、不受限）。

补位循环（AutoResearch.start，随应用启停）：事件那一刻放不下的（限速）和改造前就在篮子里的
存量，每 DRAIN_INTERVAL 秒看一眼——限速有余量、且没有在途的自动批次时放下一家。所以自动
访问外部站点的节奏是常数（约 10 分钟一家），不随篮子大小变化；用户正等的交互操作走浏览器
队列的优先道，不被它挡。

预消化是标星 / 投递的副作用：任何异常都不许反过来让标星、入库、同步失败（只记日志、返回 0）。

线程与配置：评估与一键完备各起自己的线程并在其中绑定设置中心的模型配置；会从没有请求上下文
的线程进来（收藏同步、投递同步的 worker、补位循环），所以规划阶段的闸与来源就绪判断也先
显式绑定生效配置——否则线程里只剩环境变量兜底（与 D1 同类）。
"""
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from .repository import now

logger = logging.getLogger(__name__)

AUTO_RESEARCH_TTL_DAYS = 7
AUTO_RESEARCH_HOURLY_CAP = 6
AUTO_RESEARCH_DAILY_CAP = 30
FAILED_COOLDOWN = timedelta(hours=1)
# 补位节奏：启动后先等 first_delay（应用刚起来时让浏览器 / 调度先安顿），之后每 interval 补位一轮。
DRAIN_INTERVAL = 600
DRAIN_FIRST_DELAY = 120
# 测试会话总闸（与 JOBSCOPE_DISABLE_AUTO_SYNC 同一手法）：每个给岗位加星的既有用例都会在后台
# 起一键完备线程，必须在会话级关掉；需要真实流程的用例摘掉这个环境变量。
DISABLE_ENV = 'JOBSCOPE_DISABLE_AUTO_RESEARCH'
# 这些「公司名」拿去检索没有意义（采集器没读到位时的占位）。
NOT_A_COMPANY = {'', '-', '——', '未知', '未知公司', '无', '暂无'}
# 「查在途 → 起管线」必须是一步：两个标星事件并发命中同一家公司时，不能都看到「没有在途」。
_gate = threading.Lock()


def _cutoff(delta):
    return (datetime.now(timezone.utc) - delta).isoformat()


class AutoResearch:
    """挂在 repo.auto_research 上（create_app 装配），与 AnalyzeManager 同一挂法。"""

    def __init__(self, repo, data_dir, interval=DRAIN_INTERVAL, first_delay=DRAIN_FIRST_DELAY):
        self.repo = repo
        self.data_dir = data_dir
        self.interval = interval
        self.first_delay = first_delay
        self.stop_event = threading.Event()
        self.thread = None

    # ---- 补位循环（随应用启停，与 BackupScheduler 同一接法）----

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name='auto-research-drain', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        thread = self.thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _loop(self):
        delay = self.first_delay
        while not self.stop_event.wait(delay):
            delay = self.interval
            try:
                self.drain()
            except Exception:
                logger.exception('自动补齐参考的补位本轮失败（下个周期再试）')

    # ---- 两条入口：事件触发 / 补位 ----

    def _bound_config(self):
        """没有请求上下文的线程里显式绑定生效配置：规划阶段的闸与来源就绪判断要用到它。"""
        from .settings import ModelSettings, use_config
        return use_config(ModelSettings(self.repo).effective())

    def _enabled(self):
        if os.environ.get(DISABLE_ENV) == '1':
            return False
        from .settings import SystemSettingsStore
        return bool(SystemSettingsStore(self.repo).effective().get('auto_research_on_star', True))

    def _rate_state(self):
        """(本小时已发起, 本日已发起) 的自动批次数。"""
        stamp = now()
        return self.repo.count_auto_research_since(stamp[:13]), self.repo.count_auto_research_since(stamp[:10])

    def _capped(self, hourly, daily):
        if hourly < AUTO_RESEARCH_HOURLY_CAP and daily < AUTO_RESEARCH_DAILY_CAP:
            return False
        logger.info('自动补齐求职参考达到限速（小时 %s/%s，日 %s/%s），剩下的等补位循环或手动发起',
                    hourly, AUTO_RESEARCH_HOURLY_CAP, daily, AUTO_RESEARCH_DAILY_CAP)
        return True

    def _start(self, company):
        """为一家公司起自动一键完备；返回这一批的任务（前端据此跟进度），起不来（来源未就绪等）
        只记日志、返回 None。"""
        from .models import CompanyResearchInput
        from .research_pipeline import start_company_research
        try:
            result = start_company_research(self.repo, self.data_dir,
                                            CompanyResearchInput(company=company, with_industry_llm=False),
                                            auto=True)
        except Exception:
            logger.exception('自动补齐求职参考未能启动：「%s」', company)
            return None
        logger.info('自动补齐求职参考已在后台开始：「%s」（%s 步）', company, len(result['tasks']))
        return result['tasks']

    def research_for_jobs(self, job_ids):
        """事件入口：为这批岗位的公司后台补齐求职参考；返回 {'started': 家数, 'tasks': 这一轮起的任务}。"""
        outcome = dict(started=0, tasks=[])
        with self._bound_config():
            if not self._enabled():
                return outcome
            companies = []
            for job_id in dict.fromkeys(job_ids):
                job = self.repo.job(job_id)
                name = str((job or {}).get('company') or '').strip()
                if name and name not in NOT_A_COMPANY and name not in companies:
                    companies.append(name)
            if not companies:
                return outcome
            researched = self.repo.researched_companies_since(_cutoff(timedelta(days=AUTO_RESEARCH_TTL_DAYS)),
                                                               _cutoff(FAILED_COOLDOWN))
            with _gate:
                hourly, daily = self._rate_state()
                for company in companies:
                    if company in researched:
                        continue  # 新鲜：7 天内检索过（或刚失败过），不重复访问外部站点
                    if self.repo.active_task_count(company):
                        continue  # 在途：手动或此前自动发起的还在跑 / 排队
                    if self._capped(hourly + outcome['started'], daily + outcome['started']):
                        break
                    tasks = self._start(company)
                    if tasks:
                        outcome['started'] += 1
                        outcome['tasks'].extend(tasks)
        return outcome

    def drain(self):
        """补位一轮：篮子里还有参考没备好的公司、限速有余量、且没有在途的自动批次时，放下一家。
        返回本轮放行家数（0 或 1）。"""
        with self._bound_config():
            if not self._enabled():
                return 0
            with _gate:
                hourly, daily = self._rate_state()
                if self._capped(hourly, daily):
                    return 0
                if self.repo.auto_research_in_flight():
                    return 0  # 同一时刻只放一批自动的：浏览器队列尽量留给用户正做的操作
                researched = self.repo.researched_companies_since(_cutoff(timedelta(days=AUTO_RESEARCH_TTL_DAYS)),
                                                                   _cutoff(FAILED_COOLDOWN))
                for company in self.repo.starred_companies(skip=researched):
                    if self.repo.active_task_count(company):
                        continue  # 这家有手动发起的在途，换下一家
                    return 1 if self._start(company) else 0
                return 0


def auto_research_for_jobs(repo, job_ids):
    """标星 / 已投递即补齐参考的领域入口。仓储没有装配（直接拿 Repository 跑脚本 / 用例）时不起任何任务。"""
    nothing = dict(started=0, tasks=[])
    manager = getattr(repo, 'auto_research', None)
    if manager is None or not job_ids:
        return nothing
    try:
        return manager.research_for_jobs(job_ids)
    except Exception:
        logger.exception('标星即补齐参考未能启动（标星本身已生效）jobs=%s', len(job_ids))
        return nothing


def digest_tracked_jobs(repo, job_ids):
    """岗位进入管理篮子（标星 / 已投递）的统一副作用入口：评估 + 补齐参考。

    所有把岗位标星、标成已投递的路径收尾时调用（PATCH 路由、捕获篮确认入库、Boss 收藏同步、
    Boss 投递同步、Agent favorite_add）。返回 {'analysis': 起评估数, 'research': 起补齐家数,
    'research_tasks': 补齐任务（随响应回给前端，参考面板据此跟进度）}。"""
    from .analyze_runs import auto_analyze_for_stars
    if not job_ids:
        return dict(analysis=0, research=0, research_tasks=[])
    try:
        analysis = auto_analyze_for_stars(repo, job_ids)
    except Exception:
        logger.exception('标星即评估未能启动 jobs=%s', len(job_ids))
        analysis = 0
    research = auto_research_for_jobs(repo, job_ids)
    return dict(analysis=analysis, research=research['started'], research_tasks=research['tasks'])
