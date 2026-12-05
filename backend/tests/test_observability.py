"""可观测性基线（2026-12-05 审计遗留 2）：用量聚合、全局 500 兜底、日志落盘轮转。"""
import logging
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    for key in ('LLM_URL', 'LLM_MODEL', 'LLM_KEY', 'EMBEDDING_LOCAL_MODEL'):
        monkeypatch.delenv('JOBSCOPE_' + key, raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


def test_usage_summary_aggregates_by_purpose():
    from jobscope import model_transport as mt
    mt._USAGE_COUNTS.clear()
    mt._log_usage('complete', dict(prompt_tokens=10, completion_tokens=5, total_tokens=15))
    mt._log_usage('complete', dict(input_tokens=7, output_tokens=3))
    mt._log_usage('agent_turn', {}, output_chars=123)
    summary = mt.usage_summary()
    assert summary['complete']['calls'] == 2
    assert summary['complete']['prompt_tokens'] == 17
    assert summary['complete']['completion_tokens'] == 8
    assert summary['complete']['total_tokens'] == 25  # 第二笔缺 total_tokens：按输入+输出补
    assert summary['agent_turn']['calls'] == 1 and summary['agent_turn']['usage_missing'] == 1
    assert summary['agent_turn']['output_chars'] == 123
    mt._USAGE_COUNTS.clear()


def test_model_usage_endpoint_exposes_purposes(client):
    from jobscope import model_transport as mt
    mt._USAGE_COUNTS.clear()
    mt._log_usage('complete', dict(prompt_tokens=3, completion_tokens=4, total_tokens=7))
    payload = client.get('/api/model-usage').json()
    assert payload['scope'] == 'process'
    assert payload['purposes']['complete']['total_tokens'] == 7
    mt._USAGE_COUNTS.clear()


def test_unhandled_exception_returns_json_with_request_id(tmp_path):
    app = create_app(tmp_path)

    async def boom(request):  # noqa: ARG001 — 故意抛错
        raise RuntimeError('审计注入的内部错误')

    # create_app 尾部注册了 SPA 兜底路由，动态路由要插到表首才会被命中。
    from starlette.routing import Route
    app.router.routes.insert(0, Route('/api/__audit_boom', boom))
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get('/api/__audit_boom')
    assert response.status_code == 500
    payload = response.json()
    assert 'request_id' in payload and len(payload['request_id']) == 12
    assert '内部错误' in payload['detail']


def test_file_logging_writes_rotating_log_into_data_dir(tmp_path):
    # 落盘 handler 全进程只挂第一份（幂等）：先摘掉既有 handler，让本用例的 app 挂自己的目录。
    root = logging.getLogger()
    saved = [h for h in root.handlers if getattr(h, '_jobscope_file_log', False)]
    for handler in saved:
        root.removeHandler(handler)
    try:
        with TestClient(create_app(tmp_path)):
            logging.getLogger('jobscope.audit').info('落盘回归标记 %s', 'ok')
            for handler in root.handlers:
                if getattr(handler, '_jobscope_file_log', False):
                    handler.flush()
        log_file = tmp_path / 'logs' / 'jobscope.log'
        assert log_file.exists()
        assert '落盘回归标记 ok' in log_file.read_text(encoding='utf-8')
    finally:
        for handler in list(root.handlers):
            if getattr(handler, '_jobscope_file_log', False):
                root.removeHandler(handler)
                handler.close()
        for handler in saved:
            root.addHandler(handler)
