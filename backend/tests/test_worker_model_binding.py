"""run 管理器的模型配置绑定回归（2026-12-11，D1 同类）。

既有用例一律用环境变量配模型（JOBSCOPE_LLM_URL），而线程级兜底读的恰好就是环境变量——
worker 没绑定配置的缺陷在那些用例里永远绿。真实使用是设置中心绑定渠道（存库），worker
线程读不到就静默退回规则版或报「尚未配置」。本文件只走设置中心绑定，不设任何环境变量。
全程 tmp_path 隔离。
"""
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    monkeypatch.delenv('JOBSCOPE_LLM_MODEL', raising=False)
    with TestClient(create_app(tmp_path)) as client:
        yield client


def bind_in_settings_center(client):
    assert client.put('/api/settings/models', json={'llm': dict(
        mode='remote', url='https://fixture.example/v1', model='fixture', protocol='openai')}).status_code == 200


def stub_model(monkeypatch, reply):
    """模型桩：带 messages 的请求才是模型调用；TestClient 自身的 API 请求原样放行。返回调用次数盒。"""
    calls = []
    original = httpx.Client.post

    def post(self, url, **kwargs):
        payload = kwargs.get('json') or {}
        if 'messages' not in payload:
            return original(self, url, **kwargs)
        calls.append(kwargs['json'])
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': reply}}]},
                              request=httpx.Request('POST', url))

    monkeypatch.setattr(httpx.Client, 'post', post)
    return calls


def finished(client, manager, start, payload_key):
    """等 worker 收尾；返回 done 帧载荷，没有 done 帧则返回 (None, 错误说明)。"""
    handle = getattr(client.app.state, manager).get(start[payload_key])
    handle.thread.join(timeout=10)
    assert handle.done
    for kind, frame in handle.events:
        if kind == 'done':
            return frame, None
    return None, handle.error


BASE_RESUME = "# 张三\n\n13800000000 · zhangsan@example.com\n\n## 专业技能\n\n- Python、SQL、Redis\n\n## 工作经历\n\n**2020-2024 某公司 后端开发**\n\n- 主导缓存重构，响应时间下降 42%"
OPTIMIZE_REPLY = "<<<RESUME>>>\n# 张三\n\n13800000000\n\n## 专业技能\n\n- Python、SQL、Redis 高并发服务\n\n## 工作经历\n\n**2020-2024 某公司 后端开发**\n\n- 主导缓存重构，响应时间下降 42%\n<<<NOTES>>>\n- 前置了与岗位对齐的技能表述"
NARRATIVE_REPLY = ('<<<PITCH>>>空窗期完成认证与两个上线项目。\n'
                   '<<<RESUME>>>- 2025-06 至 2026-05｜职业空窗期：考取 PMP 认证；独立交付两个小程序外包项目并上线。\n'
                   '<<<INTERVIEW>>>Q：这段时间你在做什么？\n系统学习项目管理并通过 PMP 认证。')


def test_resume_optimize_reaches_the_model_bound_in_settings(client, monkeypatch):
    """修复前：worker 读不到设置中心的渠道，优化一律报「尚未配置分析模型」。"""
    bind_in_settings_center(client)
    calls = stub_model(monkeypatch, OPTIMIZE_REPLY)
    client.put('/api/resume', json=dict(text=BASE_RESUME, format='text'))
    frame, error = finished(client, 'resume_optimize_runs',
                            client.post('/api/resume-versions/optimize/runs', json=dict(
                                jd_text='负责高并发后端服务，熟悉 Python 与缓存优化', job_title='后端开发工程师')).json(), 'run_id')
    assert error is None and frame['version']['notes'] == ['前置了与岗位对齐的技能表述']
    assert len(calls) == 1 and calls[0]['model'] == 'fixture'


def test_outreach_reaches_the_model_bound_in_settings(client, monkeypatch):
    """修复前：话术永远退规则模板（origin=rules），设置中心绑了抽取渠道也不生效。"""
    bind_in_settings_center(client)
    calls = stub_model(monkeypatch, '您好，看到贵司后端岗位与我的经历很匹配，方便聊聊吗？')
    job = client.app.state.repo.save_job(dict(title='Python工程师', company='甲公司', description='岗位原文',
                                              salary='20-30K', location='北京', tags=['Python']), 'boss')
    frame, error = finished(client, 'outreach_runs',
                            client.post(f"/api/jobs/{job['id']}/outreach/runs", json={'kind': 'greeting'}).json(), 'run_id')
    assert error is None and frame['version']['origin'] == 'model'
    assert len(calls) == 1 and calls[0]['model'] == 'fixture'
    # 跟进话术同一条链：模板占位符必须都能填上（此前位置占位符 {} 让模型路径一进就 IndexError）。
    import json
    frame, error = finished(client, 'outreach_runs',
                            client.post(f"/api/jobs/{job['id']}/outreach/runs", json={'kind': 'followup'}).json(), 'run_id')
    assert error is None and frame['version']['origin'] == 'model'
    instruction = json.loads(calls[-1]['messages'][-1]['content'])['instruction']
    assert '不超过 150 字' in instruction and job['title'] in instruction


def test_gap_narrative_reaches_the_model_bound_in_settings(client, monkeypatch):
    """修复前：叙事永远退规则骨架（origin=rules）。"""
    bind_in_settings_center(client)
    calls = stub_model(monkeypatch, NARRATIVE_REPLY)
    assert client.post('/api/profile-entries', json=dict(
        category='gap', title='备考与接单', period='2025-06 至 2026-05',
        content='考取 PMP 证书；完成两个小程序外包项目并上线。')).status_code == 200
    frame, error = finished(client, 'gap_runs',
                            client.post('/api/profile/gap-narrative/runs', json={}).json(), 'run_id')
    assert error is None and frame['narrative']['origin'] == 'model'
    assert len(calls) == 1 and calls[0]['model'] == 'fixture'


def test_without_any_binding_the_fallbacks_stay_honest(client, monkeypatch):
    """哪儿都没配：照旧走规则兜底 / 明确报「尚未配置」，不 500、不空产物（兜底语义不回退）。"""
    calls = stub_model(monkeypatch, OPTIMIZE_REPLY)
    client.put('/api/resume', json=dict(text=BASE_RESUME, format='text'))
    _frame, error = finished(client, 'resume_optimize_runs',
                             client.post('/api/resume-versions/optimize/runs', json=dict(jd_text='熟悉 Python')).json(), 'run_id')
    assert error and '模型设置' in error
    job = client.app.state.repo.save_job(dict(title='Python工程师', company='甲公司', description='岗位原文',
                                              salary='20-30K', location='北京'), 'boss')
    frame, error = finished(client, 'outreach_runs',
                            client.post(f"/api/jobs/{job['id']}/outreach/runs", json={'kind': 'greeting'}).json(), 'run_id')
    assert error is None and frame['version']['origin'] == 'rules'
    assert calls == []
