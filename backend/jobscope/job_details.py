"""Read attributable full job descriptions from the user's project Chrome."""

import logging
import re
import threading
import time
from urllib.parse import urlsplit

from . import browser, browser_queue
from .browser_queue import OTHER_PROCESS_MESSAGE, QueueExit, task_progress
from .connectors import plain
from .repository import now

logger = logging.getLogger(__name__)

# 「同时只有一条批量补采」的界面口径锁（岗位档案页：状态面板只展示一条批次任务）。它不再承担
# 浏览器互斥——逐条读取由 browser_queue 领号排队，公司研究 / 对话侧的小批量可以与页面批次交错进行。
batch_lock = threading.Lock()

# innerText excludes hidden anti-copy text and preserves visible line breaks.
DETAIL_SNAPSHOT = r'''return (() => {
  const text = s => document.querySelector(s)?.innerText?.trim() || '';
  const section = [...document.querySelectorAll('.job-detail-section')].find(
    e => e.querySelector('h3')?.innerText?.trim() === '职位描述');
  const description = section?.querySelector('.job-sec-text')?.innerText?.trim() || '';
  return {url: location.href, title: text('.job-banner h1'),
    description, salary: text('.job-banner .salary'),
    conditions: [...document.querySelectorAll('.job-banner .text-desc')].map(e => e.innerText.trim()).join(' · '),
    company: text('.sider-company .company-info'),
    company_profile: text('.job-detail-company .job-sec-text'),
    company_overview: text('.sider-company'),
    address: text('.job-location .location-address') || text('.job-address'),
    page_title: document.title};
})()'''

# 智联详情页的整段 JD 在页面自带的 SSR 状态里；展示类名随改版漂移，状态字段更稳。
ZHAOPIN_DETAIL_SNAPSHOT = r'''return (() => {
  const dp = ((window.__INITIAL_STATE__ || {}).jobDetail || {}).detailedPosition || {};
  return {url: location.href, title: dp.name || '', description: dp.description || '',
    raw_description: dp.jobDesc || '', salary: dp.salary || '', company: dp.companyName || '',
    working_exp: dp.workingExp || '', education: dp.education || '',
    page_title: document.title};
})()'''

# 详情读取只允许这两个已登记的主机与路径形态；其余一律拒绝，防止重放任意页面。
DETAIL_SOURCES = {
    'boss': ('www.zhipin.com', r'/job_detail/[A-Za-z0-9_-]+\.html'),
    'zhaopin': ('www.zhaopin.com', r'/jobdetail/[A-Za-z0-9]+\.htm'),
}


def valid_detail_url(job):
    rule = DETAIL_SOURCES.get(job.get('source'))
    if not rule:
        return False
    try:
        url = urlsplit(job.get('url', ''))
        return (url.scheme == 'https' and url.netloc == rule[0]
                and bool(re.fullmatch(rule[1], url.path))
                and not url.query and not url.fragment)
    except ValueError:
        return False


def _verification_block(snapshot):
    """Both sources interpose a verification or login page instead of the posting."""
    url = snapshot.get('url', '')
    page_title = str(snapshot.get('page_title', ''))
    if any(part in url for part in ('/safe/', '/verify', 'security-check')) or '验证' in page_title or 'Verification' in page_title:
        return dict(status='needs_verification', message='详情页要求人工验证，已暂停补采；请在项目Chrome完成验证后继续')
    if '/login' in url or '/passport' in url:
        return dict(status='needs_login', message='详情页要求重新登录，请在项目Chrome中完成')
    return None


def normalize_detail(job, snapshot):
    blocked = _verification_block(snapshot)
    if blocked:
        return blocked
    # 保存的岗位与快照必须同源同路径（scheme+host+path），防止任意页面冒名覆盖。
    if not valid_detail_url(job) or urlsplit(snapshot.get('url', ''))[:3] != urlsplit(job['url'])[:3]:
        return dict(status='failed', message='详情页岗位标识不一致，未覆盖原岗位')
    if job['source'] == 'zhaopin':
        return _normalize_zhaopin(job, snapshot)
    return _normalize_boss(job, snapshot)


