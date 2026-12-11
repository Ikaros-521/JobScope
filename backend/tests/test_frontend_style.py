"""前端样式纪律守卫（2026-11-28）：两条规则历史反复回潮，用例钉死。

- 字号 12px 地板：38de68f（2026-11-20）清过一轮 11px，7f7db11（2026-11-23）又引入 11.5px——
  CSS 不走构建期校验，靠这里扫住。
- 幽灵令牌：--accent/--panel/--ink 等 8 个变量曾全站未定义却被引用 100 次，其中 4 处声明
  被浏览器静默丢弃；引用的 CSS 变量必须先有定义。
- 任务轮询预算：浏览器作业先排队再执行，轮询循环的次数上限不许把排队时间算进去（2026-12-11）。
- 弹窗 / 请求走统一外壳：原生弹窗、绕过 api.ts 的直接 fetch、手写 .modal-backdrop 都会绕开
  错误归一、焦点与 Esc 约定（2026-12-11 批次 3）。
- 模板意图走确定性管线：求职参考面板的缺口不许再拼成模板指令交给 Agent 编排（2026-12-11 批次 4）。
"""
from pathlib import Path
import re

CSS_FILES = ['styles.css', 'prepPlan.css', 'jobOps.css', 'chat/chatRecovery.css', 'chat/optics.css']
ROOT = Path(__file__).resolve().parents[2] / 'frontend' / 'src'


def test_font_size_floor():
    """字号 12px 地板（AGENTS.md 前端交互约定）：四个样式文件不允许出现 <12px 的 font-size。"""
    offenders = []
    for name in CSS_FILES:
        text = (ROOT / name).read_text(encoding='utf-8')
        for match in re.finditer(r'font-size:\s*(\d+(?:\.\d+)?)px', text):
            if float(match.group(1)) < 12:
                line = text[:match.start()].count('\n') + 1
                offenders.append(f'{name}:{line} font-size: {match.group(1)}px')
    assert not offenders, '字号低于 12px 地板：\n' + '\n'.join(offenders)


def test_no_ghost_css_tokens():
    """引用的 CSS 变量必须在任一样式文件里定义过；回退值只能作迁移期的临时护栏。"""
    all_css = '\n'.join((ROOT / name).read_text(encoding='utf-8') for name in CSS_FILES)
    defined = set(re.findall(r'(--[a-zA-Z0-9-]+)\s*:', all_css))
    used = set(re.findall(r'var\(\s*(--[a-zA-Z0-9-]+)', all_css))
    ghost = sorted(used - defined)
    assert not ghost, '引用了未定义的 CSS 令牌（声明会被浏览器静默丢弃）：\n' + '\n'.join(ghost)


def test_slow_signal_actions_stay_in_background():
    """单来源采集 / 抽取默认后台执行（2026-12-11 D3，AGENTS.md「耗时操作一律后台化」）。

    后端保留 wait=true 仅供脚本 / 自动化；界面不许用它（等于把 4~127 秒的浏览器与模型调用
    重新拉回请求里干等），调用方必须经 settleTask 轮询任务。"""
    offenders = []
    for path in sorted(ROOT.rglob('*.ts')):
        if path.name == 'api.ts':
            continue
        text = path.read_text(encoding='utf-8')
        calls = len(re.findall(r'\b(collectCompanySignals|extractCompanySignals)\(', text))
        if calls and 'settleTask(' not in text:
            offenders.append(f'{path.relative_to(ROOT)}: 调用了采集/抽取但没有 settleTask')
    api_text = (ROOT / 'api.ts').read_text(encoding='utf-8')
    for match in re.finditer(r'signals/(?:collect|extract)[^`"\']*wait', api_text):
        offenders.append(f'api.ts:{api_text[:match.start()].count(chr(10)) + 1} 界面端点不得带 wait')
    assert not offenders, '慢采集/抽取回退成了同步等待：\n' + '\n'.join(offenders)


# 读任务记录但不带次数上限的视图（常驻 setInterval 轮询，天然排队友好），豁免预算守卫。
UNCAPPED_TASK_POLLERS = {'SystemSettings.tsx', 'interview/Experiences.tsx'}


