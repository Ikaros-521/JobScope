"""待决策队列的端点（2026-12-12 易用性方案批次 7B）。

口径、排序与三理由都在 decide_queue.py，这里只做参数校验。队列是今日概览里独立加载的
一块（有自己的骨架 / 错误态），不并进 /api/dashboard——粗排要逐条过几百个岗位的正文，
不该拖慢今日页其余部分的首屏。
"""
from fastapi import Query

from . import decide_queue


def register(app, repo):
    @app.get('/api/jobs/decide')
    def decide_queue_page(sources: str = Query(default='', max_length=200),
                          limit: int = Query(default=5, ge=1, le=decide_queue.DECIDE_MAX_LIMIT),
                          offset: int = Query(default=0, ge=0)):
        # sources 逗号分隔的来源 id；空串走默认（只看 boss）；'all' 显示全部来源。
        wanted = tuple(part.strip() for part in sources.split(',') if part.strip())
        return decide_queue.queue(repo, sources=wanted, limit=limit, offset=offset)