def _normalize_boss(job, snapshot):
    description = snapshot.get('description', '').strip()
    title = snapshot.get('title', '').strip()
    if not title or len(description) < 30 or len(description) > 100000:
        return dict(status='unavailable', message='未取得完整职位描述，可能已下架或页面结构变化；保留原摘要')
    conditions = snapshot.get('conditions', '').strip()
    updated = {**job, 'title': title, 'description': '\n'.join(filter(None, [conditions, description])),
               'description_status': 'complete', 'detail_collected_at': now(),
               'detail_source_url': job['url'], 'detail_transport': 'browser_dom'}
    if snapshot.get('salary'):
        updated['salary'] = snapshot['salary']
    # 「列表公司名是身份范围」的前提是存在列表公司名：链接导入的占位岗位没有可被覆盖的
    # 身份，此时才允许用详情页公司名回填（只取首行，去掉自述区带出的规模/融资等附文）。
    if not str(job.get('company') or '').strip() and snapshot.get('company'):
        updated['company'] = plain(snapshot['company']).split('\n')[0][:300].strip()
    # The listing company is the identity scope; a detail-page name is attributed
    # as a platform statement, not silently substituted as a legal entity.
    company_text = '\n\n'.join(str(snapshot.get(k, '')).strip() for k in
                               ('company', 'company_overview', 'company_profile') if snapshot.get(k))
    evidence = None
    if company_text:
        evidence = dict(title=f"{job['company']} · 招聘平台公司自述", company=job['company'],
                        url=job['url'], kind='company_statement',
                        text='来源为招聘详情页的公司自述及平台展示，非独立核验。\n' + company_text[:100000])
    # 人员情况的确定性通路（2026-11-15）：公司侧栏自述里的「1000-9999人」「10000人以上」
    # 直接解析成一条公司口径规模自述（platform），不依赖模型转写；解析不出就不产出。
    company_size = None
    if evidence:
        interval = re.search(r'(\d[\d,]*)\s*[-~至]\s*(\d[\d,]*)\s*人', company_text)
        if interval:
            low = int(interval[1].replace(',', ''))
            company_size = {'size': low, 'size_max': int(interval[2].replace(',', ''))} if low > 0 else None
        else:
            floor = re.search(r'(\d[\d,]*)\s*人以上', company_text)
            if floor and int(floor[1].replace(',', '')) > 0:
                company_size = {'size': int(floor[1].replace(',', ''))}
    return dict(status='completed', message='完整职位描述已读取并保存，平台自述仍需核实',
                job=updated, company_evidence=evidence, company_size=company_size)


def _normalize_zhaopin(job, snapshot):
    description = str(snapshot.get('description', '') or '').strip()
    if not description and snapshot.get('raw_description'):
        description = plain(snapshot['raw_description'])
    title = str(snapshot.get('title', '') or '').strip()
    if not title or len(description) < 30 or len(description) > 100000:
        return dict(status='unavailable', message='未取得完整职位描述，可能已下架或页面结构变化；保留原摘要')
    # 与搜索页摘要保持同一头部格式，正文整段替换截断预览。
    head = [f'{label}：{plain(snapshot.get(key))}' for label, key in (('经验', 'working_exp'), ('学历', 'education'))
            if plain(snapshot.get(key))]
    updated = {**job, 'title': title, 'description': '\n'.join(head + ['', description]),
               'description_status': 'complete', 'detail_collected_at': now(),
               'detail_source_url': job['url'], 'detail_transport': 'browser_dom'}
    if plain(snapshot.get('salary')):
        updated['salary'] = plain(snapshot['salary'])
    return dict(status='completed', message='完整职位描述已读取并保存；公司为平台展示名称，法定主体未核验',
                job=updated, company_evidence=None)


def read_detail_on_tab(job, tab, attempts=6, interval=1):
    """在已持有的浏览器会话里用现有 tab 读一个岗位详情并校验归一。

    collect_detail（独立补全）与 boss_import 收藏导入的顺带读取共用；tab 由调用方创建与
    关闭，本函数不碰任何锁。导航超时不代表页面不可读，照常尝试快照（与原 collect 一致）。
    """
    try:
        tab.get(job['url'], timeout=20)
    except Exception:
        pass
    script = ZHAOPIN_DETAIL_SNAPSHOT if job.get('source') == 'zhaopin' else DETAIL_SNAPSHOT
    output = None
    for attempt in range(attempts):
        snapshot = tab.run_js(script)
        output = normalize_detail(job, snapshot)
        if output['status'] != 'unavailable':
            break
        if attempt < attempts - 1:
            time.sleep(interval)
    return output


