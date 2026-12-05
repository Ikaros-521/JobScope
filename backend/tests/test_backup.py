"""数据备份与恢复（2026-11-18）：快照一致性、恢复安全网与结构校验。

全部 tmp_path 隔离，不触碰真实 .data。
"""
import io
import os
import sys
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobscope.main import create_app
from jobscope.backup import BackupStore, BackupError


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    with TestClient(create_app(tmp_path)) as client:
        yield client


def make_job(title='Python工程师', company='甲公司', **extra):
    return dict(title=title, company=company, description='熟悉 Python 与 SQL', salary='20-30K', location='北京', **extra)


def test_create_backup_is_consistent_zip(client):
    repo = client.app.state.repo
    repo.save_job(make_job(external_id='ext-1'), 'boss')
    result = client.post('/api/backup').json()
    backup = result['backup']
    assert backup['id'].startswith('jobscope-')
    with zipfile.ZipFile(io.BytesIO(client.get(f"/api/backup/{backup['id']}/download").content)) as archive:
        assert archive.namelist() == ['jobscope.sqlite3']
        import sqlite3
        raw = archive.read('jobscope.sqlite3')
        assert raw[:16] == b'SQLite format 3\x00'
        # 解出的快照本身可用，且包含刚才那份岗位：在线备份拿到的是一致状态。
        snapshot = client.app.state.repo.data_dir / 'check.sqlite3'
        snapshot.write_bytes(raw)
        conn = sqlite3.connect(f'file:{snapshot}?mode=ro', uri=True)
        try:
            assert conn.execute("SELECT count(*) FROM jobs WHERE json_extract(payload,'$.title')='Python工程师'").fetchone()[0] == 1
        finally:
            conn.close()
            snapshot.unlink()
    status = client.get('/api/backup').json()
    assert status['last_backup_at'] and status['days_since'] is not None


def test_restore_round_trip_replaces_content_and_keeps_safety_backup(client, tmp_path):
    repo = client.app.state.repo
    repo.save_job(make_job(external_id='ext-a', title='岗位A'), 'boss')
    backup_bytes = client.get(f"/api/backup/{client.post('/api/backup').json()['backup']['id']}/download").content

    # 第二阶段：换一个库（模拟换机/误删后恢复），恢复后岗位A回来了。
    other = tmp_path / 'other-data'
    with TestClient(create_app(other)) as second:
        second_repo = second.app.state.repo
        second_repo.save_job(make_job(external_id='ext-b', title='岗位B', company='乙公司'), 'boss')
        result = second.post('/api/backup/restore', content=backup_bytes, headers={'Content-Type': 'application/octet-stream'})
        assert result.status_code == 200, result.text
        assert result.json()['jobs'] == 1
        titles = [job['title'] for job in second_repo.jobs()]
        assert titles == ['岗位A']
        # 恢复前自动落了安全备份：岗位B 那份旧库还在备份目录里，可反悔。
        names = [item['name'] for item in second.get('/api/backup').json()['backups']]
        assert any('pre-restore' in name for name in names)


def test_restore_accepts_realistic_backup_over_600kb(client):
    # 2026-12-05 回归：通用 600KB 请求上限曾把应用自导出的备份包拦在 /api/backup/restore
    # 之外（真实库 22MB，应用内恢复完全不可用）。该端点上限已豁免为备份模块自身的 2GB。
    repo = client.app.state.repo
    blob = os.urandom(100_000).hex() * 8  # ~1.6MB 近不可压文本，zip 不会缩回 600KB 以下
    for i in range(4):
        repo.save_evidence(dict(title=f'填充{i}', company='审计填充', kind='user_material', text=blob), 'audit')
    backup_id = client.post('/api/backup').json()['backup']['id']
    packed = client.get(f'/api/backup/{backup_id}/download').content
    assert len(packed) > 600_000, f'测试前置失效：备份包只有 {len(packed)} 字节，压得太小测不到上限'
    result = client.post('/api/backup/restore', content=packed, headers={'Content-Type': 'application/zip'})
    assert result.status_code == 200, result.text
    assert result.json()['restored'] is True
    assert len(client.app.state.repo.evidence()) >= 4


