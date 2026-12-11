"""线程启动点的静态守卫（2026-12-11，D1 连带防线）。

contextvar 不跨线程：路由函数里 threading.Thread(...) 起的 worker，除非显式绑定配置（use_config），
否则线程里只剩环境变量兜底，设置中心绑定的渠道对它不可见。D1 让「一键完备」的 AI 行业判断 /
材料抽取静默跳掉了近一个月才被生产任务记录揪出来。

两份登记表把全后端的线程启动点钉死：
- NO_MODEL_WORKERS：路由内起线程、worker 自己不绑配置的例外——登记时已逐个核对调用链无模型
  调用（或被调方内部绑定）。
- OFF_REQUEST_LAUNCHERS：路由之外（调度器、run 管理器）的启动点——本就不在请求上下文里，
  没有请求配置可丢；写明各自怎么拿到模型配置。

新增线程启动点而不登记，或登记为「无模型调用」的 worker 里出现了模型调用迹象，本守卫即失败。
"""
import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / 'jobscope'
ROUTE_METHODS = {'get', 'post', 'put', 'patch', 'delete', 'websocket'}
# worker 体内出现任一标记即视为已绑定配置（use_config 是真正的挂载动作；其余是显式取设置中心配置）。
BINDING_MARKERS = ('use_config', 'get_active_configs', 'ModelSettings', 'environment(')
# 登记为「无模型调用」的 worker 体内不允许出现的字样：出现即说明登记理由已失效，要么绑配置要么改登记。
MODEL_HINTS = ('complete(', 'stream_complete(', 'tool_turn(', 'stream_turn(', 'purpose_configured(',
               'get_purpose_config(', 'get_model_config(', 'EmbeddingProvider(', 'analyze_pipeline(')
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _route_of(function):
    """函数带路由装饰器时返回 'METHOD /path'，否则 None。"""
    for decorator in getattr(function, 'decorator_list', []):
        if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
            continue
        if decorator.func.attr not in ROUTE_METHODS:
            continue
        owner = decorator.func.value
        named = (isinstance(owner, ast.Attribute) and owner.attr in ('app', 'router')) or \
                (isinstance(owner, ast.Name) and owner.id in ('app', 'router'))
        if not named:
            continue
        path = decorator.args[0].value if decorator.args and isinstance(decorator.args[0], ast.Constant) else '?'
        return f'{decorator.func.attr.upper()} {path}'
    return None


def _qualname(node, parents):
    parts, current = [], node
    while current in parents:
        current = parents[current]
        if isinstance(current, FUNCTIONS + (ast.ClassDef,)):
            parts.append(current.name)
    return '.'.join(reversed(parts))


def launch_sites():
    """全后端的线程启动点：[(相对路径, 登记键, worker 源码 or None)]。

    登记键：路由内 = 'METHOD /path::目标'；路由外 = '外层限定名::目标'（外层为空记 <module>）。
    目标是具名函数时 worker 源码取其整段定义（含嵌套函数），否则 None。
    """
    sites = []
    for path in sorted(BACKEND.rglob('*.py')):
        source = path.read_text(encoding='utf-8')
        tree = ast.parse(source, filename=str(path))
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        rel = path.relative_to(BACKEND).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_thread = (isinstance(func, ast.Attribute) and func.attr == 'Thread'
                         and isinstance(func.value, ast.Name) and func.value.id == 'threading') or \
                        (isinstance(func, ast.Name) and func.id == 'Thread')
            if not is_thread:
                continue
            target = next((keyword.value for keyword in node.keywords if keyword.arg == 'target'), None)
            scopes, current = [], node
            while current in parents:
                current = parents[current]
                if isinstance(current, FUNCTIONS):
                    scopes.append(current)
            route = next((found for found in map(_route_of, scopes) if found), None)
            worker_source = None
            if isinstance(target, ast.Name):
                kind = target.id
                # 目标函数定义在启动点所在函数（或其外层）里；模块级目标最后兜底。
                for scope in [*scopes, tree]:
                    found = next((item for item in ast.walk(scope)
                                  if isinstance(item, FUNCTIONS) and item.name == kind), None)
                    if found is not None:
                        worker_source = ast.get_source_segment(source, found)
                        break
            elif isinstance(target, ast.Lambda):
                kind = 'lambda'
            else:
                kind = ast.get_source_segment(source, target) or '?'
                # self.<方法>：到启动点所在类里找该方法定义，守卫才能核对其体内的绑定。
                if (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                        and target.value.id == 'self'):
                    current, owner = node, None
                    while current in parents:
                        current = parents[current]
                        if isinstance(current, ast.ClassDef):
                            owner = current
                            break
                    found = next((item for item in owner.body
                                  if isinstance(item, FUNCTIONS) and item.name == target.attr), None) if owner else None
                    worker_source = ast.get_source_segment(source, found) if found is not None else None
            key = f'{route}::{kind}' if route else f'{_qualname(node, parents) or "<module>"}::{kind}'
            sites.append((rel, key, worker_source))
    return sites


def _registered(rel, key):
    return (rel, key) in NO_MODEL_WORKERS or (rel, key) in OFF_REQUEST_LAUNCHERS