def test_task_polling_loops_use_the_queue_aware_budget():
    """读后台任务的轮询循环必须用 taskPollBudget（2026-12-11 易用性批次 2，AGENTS.md「共享串行资源」）。

    浏览器作业现在先排队再执行（批量时最多排两小时）。手写「轮询 N 次就放弃」的循环会在
    任务正常排队时报「等待超时」——后端刚替用户排上队，界面又把它弹回一次。api.ts 的
    taskPollBudget 让排队中的轮次不计次。文件级守卫：新增的轮询入口不带预算会被拦下。"""
    offenders = []
    for path in sorted(ROOT.rglob('*.ts*')):
        name = path.relative_to(ROOT).as_posix()
        if name == 'api.ts':
            continue
        text = path.read_text(encoding='utf-8')
        if not re.search(r'\bgetTask\(|`/tasks/\$\{', text):
            continue
        if name in UNCAPPED_TASK_POLLERS:
            if 'setInterval(' not in text:
                offenders.append(f'{name}: 豁免名单里的视图必须是常驻 interval 轮询')
        elif 'taskPollBudget(' not in text:
            offenders.append(f'{name}: 轮询任务记录但没有 taskPollBudget')
    assert not offenders, '任务轮询没走排队感知的预算：\n' + '\n'.join(offenders)


def test_dialogs_and_requests_go_through_the_shared_layers():
    """弹窗与请求只许走统一外壳（2026-12-11 易用性批次 3）。

    eslint 里有同样的三条规则（no-alert / 直接 fetch / 手写 .modal-backdrop），但只有跑
    lint 才拦得住；这里再用 pytest 钉一道，全量回归一并守住：
    - 原生弹窗阻塞页面主线程、样式不随主题（AGENTS.md「前端交互约定」）；
    - 绕过 api() 的请求躲开错误归一、挂死超时与后端可达性，失败时又变回英文原样报错 + 假空态；
    - 手写遮罩没有 Esc / Tab 焦点圈 / 关闭后焦点归还。"""
    offenders = []
    for path in sorted(ROOT.rglob('*.ts*')):
        name = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding='utf-8')
        for lineno, line in enumerate(text.split('\n'), 1):
            # 负向断言排除本地同名函数的定义（如主体确认框里的 async function confirm）
            if re.search(r'(?<!function )\b(window\.)?(alert|confirm|prompt)\(', line):
                offenders.append(f'{name}:{lineno} 原生弹窗')
            if name != 'api.ts' and re.search(r'\bfetch\(', line):
                offenders.append(f'{name}:{lineno} 直接 fetch（绕过 api.ts 的错误归一）')
            if name != 'BaseModal.tsx' and 'modal-backdrop' in line:
                offenders.append(f'{name}:{lineno} 手写弹窗遮罩（应走 BaseModal / ConfirmDialog）')
    assert not offenders, '弹窗 / 请求绕过了统一外壳：\n' + '\n'.join(offenders)


def test_reference_gaps_use_the_deterministic_pipeline():
    """模板意图走确定性管线（2026-12-11 易用性批次 4 杠杆 C）。

    求职参考面板的缺口入口此前把整份缺口拼成一段模板指令交给全局对话的 Agent 去编排：
    生产里 5 次同模板指令各跑 4~9 分钟、同一公司被问 3 次。同样的活岗位页那条「一键完备」
    后台管线 1~2 分钟做完。面板里不许再出现这条模板指令；补齐入口必须接到确定性管线上；
    开放式问题走旁边的「公司对话」。"""
    panel = (ROOT / 'CompanyReference.tsx').read_text(encoding='utf-8')
    stale = [text for text in ('请帮我补齐「', 'signal_collect 逐免费来源', '让 Agent 协同补齐',
                               'reliability_refresh 重算') if text in panel]
    assert not stale, '求职参考面板又把缺口交回给 Agent 编排：' + '、'.join(stale)
    assert 'onAutoCollect' in panel, '缺口引导块缺确定性的一键补齐入口'
    host = (ROOT / 'JobResearch.tsx').read_text(encoding='utf-8')
    assert 'onAutoCollect={() => void collectCompany()}' in host, '一键补齐必须接到岗位页那条一键完备上'
    assert 'onAgentCollect' not in host and 'onOpenGlobalAgent' not in host, '岗位研究不再需要带模板跳全局对话'
    # 一键完备任务的轮询只留一份：手动、一键补齐、标星后的后台补齐共用 researchWatch。
    watcher = (ROOT / 'researchWatch.ts').read_text(encoding='utf-8')
    assert 'taskPollBudget(' in watcher and 'isQueuedTask(' in watcher
