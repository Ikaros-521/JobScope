"""Isolate any module-level side effects before pytest imports test modules.

Individual tests still use tmp_path for their apps/repositories. The module-level app lives in
`jobscope.asgi` since 2026-11-27 (importing `jobscope.main` no longer opens the default data
dir); this env guard stays as defense in depth against future import-time side effects.
Also keeps the Boss applied-sync scheduler thread off for the whole session: no test may
end up launching a real browser from a timer, even one that flips the setting on.
"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


_previous_data_dir = os.environ.get('JOBSCOPE_DATA_DIR')
_import_data = TemporaryDirectory(prefix='jobscope-pytest-app-')
os.environ['JOBSCOPE_DATA_DIR'] = str(Path(_import_data.name).resolve())
# 定时同步调度线程的总闸：用例里打开「自动同步」也只验证设置读写，绝不起线程去拉浏览器。
_previous_auto_sync = os.environ.get('JOBSCOPE_DISABLE_AUTO_SYNC')
os.environ['JOBSCOPE_DISABLE_AUTO_SYNC'] = '1'
# 标星 / 已投递即补齐求职参考的总闸（2026-12-11 批次 4）：它是加星、标已投递的副作用，会为每家
# 公司在后台起一键完备线程（走真实采集器）。既有用例里加星的路径很多，不闸住就会有线程比用例
# 活得久、向真实站点发请求。需要真实流程的用例 monkeypatch.delenv 摘掉它。
_previous_auto_research = os.environ.get('JOBSCOPE_DISABLE_AUTO_RESEARCH')
os.environ['JOBSCOPE_DISABLE_AUTO_RESEARCH'] = '1'


class _NoRealBrowser:
    """pytest 会话级的浏览器总闸（2026-12-11）：任何路径实例化 DrissionPage 的 Chromium 都立即报错。

    起因：异步端点的 worker 线程比用例活得久，用例的 stub 一拆，线程后半段就 import 到真模块——
    test_research_runs_only_selected_channels 因此每跑一次全量就真开一个 Chrome（企查查首页 + 真实
    快查），进程还永久遗留。逐个用例打桩拦不住这种竞态，只能在驱动边界上全会话封死；需要浏览器
    行为的用例照旧 monkeypatch('DrissionPage.Chromium', 假实现)，撤掉后回到本闸。"""

    def __init__(self, *args, **kwargs):
        raise RuntimeError('pytest 禁止启动或连接真实浏览器：需要浏览器行为的用例请打桩')


try:
    import DrissionPage as _drission
except Exception:  # 未装可选依赖的机器上本来就起不了浏览器
    _drission = None
_real_chromium = getattr(_drission, 'Chromium', None)
if _drission is not None:
    _drission.Chromium = _NoRealBrowser


@pytest.fixture(autouse=True)
def _stub_memory_extraction(monkeypatch):
    """对话记忆提取默认打桩为空（2026-11-25）：chat_runs 每轮成功后都会尝试提取，而
    chat_memory.complete 走 httpx.post——stream 打桩盖不到它，不拦会向测试 URL 发真实请求。
    需要真实提取流程的用例自行 monkeypatch 覆盖本桩。"""
    from jobscope import chat_memory
    monkeypatch.setattr(chat_memory, 'complete', lambda *args, **kwargs: ('[]', {}))


@pytest.fixture(autouse=True)
def _no_patents_network(monkeypatch):
    """专利信号源默认不联网（2026-12-11）：它经本机代理 httpx 直连 Google Patents，不走 connectors
    桩——跑一键完备管线的用例此前每次都向真实站点发请求，代理不在时每个用例先挂到 20 秒超时。
    collect() 对取数异常一律降级为 failed，不影响管线其余步骤；需要这条路径的用例
    （test_reliability_patents）自行打桩 _fetch，后打的桩覆盖本桩。"""
    from jobscope.reliability import patents

    def refused(url, proxy):
        raise RuntimeError('pytest 默认不访问 Google Patents：需要这条路径的用例请自行打桩 _fetch')
    monkeypatch.setattr(patents, '_fetch', refused)


def pytest_sessionfinish(session, exitstatus):
    _import_data.cleanup()
    if _drission is not None:
        _drission.Chromium = _real_chromium
    if _previous_data_dir is None:
        os.environ.pop('JOBSCOPE_DATA_DIR', None)
    else:
        os.environ['JOBSCOPE_DATA_DIR'] = _previous_data_dir
    if _previous_auto_sync is None:
        os.environ.pop('JOBSCOPE_DISABLE_AUTO_SYNC', None)
    else:
        os.environ['JOBSCOPE_DISABLE_AUTO_SYNC'] = _previous_auto_sync
    if _previous_auto_research is None:
        os.environ.pop('JOBSCOPE_DISABLE_AUTO_RESEARCH', None)
    else:
        os.environ['JOBSCOPE_DISABLE_AUTO_RESEARCH'] = _previous_auto_research