def test_every_thread_launch_is_bound_or_registered():
    problems = []
    for rel, key, worker_source in launch_sites():
        if worker_source and any(marker in worker_source for marker in BINDING_MARKERS):
            continue
        if _registered(rel, key):
            continue
        problems.append(f'    ({rel!r}, {key!r}): <理由>,')
    assert not problems, (
        '发现未登记的线程启动点。contextvar 不跨线程：worker 里不显式 use_config(...) 的话，设置中心绑定的\n'
        '渠道对它不可见，模型步骤会被静默跳过（D1）。二选一：在 worker 体内绑定配置，或登记进\n'
        'tests/test_worker_config_guard.py 的对应表并写明理由（登记「无模型调用」前先核对调用链）：\n'
        + '\n'.join(problems))


def test_registered_no_model_workers_make_no_model_calls():
    """登记理由不能悄悄失效：写明「无模型调用」的 worker 里出现模型调用迹象即失败。"""
    stale = []
    for rel, key, worker_source in launch_sites():
        if (rel, key) in NO_MODEL_WORKERS and worker_source:
            hints = [hint for hint in MODEL_HINTS if hint in worker_source]
            if hints:
                stale.append(f'{rel} {key}: {hints}')
    assert not stale, (
        '以下 worker 登记为「无模型调用」，但体内出现了模型调用迹象。请在 worker 里 use_config(...) '
        '绑定配置，并从 NO_MODEL_WORKERS 移除：\n' + '\n'.join(stale))


def test_launch_inventory_has_no_stale_registrations():
    """登记表里不许留已经不存在的启动点（重构后忘了删会让守卫形同虚设）。"""
    live = {(rel, key) for rel, key, _ in launch_sites()}
    stale = [f'{rel} {key}' for rel, key in [*NO_MODEL_WORKERS, *OFF_REQUEST_LAUNCHERS]
             if (rel, key) not in live]
    assert not stale, '登记表里有已不存在的线程启动点，请删除：\n' + '\n'.join(stale)


# 路由内起线程、worker 不绑配置的例外。登记前逐个核对：调用链无模型调用（或被调方内部绑定）。
NO_MODEL_WORKERS = {
    ('main.py', 'POST /api/browser/collect::worker'): '浏览器采集岗位 + 落库，调用链无模型调用',
    ('main.py', 'POST /api/company/lookup::worker'): '企查查/天眼查公开页快查，调用链无模型调用',
    ('main.py', 'POST /api/jobs/{job_id}/detail::worker'): '单岗完整 JD 读取，调用链无模型调用',
    ('main.py', 'POST /api/browser/details::worker'): '完整 JD 批量补采，调用链无模型调用',
    ('main.py', 'POST /api/import/boss/favorites::worker'): 'Boss 收藏导入（浏览器 + 落库）；确认入库收尾的评估 / 预消化（predigest）只排任务并起各自的线程，模型步骤在那两个线程里各自绑定',
    ('main.py', 'POST /api/import/boss/applied::worker'): 'Boss 已投递同步（浏览器 + 落库）；同步收尾的预消化（predigest）只排任务并起各自的线程，模型步骤在那两个线程里各自绑定',
    ('main.py', 'POST /api/asr/install::worker'): '安装可选依赖 pip，调用链无模型调用',
    ('main.py', 'POST /api/asr/models/{size}/download::worker'): '下载 ASR 模型文件，调用链无模型调用',
    ('main.py', 'POST /api/tts/install::worker'): '安装可选依赖 pip，调用链无模型调用',
    ('api_backfill.py', 'POST /api/backfill/reliability::worker'): '求职参考免费层重算（规则），调用链无模型调用',
    ('api_backfill.py', 'POST /api/backfill/analyze::worker'): 'run_analyze_backfill 内部 use_config 包住整段循环',
}

# 路由之外的启动点：不在请求上下文里。登记前逐个核对调用链（静态可达性分析）无模型调用。
OFF_REQUEST_LAUNCHERS = {
    ('backup.py', 'BackupScheduler.start::self._loop'): '每日备份循环，调用链无模型调用',
    ('sync_schedule.py', 'SyncScheduler.start::self._loop'): 'Boss 已投递定时同步；同步收尾的预消化（predigest）只排任务并起各自的线程，模型步骤在那两个线程里各自绑定',
    ('predigest.py', 'AutoResearch.start::self._loop'): '自动补齐参考的补位循环：只按限速起一键完备线程（research_pipeline 的 worker 自带 use_config），循环本身无模型调用',
    ('browser.py', '_ensure_reaper::_reader_reaper_loop'): '只读浏览器会话回收循环，调用链无模型调用',
    ('boss_import.py', 'browse_start::_browse_worker'): '捕获篮页面浏览，调用链无模型调用',
    ('extensions.py', '_MCPSession.__init__::self._run'): 'MCP 子进程/HTTP 客户端循环，调用链无模型调用',
    ('chat_runs.py', 'RunManager.cancel::lambda'): '取消信号广播（置取消标志），调用链无模型调用',
    ('experience_runs.py', 'ExperienceManager.cancel::lambda'): '取消信号广播，调用链无模型调用',
    ('interview_runs.py', 'InterviewManager.cancel::lambda'): '取消信号广播，调用链无模型调用',
    ('transcript_runs.py', 'TranscriptManager.cancel::lambda'): '取消信号广播，调用链无模型调用',
}
