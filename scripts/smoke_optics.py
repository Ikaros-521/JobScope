"""光学组件的 8766 隔离实例冒烟：上下文试管 + 用量浮窗 + 推理滑块 + 切工水晶。

覆盖 2026-12-05 交付（借鉴 obsidian-prism 的视觉语言，净室重写）：
1. 试管常驻输入框旁；点开浮窗看上下文切片与配额余量；
2. 配额：渠道自填 5 小时 / 周度限额（requests 口径），窗口自首条调用起算——
   发送前后 used 0 → 1 → 2，浮窗行与 /api/usage/quota 数值对账；
3. 推理滑块：渠道配 thinking_toggle 映射后出现，默认档=映射第一档；点「开」档位 →
   会话落库 reasoning_level='on'，下一条请求体带 thinking.type='enabled'；
4. 切工水晶：模型名含 orchestrator 时滑块轨道换成水晶条（is-crystal / .reason-track.crystal）。

约定：脚本自起 8766 隔离实例（独立 JOBSCOPE_DATA_DIR，原生 Windows 路径，先核对日志里的
数据目录）；假渠道为本地 SSE 桩；关闭对话记忆提取。运行：D:/Miniconda/python.exe scripts/smoke_optics.py
（playwright 不在项目 .venv）。
"""
import json
import os
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'output' / 'optics-ui'
OUT.mkdir(parents=True, exist_ok=True)
BASE = 'http://127.0.0.1:8766'
# worktree 不带 .venv：优先环境变量指定，回落主仓库检出（F:/JobScope）的虚拟环境。
VENV_PYTHON = (os.environ.get('JOBSCOPE_VENV_PYTHON')
               or str(ROOT / '.venv' / 'Scripts' / 'python.exe')
               or str(Path(r'F:/JobScope/.venv/Scripts/python.exe')))
if not Path(VENV_PYTHON).exists():
    VENV_PYTHON = str(Path(r'F:/JobScope/.venv/Scripts/python.exe'))
REQUESTS = []
USAGE = dict(prompt_tokens=1000, completion_tokens=50, total_tokens=1050)
ANSWERS = {'你好': '光学冒烟：第一条已记账。', '换个说法': '光学冒烟：第二条按开启档位记账。'}


class Model(BaseHTTPRequestHandler):
    """OpenAI 兼容假渠道：直接回文本，每个流式响应末尾带 usage 帧。"""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        REQUESTS.append(body)
        answer = ANSWERS.get(body['messages'][-1]['content'], '收到。')
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        # stub 流式禁 Content-Length（既有冒烟约定）
        self.end_headers()

        def emit(payload):
            self.wfile.write(b'data: ' + json.dumps(payload, ensure_ascii=False).encode() + b'\n\n')
        emit(dict(choices=[dict(delta=dict(content=answer))]))
        emit(dict(choices=[dict(delta={}, finish_reason='stop')]))
        emit(dict(choices=[], usage=USAGE))
        self.wfile.write(b'data: [DONE]\n\n')


def wait_health(timeout=60):
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + '/api/health', timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError('8766 隔离实例未在限时内就绪')


def send_message(page, text, reply):
    composer = page.locator('.chat-global .chat-composer textarea')
    composer.fill(text)
    page.locator('.chat-global').get_by_role('button', name='发送消息', exact=True).click()
    expect(page.locator('.chat-global .chat-bubble.assistant').last).to_contain_text(reply, timeout=45000)


def open_popover(page):
    page.locator('.chat-global .context-vial').click()
    expect(page.locator('.usage-popover')).to_be_visible()
    # 浮窗打开即拉台账，等配额区出数据再断言。
    expect(page.locator('.usage-quota-channel')).to_be_visible(timeout=15000)


