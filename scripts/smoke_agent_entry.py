"""Agent 入口前置 + 基础模式引导 + today_brief/interview_job 工具的 8766 隔离实例冒烟。

覆盖 2026-12-04 交付：
1. 导航重排：五组重排后「今日」组第一项是「全局对话」；
2. 今日概览顶部 Agent 入口区：无模型态（基础模式引导 + 快速配置卡）与有模型态（chips/发起对话）；
3. 全局对话欢迎态能力快捷卡 + 无模型引导；
4. chip 模板 → 新会话 prefill → 假模型 SSE 工具循环：today_brief 只读工具 + interview_job 卡片。

约定：打 8766 隔离实例（独立 JOBSCOPE_DATA_DIR，原生 Windows 路径）；假渠道走 channels API
（与 QuickModelSetup 同一条保存/激活通路）；测试岗位与偏好用 Repository 直种。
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
OUT = ROOT / 'output' / 'agent-entry-ui'
OUT.mkdir(parents=True, exist_ok=True)
BASE = 'http://127.0.0.1:8766'
VENV_PYTHON = str(ROOT / '.venv' / 'Scripts' / 'python.exe')
FAKE_STATE = {'job_id': ''}


class Model(BaseHTTPRequestHandler):
    """OpenAI 兼容假渠道：按消息内容脚本化 today_brief / interview_job 工具循环，流式+非流式双路。"""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = body['messages']
        last = messages[-1]
        calls = None
        answer = None
        if last['role'] == 'tool':
            content = last['content']
            if '"briefing"' in content:
                answer = '今日要点已读取：结合待办与处方，今天先跟进 1 个投递、再做一场模拟面试。'
            elif 'AI-' in content:
                answer = '模拟面试卡片已生成，点击卡片即可用该岗位出题。'
            else:
                answer = '工具调用完成。'
        elif '今天' in last['content']:
            calls = [dict(id='call-today', type='function',
                          function=dict(name='today_brief', arguments='{}'))]
        elif '面试' in last['content']:
            calls = [dict(id='call-interview', type='function',
                          function=dict(name='interview_job',
                                        arguments=json.dumps({'job_id': FAKE_STATE['job_id'],
                                                              'reason': '冒烟验证面试卡'}, ensure_ascii=False)))]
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
                for index, call in enumerate(calls):
                    emit(dict(choices=[dict(delta=dict(tool_calls=[dict(
                        index=index, id=call['id'], type='function',
                        function=dict(name=call['function']['name'],
                                      arguments=call['function']['arguments']))]))]))
            else:
                emit(dict(choices=[dict(delta=dict(content=answer or '收到。'))]))
            self.wfile.write(b'data: [DONE]\n\n')
            return
        result = dict(choices=[dict(message=dict(role='assistant', content=answer,
                                                 **({'tool_calls': calls} if calls else {})))])
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())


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


def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    data_dir = os.path.join(tempfile.gettempdir(), 'jobscope-smoke-agent-entry')
    # 每次冒烟用全新数据目录：先清旧目录，保证无模型初始态可复现。
    subprocess.run(['cmd', '/c', 'if', 'exist', data_dir, 'rmdir', '/s', '/q', data_dir],
                   check=False)
    os.makedirs(data_dir, exist_ok=True)
    env = {**os.environ, 'JOBSCOPE_DATA_DIR': data_dir, 'JOBSCOPE_DISABLE_AUTO_SYNC': '1'}
    proc = subprocess.Popen([VENV_PYTHON, '-m', 'uvicorn', 'jobscope.asgi:app', '--port', '8766'],
                            cwd=str(ROOT / 'backend'), env=env,
                            stdout=open(OUT / 'server.log', 'w', encoding='utf-8'),
                            stderr=subprocess.STDOUT)
    try:
        health = wait_health()
        assert health['model_configured'] is False, '全新实例应处于无模型态'
        # 直种测试岗位 + 偏好（无 POST /jobs 端点，走 Repository）
        seed = subprocess.run([VENV_PYTHON, '-c', (
            "import sys, json; sys.path.insert(0, 'backend');"
            "from jobscope.repository import Repository;"
            f"repo = Repository(r'{data_dir}');"
            "job = repo.save_job(dict(title='后端工程师', company='冒烟公司', description='Java 微服务',"
            " salary='20-30K', location='杭州', external_id='smoke-entry'), 'user_import');"
            "repo.save_profile_entry(dict(category='preference', title='方向', content='Java 后端',"
            " tags=[], enabled=True)); print(json.dumps({'id': job['id']}))")],
            cwd=str(ROOT), capture_output=True, text=True, check=True)
        FAKE_STATE['job_id'] = json.loads(seed.stdout.strip().splitlines()[-1])['id']

        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            page = browser.new_page(viewport={'width': 1440, 'height': 1000})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(BASE)
            try:
                page.get_by_role('dialog', name='使用教程').wait_for(state='attached', timeout=15000)
                page.keyboard.press('Escape')
            except Exception:
                pass

            # 1) 导航重排：五组重排后「今日」组第一项是全局对话（#nav-group-today 即导航项容器）
            first = page.locator('#nav-group-today > button').first
            expect(first).to_contain_text('全局对话')

            # 2) 无模型态：入口区 + 基础模式引导 + 快速配置卡
            expect(page.locator('.agent-quick-entry')).to_be_visible()
            expect(page.locator('.basic-mode-guide')).to_be_visible()
            for chip_label in ('数据采集', '投递漏斗', '偏好匹配'):
                expect(page.locator('.basic-mode-chip', has_text=chip_label)).to_be_visible()
            page.get_by_role('button', name='快速配置模型', exact=True).click()
            expect(page.locator('.quick-model-setup')).to_be_visible()
            expect(page.get_by_label('服务地址', exact=True)).to_be_visible()
            page.screenshot(path=str(OUT / '01-no-model-guide.png'), full_page=True)

            # 3) 配置渠道（与 QuickModelSetup 同一条 channels 通路）→ 有模型态
            channel = page.request.post(BASE + '/api/settings/llm-channels', data={
                'name': '冒烟渠道', 'channel': 'custom', 'protocol': 'openai',
                'url': f'http://127.0.0.1:{server.server_port}/v1', 'model': 'fixture',
                'models': ['fixture'], 'key': 'smoke-key'}).json()['channel']
            page.request.post(BASE + f"/api/settings/llm-channels/{channel['id']}/activate")
            page.reload()
            try:
                page.get_by_role('dialog', name='使用教程').wait_for(state='attached', timeout=8000)
                page.keyboard.press('Escape')
            except Exception:
                pass
            expect(page.locator('.agent-quick-entry')).to_be_visible()
            expect(page.locator('.basic-mode-guide')).to_have_count(0)
            expect(page.get_by_role('button', name='发起对话', exact=True)).to_be_visible()

            # 4) chip 模板填入 → 发起对话 → 全局对话新会话 + today_brief 工具循环
            page.locator('.agent-entry-chip', has_text='今日安排').click()
            expect(page.get_by_label('向 AI 求职管家提问')).to_have_value(
                '我今天该干什么？结合待办、行动处方和备战计划给一个安排')
            page.get_by_role('button', name='发起对话', exact=True).click()
            expect(page.locator('.chat-global')).to_be_visible()
            composer = page.locator('.chat-global .chat-composer textarea')
            expect(composer).to_have_value('我今天该干什么？结合待办、行动处方和备战计划给一个安排', timeout=8000)
            page.locator('.chat-global').get_by_role('button', name='发送消息', exact=True).click()
            expect(page.locator('.chat-global .chat-bubble.assistant').last).to_contain_text(
                '今日要点已读取', timeout=45000)
            # 收尾后步骤折叠为 hidden，断言用 attached 语义（元素存在且文本正确即可）
            expect(page.locator('.chat-global .tool-step', has_text='读取今日要点').last).to_be_attached()
            page.screenshot(path=str(OUT / '02-today-brief-tool.png'), full_page=True)

            # 5) interview_job 卡片：工具循环 → AI- 卡片 → 点击跳模拟面试
            page.get_by_role('button', name='＋ 新对话', exact=True).click()
            composer.fill('帮我练一场面试')
            page.locator('.chat-global').get_by_role('button', name='发送消息', exact=True).click()
            card = page.locator('.chat-global .scope-expansion-card', has_text='模拟面试卡片')
            expect(card).to_be_visible(timeout=45000)
            expect(card).to_contain_text('冒烟公司')
            page.screenshot(path=str(OUT / '03-interview-card.png'), full_page=True)
            card.get_by_role('button', name='前往模拟面试 · 用该岗位出题').click()
            expect(page).to_have_url(re.compile(r'#/interview'), timeout=10000)
            page.screenshot(path=str(OUT / '04-interview-view.png'), full_page=True)

            assert not errors, '页面 JS 错误：' + '; '.join(errors)
            browser.close()
        print('SMOKE OK: agent entry + basic mode + today_brief/interview_job 全部通过')
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


if __name__ == '__main__':
    main()