def collect_detail(job, data_dir, turn=None):
    """读一个岗位的完整 JD。

    浏览器被占用就排队（先来后到），排到上限仍没轮到才回 backoff；turn 是领号时的选项
    （browser_queue.task_progress 的返回值，可带 wait），run_batch 逐条传入，排队位写进批次任务的消息。"""
    if not valid_detail_url(job):
        return dict(status='unsupported', message='仅支持已保存的BOSS或智联原始岗位详情链接')
    port = browser._connection(data_dir)
    if not port:
        # 与 browser.collect 同一口径：详情读取自动拉起项目浏览器。配置目录留存历史登录态，
        # 拉起后直接读详情页多半仍有效；确实被登录墙拦下再如实报 needs_login 让用户在该窗口处理。
        started = browser.start(data_dir, job['source'])
        port = browser._connection(data_dir)
        if not port:
            return dict(status='needs_login', message=started.get('message') or '请先打开项目Chrome并登录对应平台')
    tab = None
    output = None
    try:
        with browser.session_turn(data_dir, label=f'读取完整JD：{job.get("title") or ""}', **(turn or {})) as acquired:
            if not acquired:
                return dict(status='backoff', message=OTHER_PROCESS_MESSAGE)
            from DrissionPage import Chromium
            tab = Chromium(f'127.0.0.1:{port}').new_tab()
            output = read_detail_on_tab(job, tab)
            # 登录/验证页要顶到前台；标签埋在堆里等于没提示（与 browser.collect 同款处理）。
            if output['status'] in ('needs_login', 'needs_verification'):
                browser._front(tab)
            return output
    except QueueExit as exc:
        # 排队超时（backoff）、被取消（cancelled）或被停止要求叫停（interrupted）：没轮到，没读。
        return dict(status=exc.status, message=str(exc))
    except Exception:
        logger.exception('岗位详情读取失败 job=%s「%s」', job.get('id'), job.get('title'))
        output = dict(status='failed', message='岗位详情读取失败，原摘要和已保存正文未修改')
        return output
    finally:
        if tab is not None and output and output['status'] not in {'needs_login', 'needs_verification'}:
            try:
                tab.close()
            except Exception:
                pass


def persist_company_statement(repo, job, evidence):
    """详情页公司自述 → 证据落库 + 人员规模自述信号；补全详情与收藏导入入库共用同一通路。"""
    if not evidence:
        return None
    stored = repo.save_evidence(evidence, job.get('source', 'boss') + '_detail')
    # 人员情况的确定性通路（2026-11-15）：公司侧栏自述里的「1000-9999人」「10000人以上」
    # 直接解析成一条公司口径规模自述（platform），不依赖模型转写；解析不出就不产出。
    company_text = str(evidence.get('text') or '')
    size = None
    interval = re.search(r'(\d[\d,]*)\s*[-~至]\s*(\d[\d,]*)\s*人', company_text)
    if interval:
        low = int(interval[1].replace(',', ''))
        size = {'size': low, 'size_max': int(interval[2].replace(',', ''))} if low > 0 else None
    else:
        floor = re.search(r'(\d[\d,]*)\s*人以上', company_text)
        if floor and int(floor[1].replace(',', '')) > 0:
            size = {'size': int(floor[1].replace(',', ''))}
    if size and stored and str(job.get('company') or '').strip():
        from .reliability.models import SignalInput
        from .reliability.rubric import RULES
        identity = repo.resolve_company(job['company'])
        repo.save_signal(SignalInput(
            company_id=identity['id'], dimension=RULES['team_size_statement'].dimension,
            rule='team_size_statement', value=size, unit=RULES['team_size_statement'].unit,
            source_class='platform', evidence_id=stored['id'],
            observed_at='', collected_at=now()))
    return stored


def save_detail(repo, output):
    saved = repo.save_job(output['job'], output['job'].get('source', 'boss'))
    persist_company_statement(repo, output['job'], output.get('company_evidence'))
    return saved


