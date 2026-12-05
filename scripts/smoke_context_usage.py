"""全局对话上下文用量条的 8766 隔离实例冒烟。

覆盖 2026-12-04 交付（上下文用量统计修正）：
1. 空闲态：用量条 = 服务端基数（GET /api/chat/context-usage）+ 输入框草稿，标注「预估」；
   固定开销（系统提示 + 工具声明）被计入——全新会话的预估远高于旧实现写死的 600；
2. 生成中：用量条切换为模型每轮回传的真实 usage（标注「实际」），工具结果计入；
3. 生成结束：回落到重新预估（历史已含本轮问答）；
4. 单一路径保证：假模型收到的 system / 工具定义与端点计量逐字等长；端点边界（404 / 400）。

约定：脚本自起 8766 隔离实例（独立 JOBSCOPE_DATA_DIR，原生 Windows 路径）；假渠道为本地 SSE 桩；
关闭对话记忆提取，避免收尾后的模型调用改写 system 提示造成前后读数漂移。
运行：D:/Miniconda/python.exe scripts/smoke_context_usage.py（playwright 不在项目 .venv）。
"""
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'output' / 'context-usage-ui'
OUT.mkdir(parents=True, exist_ok=True)
BASE = 'http://127.0.0.1:8766'
# worktree 不带 .venv：优先环境变量指定，回落主仓库检出（F:/JobScope）的虚拟环境。
VENV_PYTHON = os.environ.get('JOBSCOPE_VENV_PYTHON') or str(ROOT / '.venv' / 'Scripts' / 'python.exe')
if not Path(VENV_PYTHON).exists():
    VENV_PYTHON = str(Path(r'F:/JobScope/.venv/Scripts/python.exe'))
REQUESTS = []
# 第二轮（工具结果之后）延迟回包，留出窗口观察生成中的「实际」读数。
TURN2_DELAY = 4.0
USAGE = [dict(prompt_tokens=7777, completion_tokens=31, total_tokens=7808),
         dict(prompt_tokens=23456, completion_tokens=120, total_tokens=23576)]


class Model(BaseHTTPRequestHandler):
    """OpenAI 兼容假渠道：首轮回 today_brief 工具调用，次轮回最终回答；每个流式响应末尾带 usage。"""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = body['messages']
        last = messages[-1]
        REQUESTS.append(body)
        calls = answer = None
        usage = dict(prompt_tokens=100, completion_tokens=5, total_tokens=105)
        if last['role'] == 'user' and body.get('tools'):
            calls = [dict(id='call-brief', type='function', function=dict(name='today_brief', arguments='{}'))]
            usage = USAGE[0]
        elif last['role'] == 'tool':
            time.sleep(TURN2_DELAY)
            answer = '用量条冒烟完成：今日要点已读取。'
            usage = USAGE[1]
        else:
            answer = '收到。'
        if body.get('stream'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            # stub 流式禁 Content-Length（既有冒烟约定）
            self.end_headers()

            def emit(payload):
                self.wfile.write(b'data: ' + json.dumps(payload).encode() + b'\n\n')
            if calls:
                emit(dict(choices=[dict(delta=dict(tool_calls=[dict(
                    index=0, id=calls[0]['id'], type='function',
                    function=dict(name=calls[0]['function']['name'],
                                  arguments=calls[0]['function']['arguments']))]))]))
                emit(dict(choices=[dict(delta={}, finish_reason='tool_calls')]))
            else:
                emit(dict(choices=[dict(delta=dict(content=answer or '收到。'))]))
                emit(dict(choices=[dict(delta={}, finish_reason='stop')]))
            # OpenAI 兼容流式：usage 单独一帧、choices 为空（stream_options.include_usage）。
            emit(dict(choices=[], usage=usage))
            self.wfile.write(b'data: [DONE]\n\n')
            return
        result = dict(choices=[dict(message=dict(role='assistant', content=answer,
                                                 **({'tool_calls': calls} if calls else {})))], usage=usage)
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(result, ensure_ascii=False).encode())


def wait_health(timeout=60):
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + '/api/health', timeout=2) as resp:
                if resp.status == 200:
                    return json.loads(resp.read())
        except Exception:
            time.sleep(0.5)
    raise RuntimeError('8766 隔离实例未在限时内就绪')


def assert_meter(page, prefix, expected_tokens, tolerance=60):
    """试管读数形如「预估 6.1k / 128k」：标签前缀精确、读数按 0.1k 粒度对账后返回原文。"""
    text = page.locator('.chat-global .context-vial .context-vial-text')
    expect(text).to_contain_text(prefix, timeout=15000)
    deadline = time.time() + 15
    shown = ''
    while time.time() < deadline:
        shown = text.inner_text()
        match = re.search(r'([\d.]+)k', shown)
        if match and shown.startswith(prefix) and abs(float(match.group(1)) * 1000 - expected_tokens) <= tolerance:
            return shown
        page.wait_for_timeout(100)
    raise AssertionError(f'试管读数不符：期望 {prefix} ≈{expected_tokens}，实际「{shown}」')


