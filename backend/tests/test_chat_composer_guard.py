"""对话输入框停止键防误触守卫（2026-12-12 易用性方案批次 7A 连带修复）。

发送键与停止键是同一个按钮节点（发送后原地换标签）：发送后紧接着的第二下点击——手快双击、
自动发送的入口被补点一下——会落在已经变成「停止」的按钮上，把刚发出的对话立刻取消。
（实测：Agent 入口「发起对话」后约 100ms 按钮即变成停止；旧冒烟补点的那一下每次都把刚发出的
run 取消掉。）行为由 scripts/smoke_agent_entry.py 第 5 步端到端验收，这里钉住两处容易回潮的事实。
"""
from pathlib import Path
import re

SOURCE = Path(__file__).resolve().parents[2] / 'frontend' / 'src' / 'chat' / 'ChatComposer.tsx'


def test_stop_button_click_goes_through_the_guard():
    """停止键的点击必须经过防误触处理（窗口内不响应），不能直接接 onStop。"""
    text = SOURCE.read_text(encoding='utf-8')
    button = re.search(r'className="composer-stop"(?:(?!>).)*?onClick=\{(\w+)\}', text, re.S)
    assert button, 'ChatComposer.tsx 里找不到 composer-stop 按钮的 onClick，守卫解析式过期了要同步改'
    handler = re.search(rf'function {button.group(1)}\(\)\s*\{{(.*?)\n  \}}', text, re.S)
    assert handler, f'停止键的点击处理 {button.group(1)} 不是本文件里的具名函数，防误触逻辑丢了'
    body = handler.group(1)
    assert 'STOP_GUARD_MS' in body and 'onStop()' in body, (
        f'{button.group(1)} 里没有「窗口内不响应、窗口外才 onStop」的逻辑')


def test_guard_clock_is_cleared_when_not_running():
    """「刚开始」的时刻只在不生成时清空：不清的话下一轮 run 刚开始会读到上一轮的时刻、
    窗口形同虚设（第一版就是这么错的，冒烟里第二轮 run 直接被取消）。"""
    text = SOURCE.read_text(encoding='utf-8')
    assert re.search(
        r'useEffect\(\(\)\s*=>\s*\{.*?runningSinceRef\.current\s*=\s*running\s*\?\s*performance\.now\(\)'
        r'\s*:\s*null;.*?\},\s*\[running\]\);',
        text,
        re.S,
    ), 'runningSinceRef 必须在 [running] 的 effect 里「生成中记时刻、不生成清空」'