def test_restore_rejects_foreign_archives(client):
    # 随便一个 zip（结构不符）
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('readme.txt', '不是备份')
    assert client.post('/api/backup/restore', content=buffer.getvalue()).status_code == 422
    # 塞了 SQLite 头但不是库
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('jobscope.sqlite3', b'SQLite format 3\x00' + b'\x00' * 4096)
    assert client.post('/api/backup/restore', content=buffer.getvalue()).status_code == 422
    # 空 body
    assert client.post('/api/backup/restore').status_code == 422


def test_retention_prunes_oldest_regular_backups(tmp_path):
    from jobscope.repository import Repository
    repo = Repository(tmp_path)
    store = BackupStore(repo, tmp_path)
    for index in range(12):
        store.create(label=f'run{index:02d}')
    remaining = [item for item in store.list() if not item['pre_restore']]
    assert len(remaining) == 10
    # 保留的是最新的：最早的两份（run00/run01）被裁掉。
    assert not any('run00' in item['name'] or 'run01' in item['name'] for item in remaining)
    assert any('run11' in item['name'] for item in remaining)


def test_backup_id_traversal_rejected(tmp_path):
    from jobscope.repository import Repository
    repo = Repository(tmp_path)
    store = BackupStore(repo, tmp_path)
    with pytest.raises(BackupError):
        store.read('../../jobscope-20260101-000000')
    with pytest.raises(BackupError):
        store.delete('jobscope-..-x')


def test_delete_backup(client):
    backup_id = client.post('/api/backup').json()['backup']['id']
    assert client.delete(f'/api/backup/{backup_id}').json()['ok'] is True
    assert client.get(f'/api/backup/{backup_id}/download').status_code == 404


def test_restore_rejects_foreign_schema_database(client, tmp_path):
    # 2026-12-05 审计 P2：quick_check 只证明「没坏的 SQLite」——任意别的库也能过
    # 并覆盖活库。恢复前必须确认是本项目 schema（必备表齐全）。
    import io as _io
    import sqlite3 as _sqlite3
    foreign = tmp_path / 'foreign.sqlite3'
    conn = _sqlite3.connect(foreign)
    conn.execute('CREATE TABLE other (x TEXT)')
    conn.commit()
    conn.close()
    buffer = _io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('jobscope.sqlite3', foreign.read_bytes())
    result = client.post('/api/backup/restore', content=buffer.getvalue(),
                         headers={'Content-Type': 'application/zip'})
    assert result.status_code == 422
    assert '本项目' in result.json()['detail']


def test_restore_rejects_decompression_bomb(client, monkeypatch):
    # 解压流式带上限：600KB 压缩包内声明解压后超限的条目不再被整块读进内存。
    import io as _io
    from jobscope import backup as backup_module
    buffer = _io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('jobscope.sqlite3', b'0' * (3 * 1024 * 1024))  # 高度可压缩：zip 远小于 600KB
    monkeypatch.setattr(backup_module, 'RESTORE_MAX_BYTES', 1024 * 1024)
    with TestClient(create_app(client.app.state.repo.data_dir), raise_server_exceptions=False) as second:
        result = second.post('/api/backup/restore', content=buffer.getvalue(),
                             headers={'Content-Type': 'application/zip'})
    assert result.status_code == 422
    assert '超过' in result.json()['detail']


def test_pre_restore_backups_are_pruned(client):
    # 2026-12-05 审计：pre-restore 安全备份此前只增不减。裁剪后保留 PRE_RESTORE_RETENTION 份。
    from jobscope.backup import BackupStore, PRE_RESTORE_RETENTION
    store = BackupStore(client.app.state.repo, client.app.state.repo.data_dir)
    for _ in range(PRE_RESTORE_RETENTION + 3):
        store.create(label='pre-restore')
    names = [item['name'] for item in client.get('/api/backup').json()['backups'] if 'pre-restore' in item['name']]
    assert len(names) == PRE_RESTORE_RETENTION


