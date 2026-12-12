"""导航与教程同步守卫（2026-12-12 易用性方案批次 7，杠杆 G）。

侧栏改成两层：常用入口常驻，其余视图收进「全部工作区」（navigation.ts）。两件事容易回潮：

- 「18 个视图一个不删」——往 ViewId 加视图时忘了挂进导航，深链与 ⌘K 还能到、侧栏却再也点不到；
  同一个视图挂两次则会出两个高亮项。
- 教程步骤用选择器指导航元素（`#nav-quick` / `#nav-section-prep`…）。分组重排过好几次，教程里的
  旧 id 一旦对不上，那一步只会静默退化成居中卡片，没有任何报错。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2] / 'frontend' / 'src'


def _navigation():
    text = (ROOT / 'navigation.ts').read_text(encoding='utf-8')
    views = re.findall(r'"([a-z-]+)"', re.search(r'export type ViewId\s*=\s*([^;]+);', text).group(1))
    quick_text = text.split('export const QUICK_NAV', 1)[1].split('export const WORKSPACE_SECTIONS', 1)[0]
    sections_text = text.split('export const WORKSPACE_SECTIONS', 1)[1].split('export const NAV_GROUPS', 1)[0]
    groups_text = text.split('export const NAV_GROUPS', 1)[1].split('export const NAV_ITEMS', 1)[0]
    item = r'\{\s*id:\s*"([a-z-]+)",\s*icon:'
    return {
        'views': views,
        'quick': re.findall(item, quick_text),
        'section_items': re.findall(item, sections_text),
        'sections': re.findall(r'\{\s*id:\s*"([a-z-]+)",\s*label:', sections_text),
        'groups': re.findall(r'\{\s*id:\s*"([a-z-]+)",\s*label:', groups_text),
    }


def test_every_view_has_exactly_one_navigation_entry():
    """ViewId 里的每个视图在侧栏恰好出现一次：常用入口一次，或「全部工作区」的某个分段里一次。"""
    nav = _navigation()
    listed = [*nav['quick'], *nav['section_items']]
    missing = [view for view in nav['views'] if listed.count(view) == 0]
    duplicated = sorted({view for view in listed if listed.count(view) > 1})
    unknown = sorted(set(listed) - set(nav['views']))
    assert not missing, f'这些视图没有挂进侧栏导航（深链能到、侧栏点不到）：{missing}'
    assert not duplicated, f'这些视图在导航里出现了多次：{duplicated}'
    assert not unknown, f'导航里有 ViewId 之外的条目：{unknown}'
    assert len(nav['groups']) == 1, '现在只有一个可折叠分组「全部工作区」；再加分组要同步教程与 App 的展开逻辑'


def test_quick_navigation_stays_short():
    """常用入口是「一眼看完」的那几个（方案目标：默认可见导航不超过 7 项）。往里加之前先想清楚
    拿掉哪个——加到七八个就又回到「18 项全展开」的老路。"""
    nav = _navigation()
    assert len(nav['quick']) <= 6, f'常用入口有 {len(nav["quick"])} 个，超过 6 个就该收进「全部工作区」'


def test_tutorial_selectors_point_at_real_elements():
    """教程每一步的选择器都要在源码里找得到目标：导航 id 对 navigation.ts 的分组 / 分段，
    类选择器对任一 .tsx 里出现过的 className。"""
    nav = _navigation()
    nav_ids = {'nav-quick', *(f'nav-group-{group}' for group in nav['groups']),
               *(f'nav-section-{section}' for section in nav['sections'])}
    # 各族 id 在 App.tsx 里怎么渲染：常用入口是写死的 id，分组 / 分段跟着 navigation.ts 的 id 拼。
    renders = {'nav-quick': 'id="nav-quick"', 'nav-group-': 'id={`nav-group-${group.id}`}',
               'nav-section-': 'id={`nav-section-${section.id}`}'}
    app = (ROOT / 'App.tsx').read_text(encoding='utf-8')
    sources = '\n'.join(path.read_text(encoding='utf-8') for path in ROOT.rglob('*.tsx'))
    tutorial = (ROOT / 'Tutorial.tsx').read_text(encoding='utf-8')
    selectors = re.findall(r'selector:\s*"([^"]+)"', tutorial)
    assert selectors, '教程里没有解析到任何 selector，解析式过期了要同步改'
    problems = []
    for selector in selectors:
        name = selector.removeprefix('#').removeprefix('.')
        if selector.startswith('#nav-'):
            family = next((key for key in ('nav-group-', 'nav-section-', 'nav-quick') if name.startswith(key)), None)
            if family is None or name not in nav_ids or renders[family] not in app:
                problems.append(f'{selector}：不是 navigation.ts 里的分组 / 分段，或 App.tsx 没有渲染这个 id')
        elif selector.startswith('.'):
            if not re.search(rf'className=(?:"[^"]*\b{re.escape(name)}\b|\{{`[^`]*\b{re.escape(name)}\b)', sources):
                problems.append(f'{selector}：源码里没有这个 className')
        else:
            problems.append(f'{selector}：不认识的选择器形态，守卫要补这一类')
    assert not problems, '教程步骤指向了不存在的界面元素（那一步会静默退化成居中卡片）：\n' + '\n'.join(problems)


def test_tutorial_version_is_an_integer_and_rolled_forward():
    """版本号只能往前滚：改了 STEPS 却忘了递增，看过旧版教程的用户不会再被提醒。"""
    text = (ROOT / 'Tutorial.tsx').read_text(encoding='utf-8')
    match = re.search(r'export const TUTORIAL_VERSION = (\d+);', text)
    assert match, 'Tutorial.tsx 里找不到 TUTORIAL_VERSION'
    assert int(match.group(1)) >= 24, '教程版本号回退了'