def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    data_dir = os.path.join(tempfile.gettempdir(), 'jobscope-smoke-optics')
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
        assert 'jobscope-smoke-optics' in log, '隔离实例未使用独立数据目录：' + log[:400]

        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            page = browser.new_page(viewport={'width': 1440, 'height': 1000})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))

            # 渠道：推理映射（thinking_toggle）+ 配额（requests 口径 3 次 / 5 小时、10 次 / 周），
            # 模型清单带一个 orchestrator 名字供水晶轨道验证；绑为对话默认渠道。
            saved = page.request.post(BASE + '/api/settings/llm-channels', data=json.dumps(dict(
                name='光学院渠道', channel='zhipu', protocol='openai',
                url=f'http://127.0.0.1:{server.server_port}/v1', model='glm-fixture',
                models=['glm-fixture', 'orchestrator-fixture'], key='sk-test',
                reasoning={'off': {'thinking': {'type': 'disabled'}}, 'on': {'thinking': {'type': 'enabled'}}},
                reasoning_default='off',
                quota=dict(unit='requests', five_hour=3, weekly=10))), headers={'content-type': 'application/json'})
            assert saved.status == 200, saved.text()
            channel_id = saved.json()['channel']['id']
            bound = page.request.put(BASE + '/api/settings/bindings', data=json.dumps(dict(
                purpose='agent', kind='channel', channel_id=channel_id, model='glm-fixture')),
                headers={'content-type': 'application/json'})
            assert bound.status == 200, bound.text()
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

            # 1) 试管常驻 + 浮窗切片：空闲态切片含系统提示 / 工具声明；配额窗口未开启。
            expect(page.locator('.chat-global .context-vial')).to_be_visible()
            open_popover(page)
            slices = page.locator('.usage-popover .usage-slice-label')
            expect(slices.filter(has_text='系统提示')).to_be_visible()
            expect(slices.filter(has_text='工具声明')).to_be_visible()
            expect(page.locator('.usage-quota-channel.is-current .usage-quota-name')).to_contain_text('光学院渠道')
            expect(page.locator('.usage-popover .quota-row.is-idle').first).to_contain_text('窗口未开启')
            page.screenshot(path=str(OUT / '01-idle-popover.png'), full_page=True)
            page.keyboard.press('Escape')
            expect(page.locator('.usage-popover')).to_have_count(0)

            # 2) 第一条消息 → 台账记 1 次：浮窗行与端点数值对账（剩余 2 / 3）。
            send_message(page, '你好', ANSWERS['你好'])
            quota = page.request.get(BASE + '/api/usage/quota').json()['channels'][0]
            assert quota['channel_id'] == channel_id and quota['unit'] == 'requests', quota
            assert quota['five_hour']['used'] == 1 and quota['five_hour']['remaining'] == 2, quota['five_hour']
            assert quota['five_hour']['status'] == 'ok' and quota['weekly']['used'] == 1, quota
            open_popover(page)
            expect(page.locator('.usage-popover .quota-row').first).to_contain_text('剩余 2 / 3')
            page.screenshot(path=str(OUT / '02-quota-after-one.png'), full_page=True)
            page.keyboard.press('Escape')
            expect(page.locator('.usage-popover')).to_have_count(0)

            # 3) 推理滑块：默认档=映射第一档（关）；点「开」→ 会话落库，请求体带上 thinking.enabled。
            trigger = page.locator('.chat-global .reasoning-trigger')
            expect(trigger).to_contain_text('关')
            assert 'is-default' in (trigger.get_attribute('class') or ''), trigger.get_attribute('class')
            assert 'is-crystal' not in (trigger.get_attribute('class') or '')
            trigger.click()
            expect(page.locator('.reasoning-popover .reason-track.stars')).to_be_visible()
            page.locator('.reasoning-popover .reasoning-step', has_text='开').click()
            conversation_id = page.request.get(BASE + '/api/conversations?scope=global').json()['conversations'][0]['id']
            deadline = time.time() + 15
            level = ''
            while time.time() < deadline:
                level = page.request.get(BASE + f'/api/conversations/{conversation_id}').json()['reasoning_level']
                if level == 'on':
                    break
                page.wait_for_timeout(200)
            assert level == 'on', f'推理档位未落库：{level!r}'
            page.keyboard.press('Escape')
            expect(page.locator('.reasoning-popover')).to_have_count(0)
            send_message(page, '换个说法', ANSWERS['换个说法'])
            assert REQUESTS[0]['thinking'] == {'type': 'disabled'}, REQUESTS[0].get('thinking')
            assert REQUESTS[1]['thinking'] == {'type': 'enabled'}, REQUESTS[1].get('thinking')

            # 4) 切工水晶：模型名带 orchestrator → 触发器与轨道换成水晶条。
            page.locator('.chat-global .composer-model select').select_option(f'{channel_id}|orchestrator-fixture')
            expect(page.locator('.chat-global .reasoning-trigger.is-crystal')).to_be_visible(timeout=15000)
            page.locator('.chat-global .reasoning-trigger.is-crystal').click()
            expect(page.locator('.reasoning-popover .reason-track.crystal')).to_be_visible()
            page.screenshot(path=str(OUT / '03-crystal-slider.png'), full_page=True)
            page.keyboard.press('Escape')

            assert not errors, '页面 JS 错误：' + '; '.join(errors)
            browser.close()
        print('SMOKE OK: 试管浮窗切片 / 配额窗口起算与对账 / 滑块改档落库与请求体并入 / Orchestrator 水晶 全部通过')
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


if __name__ == '__main__':
    main()