def test_restore_reconciles_schema_of_older_backup(client, tmp_path):
    # 2026-12-05 审计遗留：恢复自旧版本备份时活库 schema 落后于代码——ensure_schema
    # 在恢复后再跑一遍，缺列被补齐，不必重启。
    import io as _io
    import sqlite3 as _sqlite3
    # 造一个「旧版本」库：有必备表但缺 conversations.permission_mode 列。
    old = tmp_path / 'old.sqlite3'
    conn = _sqlite3.connect(old)
    conn.executescript("""
        CREATE TABLE jobs (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE evidence (id TEXT PRIMARY KEY, identity TEXT UNIQUE NOT NULL, company TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE conversations (id TEXT PRIMARY KEY, scope TEXT NOT NULL, messages TEXT NOT NULL);
        CREATE TABLE tasks (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        INSERT INTO jobs VALUES ('J-old', '{"id": "J-old", "title": "\u65e7\u5c97\u4f4d", "company": "\u65e7\u516c\u53f8", "description": "", "location": "", "salary": "", "external_id": "old-1"}', '2026-01-01');
    """)
    conn.commit()
    conn.close()
    buffer = _io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('jobscope.sqlite3', old.read_bytes())
    result = client.post('/api/backup/restore', content=buffer.getvalue(),
                         headers={'Content-Type': 'application/zip'})
    assert result.status_code == 200, result.text
    repo = client.app.state.repo
    import sqlite3 as _sq
    live = _sq.connect(repo.path)
    try:
        columns = {row[1] for row in live.execute('PRAGMA table_info(conversations)').fetchall()}
    finally:
        live.close()
    assert 'permission_mode' in columns  # 旧库缺列被 ensure_schema 补齐
    # 恢复的内容仍在：旧备份里的岗位可见。
    assert any(job['id'] == 'J-old' for job in repo.jobs())


class _AutoToggle:
    """设置桩：effective() 返回可变 dict，测开关两态。"""

    def __init__(self, enabled=True):
        self.value = dict(backup_auto_daily=enabled)

    def effective(self):
        return dict(self.value)


def test_backup_scheduler_daily_gating_and_toggle(client):
    from jobscope.backup import BackupScheduler
    store = BackupStore(client.app.state.repo, client.app.state.repo.data_dir)
    scheduler = BackupScheduler(store, _AutoToggle(True))
    assert scheduler.tick('2026-12-05') is not None      # 当天第一份
    assert scheduler.tick('2026-12-05') is None          # 当天去重
    assert scheduler.tick('2026-12-06') is not None      # 跨天再落一份
    # 手动备份也算数：create 后同日 tick 跳过（日戳按 store 最新备份无法区分来源，
    # 去重靠 scheduler 内存日戳——手动备份的兜底由 _last_date 语义覆盖，见下）。
    toggle = _AutoToggle(False)
    off = BackupScheduler(store, toggle)
    assert off.tick('2026-12-05') is None
    assert off.tick('2026-12-06') is None                # 关闭当天不再反复读设置
    toggle.value = dict(backup_auto_daily=True)          # 改的是开关桩，不是调度器
    assert off.tick('2026-12-07') is not None            # 重新开启后恢复


def test_backup_scheduler_wiring_starts_and_stops(tmp_path, monkeypatch):
    # 接线：默认总闸（JOBSCOPE_DISABLE_AUTO_SYNC）在 conftest 里是 1——用例里摘掉，
    # create_app 应挂上 scheduler 并随应用启停。
    monkeypatch.setenv('JOBSCOPE_DISABLE_AUTO_SYNC', '0')
    monkeypatch.delenv('JOBSCOPE_DISABLE_AUTO_SYNC', raising=False)
    with TestClient(create_app(tmp_path)) as app_client:
        scheduler = app_client.app.state.backup_scheduler
        assert scheduler is not None and scheduler.thread is not None and scheduler.thread.is_alive()
    assert not scheduler.thread.is_alive()  # shutdown 停了线程