def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    data_dir = os.path.join(tempfile.gettempdir(), 'jobscope-smoke-context-usage')
    # 每次冒烟用全新数据目录：先清旧目录。
    subprocess.run(['cmd', '/c', 'if', 'exist', data_dir, 'rmdir', '/s', '/q', data_dir], check=False)
    os.makedirs(data_dir, exist_ok=True)
    env = {**os.environ, 'JOBSCOPE_DATA_DIR': data_dir, 'JOBSCOPE_DISABLE_AUTO_SYNC': '1'}
    proc = subprocess.Popen([VENV_PYTHON, '-m', 'uvicorn', 'jobscope.asgi:app', '--port', '8766'],
                            cwd=str(ROOT / 'backend'), env=env,
                            stdout=open(OUT / 'server.log', 'w', encoding='utf-8'),
                            stderr=subprocess.STDOUT)
    try:
        wait_health()
        log = (OUT / 'server.log').read_text(encoding='utf-8', errors='replace')
        assert 'jobscope-smoke-context-usage' in log, '隔离实例未使用独立数据目录：' + log[:400]

        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            page = browser.new_page(viewport={'width': 1440, 'height': 1000})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))

            # 端点边界
            assert page.request.get(BASE + '/api/chat/context-usage?conversation_id=C-missing').status == 404
            assert page.request.get(BASE + '/api/chat/context-usage?scope=global&permission_mode=nope').status == 400

            # 模型：假渠道（未登记窗口 → 前端回落 128k）；关闭对话记忆提取。
            assert page.request.put(BASE + '/api/settings/models', data={'llm': dict(
                mode='remote', url=f'http://127.0.0.1:{server.server_port}/v1', model='fixture', clear_key=True)}).status == 200
            assert page.request.put(BASE + '/api/settings/system', data={
                'chat_display_mode': 'merged', 'show_reasoning': True, 'chat_memory_enabled': False,
                'agent_limits': {'max_model_calls': 60, 'max_tool_calls': 50,
                                 'context_characters': 160000, 'max_seconds': 900},
                'market_source': 'official', 'agent_fallback_channel': ''}).status == 200
            page.goto(BASE)
            try:
                page.get_by_role('dialog', name='使用教程').wait_for(state='attached', timeout=15000)
                page.keyboard.press('Escape')
            except Exception:
                pass
            nav_item = page.locator('#nav-group-research > button').first
            expect(nav_item).to_contain_text('全局对话')
            if not nav_item.is_visible():
                page.locator('button[aria-controls="nav-group-research"]').first.click()
            nav_item.click()
            expect(page.locator('.chat-global')).to_be_visible()
            meter = page.locator('.chat-global .context-vial')

            # 1) 空闲态：预估 = 服务端基数（固定开销已计入）
            fresh = page.request.get(BASE + '/api/chat/context-usage?scope=global&permission_mode=autonomous').json()
            assert fresh['history_messages'] == 0 and fresh['base_tokens'] == fresh['fixed_tokens'] > 3000, fresh
            shown = assert_meter(page, '预估', fresh['base_tokens'])
            assert shown.endswith('/ 128k'), shown
            assert '点击查看上下文切片' in meter.get_attribute('title')
            page.screenshot(path=str(OUT / '01-idle-estimate.png'), full_page=True)

            # 2) 输入草稿折算：1600 字 ÷ 1.6 = +1000 tokens
            composer = page.locator('.chat-global .chat-composer textarea')
            composer.fill('测' * 1600)
            assert_meter(page, '预估', fresh['base_tokens'] + 1000)

            # 3) 发送 → 生成中切换为模型回传的实测值
            composer.fill('今天该干什么')
            page.locator('.chat-global').get_by_role('button', name='发送消息', exact=True).click()
            shown = assert_meter(page, '实际', USAGE[0]['prompt_tokens'])
            assert shown.endswith('/ 128k'), shown
            page.screenshot(path=str(OUT / '02-running-measured.png'), full_page=True)
            expect(page.locator('.chat-global .chat-bubble.assistant').last).to_contain_text('用量条冒烟完成', timeout=45000)

            # 4) 收尾后回落预估：历史已含本轮问答
            conversations = page.request.get(BASE + '/api/conversations?scope=global').json()['conversations']
            after = page.request.get(BASE + f"/api/chat/context-usage?conversation_id={conversations[0]['id']}").json()
            assert after['history_messages'] == 2, after
            assert_meter(page, '预估', after['base_tokens'])
            page.screenshot(path=str(OUT / '03-after-run-estimate.png'), full_page=True)

            # 5) 单一路径：假模型实际收到的 system / 工具定义与端点计量等长
            first = REQUESTS[0]
            assert len(first['messages'][0]['content']) == fresh['system_characters']
            definitions = [tool['function'] for tool in first['tools']]
            assert len(definitions) == fresh['tools']
            assert len(json.dumps(definitions, ensure_ascii=False)) == fresh['tools_characters']

            assert not errors, '页面 JS 错误：' + '; '.join(errors)
            browser.close()
        print('SMOKE OK: 上下文用量条——空闲预估 / 生成中实测 / 收尾回落 / 单一路径计量 全部通过')
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


if __name__ == '__main__':
    main()
