"""全库回填端点（2026-12-09 决策队列 B2）：可靠度免费层 + 评估 LLM 慢层。

骨架与语义在 backfill.py；这里只做 HTTP 编排：任务登记、后台线程、状态/取消端点。
一个 kind 同时只允许一个活动回填（BackfillRegistry 占位拒绝）；进度走 tasks 表，
前端用既有任务轮询即可看到。"""
import logging
import threading

from fastapi import HTTPException
from fastapi import Path as PathParam
from pydantic import BaseModel, Field

from .backfill import BackfillRegistry, run_analyze_backfill, run_reliability_backfill
from .repository import now

logger = logging.getLogger(__name__)


class AnalyzeBackfillInput(BaseModel):
    limit: int = Field(default=0, ge=0, le=2000, description='本次最多回填多少岗位；0=全量')


def register(app, repo):
    backfills = BackfillRegistry()
    app.state.backfills = backfills  # exposed for tests: join/inspect 回填状态

    def _finish_task(task, summary, kind_label):
        if summary['cancelled']:
            task.update(status='cancelled', message=f'{kind_label}已取消：完成 {summary["done"]}/{summary["total"]}',
                        count=summary['done'], updated_at=now())
        else:
            message = f'{kind_label}完成：共 {summary["total"]}，本次处理 {summary["done"]}'
            if summary.get('skipped'):
                message += f'，已是最新跳过 {summary["skipped"]}'
            if summary.get('failed'):
                message += f'，失败 {summary["failed"]}'
            task.update(status='completed', message=message, count=summary['done'], updated_at=now())
        repo.update_task(task)

    @app.post('/api/backfill/reliability')
    def start_reliability_backfill():
        if not repo.company_id_names():
            raise HTTPException(409, '还没有公司档案：先采集或导入岗位后再回填')
        task = repo.create_task('reliability_backfill', '全库')
        cancel, ok = backfills.begin('reliability', task)
        if not ok:
            raise HTTPException(409, '求职参考回填已在进行中，可在任务列表里看进度或取消')

        def worker():
            try:
                summary = run_reliability_backfill(repo, task, cancel)
                _finish_task(task, summary, '求职参考回填')
                logger.info('求职参考回填结束：%s', summary)
            finally:
                backfills.finish('reliability')

        threading.Thread(target=worker, daemon=True, name='backfill-reliability').start()
        return dict(task_id=task['id'], kind='reliability', cancelled=False)

    @app.post('/api/backfill/analyze')
    def start_analyze_backfill(data: AnalyzeBackfillInput | None = None):
        from .settings import purpose_configured
        if not purpose_configured('analysis'):
            raise HTTPException(409, '未绑定分析模型：请先在设置中心给「分析」功能绑定渠道')
        if not repo.resume()['text'].strip():
            raise HTTPException(409, '还没有简历：先在简历工坊导入一份简历，评估才有取材')
        task = repo.create_task('analyze_backfill', '全库')
        cancel, ok = backfills.begin('analyze', task)
        if not ok:
            raise HTTPException(409, '评估回填已在进行中，可在任务列表里看进度或取消')
        limit = data.limit if data else 0

        def worker():
            try:
                summary = run_analyze_backfill(repo, task, cancel, limit=limit)
                _finish_task(task, summary, '评估回填')
                logger.info('评估回填结束：total=%s done=%s failed=%s cancelled=%s',
                            summary['total'], summary['done'], summary['failed'], summary['cancelled'])
            finally:
                backfills.finish('analyze')

        threading.Thread(target=worker, daemon=True, name='backfill-analyze').start()
        return dict(task_id=task['id'], kind='analyze', cancelled=False)

    @app.get('/api/backfill')
    def backfill_status():
        active = backfills.active_kinds()
        return {'kinds': active}

    @app.post('/api/backfill/{kind}/cancel')
    def cancel_backfill(kind: str = PathParam(max_length=40)):
        if kind not in ('reliability', 'analyze'):
            raise HTTPException(404, '未知回填类型')
        if not backfills.cancel(kind):
            raise HTTPException(404, '该回填未在进行中')
        return dict(ok=True, kind=kind, cancelled=True)