def pending_jobs(repo, jobs=None):
    # detail_transport='page_state' 是旧版把搜索页截断摘要误标为完整的记录，也必须重读详情页。
    # jobs 参数允许调用方复用已取的全量岗位（状态端点一次全量供过滤与计数两用）。
    pool = repo.jobs() if jobs is None else jobs
    return [j for j in pool if j['source'] in DETAIL_SOURCES
            and (j.get('description_status') != 'complete' or j.get('detail_transport') == 'page_state')]


def run_batch(repo, task, limit=500, ids=None, collector=None, pause=time.sleep, message=None, should_stop=None,
              wait=browser_queue.QUEUE_WAIT):
    """should_stop：合作式取消检查点（2026-12-05 审计遗留 1）。每个岗位开读前轮询一次，
    命中即置 interrupted 收尾——不做硬杀，已保存的岗位照常落库，续跑由再次调用完成。
    对话侧 Agent 传 hooks.should_stop；页面/定时入口不传，行为不变。
    wait：每条读取排队等浏览器的上限（秒），对话侧给短预算。

    逐条领号（2026-12-11 批次 2）：条与条之间让出浏览器，别的读取 / 采集可以插在中间；
    排队位写进批次任务的消息，在队列里被取消或被停止要求叫停则整批就此收尾。"""
    default_collector = collector is None or collector is collect_detail
    collector = collector or collect_detail
    if ids:
        # 反查指定岗位（收藏页入口）：不限 complete 状态——反查的意义就是重读已完整的岗位看变化。
        wanted = set(ids)
        pending = [j for j in repo.jobs() if j['id'] in wanted][:limit]
        message = message or '正在反查指定岗位，逐条保存，可在中断后继续'
    else:
        pending = pending_jobs(repo)[:limit]
        message = message or '正在补全完整JD，逐条保存，可在中断后继续'
    task.update(kind='job_details', total=len(pending), processed=0, count=0, failed=0,
                status='running', message=message)
    repo.update_task(task)
    logger.info('完整JD批量补采开始：目标=%s 条', len(pending))
    consecutive_errors = 0
    stopped = False
    try:
        for index, job in enumerate(pending):
            if should_stop is not None and should_stop():
                stopped = True
                logger.info('完整JD批量补采因停止要求中止：已保存=%s 未读取=%s', task['count'], task['failed'])
                break
            task.update(current_job=job['id'], message=f"正在读取 {index + 1}/{len(pending)}：{job['title']}")
            repo.update_task(task)
            if default_collector:
                # 排队时任务消息换成「排队第 N 位」，轮到后把「正在读取 i/n」写回去。
                output = collect_detail(
                    job, data_dir=repo.data_dir,
                    turn={**task_progress(repo, task, working=f"正在读取 {index + 1}/{len(pending)}：{job['title']}"),
                          'wait': wait})
            else:
                output = collector(job, data_dir=repo.data_dir)
            task['processed'] += 1
            logger.debug('完整JD补采 %s/%s job=%s「%s」状态=%s', index + 1, len(pending),
                         job['id'], job['title'], output['status'])
            if output['status'] == 'completed':
                save_detail(repo, output)
                task['count'] += 1
                consecutive_errors = 0
            elif output['status'] in {'needs_login', 'needs_verification', 'backoff', 'cancelled', 'interrupted'}:
                # 登录墙 / 排队超时 / 在队列里被取消或叫停：整批就此收尾，已保存的不受影响。
                task.update(status=output['status'], message=f"已保存{task['count']}份完整JD。" + output['message'])
                repo.update_task(task)
                return
            else:
                task['failed'] += 1
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    task.update(status='failed', message=f"连续3份详情未能读取，已暂停；已保存{task['count']}份完整JD。" + output['message'])
                    repo.update_task(task)
                    return
            repo.update_task(task)
            if index < len(pending) - 1:
                pause(2)
        if stopped:
            task.update(status='interrupted', message=f"已按停止要求中止：已保存{task['count']}份完整JD，可再次执行继续未完成岗位")
        else:
            task.update(status='completed', message=f"本批完成：保存{task['count']}份完整JD，{task['failed']}份未读取；再次执行会跳过已完成岗位")
            logger.info('完整JD批量补采完成：保存=%s 未读取=%s', task['count'], task['failed'])
    except Exception:
        logger.exception('完整JD批量补采中断')
        task.update(status='failed', message=f"补采中断，已保存{task['count']}份完整JD，可继续未完成岗位")
    repo.update_task(task)
