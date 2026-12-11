"""面经：抖音搜索/入库 / ASR 设置 / 分析 run（模型与采集全打桩，数据 tmp_path 隔离）。

配置挂接金丝雀照 test_transcripts 模式：search 任务与 analyze run 都在后台线程，
contextvar 不跨线程——生效配置必须显式挂，否则回落环境变量 →「地址为空」。
"""
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope.experience_runs import ExperienceManager
from jobscope.main import create_app
from jobscope.repository import Repository


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBSCOPE_LLM_URL", "https://example.com/v1/chat/completions")
    monkeypatch.setenv("JOBSCOPE_LLM_MODEL", "test")
    with TestClient(create_app(tmp_path)) as value:
        yield value


@pytest.fixture
def bare_client(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBSCOPE_LLM_URL", raising=False)
    with TestClient(create_app(tmp_path)) as value:
        yield value


CANDIDATE = dict(aweme_id='7300000000000000001', title='字节后端面经分享', desc='三轮技术面全记录',
                 author='求职日记', url='https://www.douyin.com/video/7300000000000000001',
                 duration_sec=480, digg_count=1200)
CANDIDATE_B = dict(aweme_id='7300000000000000002', title='Python 入门课推广', desc='零基础学编程',
                   author='课程号', url='https://www.douyin.com/video/7300000000000000002',
                   duration_sec=90, digg_count=50)


def join_run(client, run_id, timeout=5):
    handle = client.app.state.experience_runs.get(run_id)
    if handle and handle.thread is not None:
        handle.thread.join(timeout=timeout)


def make_job(repo, title='后端开发工程师', company='字节跳动'):
    return repo.save_job(dict(title=title, company=company,
                              description='负责服务端架构与高并发链路，要求 Go/Java 与分布式经验', location='北京'), 'user_import')


def create_records(client, candidates=(CANDIDATE,), keyword='字节跳动 面经', job_id=''):
    body = dict(keyword=keyword, job_id=job_id, candidates=list(candidates))
    response = client.post('/api/experiences', json=body)
    assert response.status_code == 200, response.text
    return response.json()


def wait_task(client, task_id, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = client.get(f'/api/tasks/{task_id}').json().get('task') or {}
        if task.get('status') != 'running':
            return task
        time.sleep(0.05)
    raise AssertionError(f'任务 {task_id} 未在 {timeout}s 内结束')


# ---- 纯函数：卡片归一化 / 点赞数解析 / 播放地址提取 ----

def test_parse_count():
    from jobscope.douyin import _parse_count
    assert _parse_count('1013') == 1013
    assert _parse_count('1.2万') == 12000
    assert _parse_count('850w') == 8500000
    assert _parse_count('850W') == 8500000
    assert _parse_count('') == 0
    assert _parse_count('图文') == 0


def test_normalize_cards():
    from jobscope.douyin import _normalize_cards
    raw = [
        dict(aweme_id='7300000000000000001', title='字节后端面经', author='求职日记',
             digg='1.2万', label='08:34',
             href='https://www.douyin.com/video/7300000000000000001'),
        dict(aweme_id='7300000000000000002', title='面经图文帖', author='小张',
             digg='154', label='图文', href='https://www.douyin.com/note/7300000000000000002'),
        dict(aweme_id='not-a-number', title='坏数据'),
        'garbage',
    ]
    items = _normalize_cards(raw)
    assert len(items) == 2
    video, note = items
    assert video['duration_sec'] == 8 * 60 + 34 and video['digg_count'] == 12000
    assert video['kind'] == 'video' and video['url'].endswith('/video/7300000000000000001')
    assert note['kind'] == 'note' and note['duration_sec'] == 0 and note['digg_count'] == 154
    assert _normalize_cards(None) == []


def test_pick_play_url_fallbacks():
    from jobscope.douyin import _pick_play_url
    assert _pick_play_url(dict(aweme_detail=dict(video=dict(
        play_addr=dict(url_list=['https://www.douyin.com/aweme/v1/playwm/?video_id=x']))))) \
        == 'https://www.douyin.com/aweme/v1/play/?video_id=x'
    assert _pick_play_url(dict(aweme_detail=dict(video=dict(
        play_addr_h264=dict(url_list=['https://cdn.example.com/play/abc']))))) == 'https://cdn.example.com/play/abc'
    assert _pick_play_url(dict(aweme_detail=dict(video=dict(
        bit_rate=[dict(play_addr=dict(url_list=['https://cdn.example.com/bit/abc']))])))) \
        == 'https://cdn.example.com/bit/abc'
    assert _pick_play_url(None) == ''


# ---- Repository：CRUD / aweme 幂等 / 注入匹配 ----

def test_repo_experience_crud_and_dedupe(tmp_path):
    repo = Repository(tmp_path)
    from jobscope.experience import new_experience
    record = repo.save_interview_experience(new_experience(CANDIDATE, '字节 面经'))
    assert repo.experience_by_aweme(CANDIDATE['aweme_id'])['id'] == record['id']
    assert repo.experience_by_aweme('missing') is None
    summary = repo.interview_experiences()[0]
    assert summary['status'] == 'discovered' and summary['has_analysis'] is False and 'keyword' in summary
    assert repo.get_interview_experience(record['id'])['title'] == CANDIDATE['title']
    assert repo.delete_interview_experience(record['id'])
    assert repo.get_interview_experience(record['id']) is None


def test_repo_experiences_matching(tmp_path):
    repo = Repository(tmp_path)
    from jobscope.experience import new_experience
    hit = new_experience(CANDIDATE, '字节跳动 后端 面经')
    hit.update(company='字节跳动', role='后端开发', status='done',
               analysis=dict(markdown='## 提问清单\n- 讲讲高并发场景设计', generated_at='2026-11-29'))
    miss = new_experience(CANDIDATE_B, '课程推广')
    miss.update(status='done', analysis=dict(markdown='无关内容', generated_at='2026-11-29'))
    pending = new_experience(dict(CANDIDATE, aweme_id='7300000000000000003'), '字节 面经')
    pending.update(company='字节跳动', status='discovered')
    for record in (hit, miss, pending):
        repo.save_interview_experience(record)
    matched = repo.experiences_matching('字节跳动了', '后端')  # 互为子串也算命中
    assert [item['id'] for item in matched] == [hit['id']]
    assert repo.experiences_matching('不存在公司', '') == []


# ---- 搜索任务：douyin.search 打桩 + pre_filter 初筛 ----

def test_search_task_completed_with_filter(client, monkeypatch):
    monkeypatch.setattr('jobscope.douyin.search',
                        lambda keyword, limit, data_dir=None, progress=None, **options:
                        dict(status='completed', message='抖音搜索完成：共 2 条候选。',
                             candidates=[dict(CANDIDATE), dict(CANDIDATE_B)]))
    # 初筛 LLM：只保留第 1 条（真实面经），第 2 条是课程推广
    monkeypatch.setattr('jobscope.model_transport.complete',
                        lambda config, system, user, **kw: ('{"keep":[1]}', {}))
    response = client.post('/api/experiences/search',
                           json=dict(keyword='字节跳动 面经', limit=10, pre_filter=True))
    assert response.status_code == 200, response.text
    task = wait_task(client, response.json()['task']['id'])
    assert task['status'] == 'completed' and task['result_status'] == 'completed'
    candidates = task['candidates']
    assert len(candidates) == 2
    assert candidates[0]['recommended'] is True and candidates[1]['recommended'] is False


def test_search_task_needs_login(client, monkeypatch):
    monkeypatch.setattr('jobscope.douyin.search',
                        lambda keyword, limit, data_dir=None, progress=None, **options:
                        dict(status='needs_login', message='未收到搜索结果。请在项目浏览器中登录抖音。',
                             candidates=[]))
    response = client.post('/api/experiences/search', json=dict(keyword='面经'))
    task = wait_task(client, response.json()['task']['id'])
    assert task['status'] == 'blocked' and task['result_status'] == 'needs_login'
    assert '登录' in task['message']


def test_filter_candidates_degrades_on_llm_failure(client, monkeypatch):
    from jobscope.experience import filter_candidates
    monkeypatch.setattr('jobscope.model_transport.complete',
                        lambda config, system, user, **kw: (_ for _ in ()).throw(ValueError('模型炸了')))
    candidates = [dict(CANDIDATE)]
    result, note = filter_candidates(dict(mode='remote'), candidates)
    assert result is candidates and 'recommended' not in result[0]
    assert '初筛' in note


# ---- 入库：幂等 / 岗位回填 ----

def test_create_experiences_dedupe_and_job_fill(client):
    repo = client.app.state.repo
    job = make_job(repo)
    data = create_records(client, candidates=(CANDIDATE,), job_id=job['id'])
    assert len(data['created']) == 1 and data['skipped'] == 0
    assert data['created'][0]['company'] == '字节跳动' and data['created'][0]['role'] == '后端开发工程师'
    # 同视频再来一次 → 幂等跳过，409 提示
    response = client.post('/api/experiences', json=dict(keyword='k', job_id='', candidates=[CANDIDATE]))
    assert response.status_code == 409
    assert create_records(client, candidates=(CANDIDATE_B,))['skipped'] == 0


# ---- 分析 run：full 链路（下载→转写→流式分析）/ 事件顺序 / 媒体清理 ----

FAKE_ASR = ([dict(start=0.0, end=4.0, text='大家好，今天分享字节后端三面。'),
             dict(start=4.0, end=9.5, text='第一面问了项目深挖和高并发设计。')],
            '大家好，今天分享字节后端三面。第一面问了项目深挖和高并发设计。', 9.5)
FAKE_MARKDOWN = '## 公司与岗位概况\n字节后端。\n\n## 提问清单\n- 高并发场景设计'


def patch_full_pipeline(monkeypatch, *, on_delta_text=('第一段。', '第二段。')):
    monkeypatch.setattr('jobscope.asr.available', lambda: True)
    monkeypatch.setattr('jobscope.asr.transcribe',
                        lambda path, size='small', **kwargs: FAKE_ASR)

    def fake_fetch(aweme_id, out_path, data_dir=None):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b'fake-video-bytes')
        return dict(status='completed', message='视频下载完成。', path=str(out_path))

    monkeypatch.setattr('jobscope.douyin.fetch_video', fake_fetch)

    def fake_stream(config, system, user, *, max_tokens=0, temperature=None, timeout=0, on_delta=None):
        for text in on_delta_text:
            if on_delta:
                on_delta(text)
        return ''.join(on_delta_text), {}

    monkeypatch.setattr('jobscope.experience.stream_complete', fake_stream)


def event_stages(handle):
    return [(kind, payload.get('stage')) for kind, payload in handle.events]


def test_analyze_run_full_pipeline(client, monkeypatch):
    repo = client.app.state.repo
    patch_full_pipeline(monkeypatch)
    record = create_records(client)['created'][0]
    response = client.post(f"/api/experiences/{record['id']}/analyze")
    assert response.status_code == 200, response.text
    join_run(client, response.json()['run_id'])
    done = client.get(f"/api/experiences/{record['id']}").json()
    experience = done['experience']
    assert done['active_run'] is None
    assert experience['status'] == 'done' and experience['mode'] == 'full'
    assert experience['transcript'].startswith('大家好')
    assert experience['asr_meta']['model'] == 'small'
    assert experience['analysis']['markdown'] == '第一段。第二段。'
    # 默认 keep_media=False：转写成功即删媒体
    assert experience['media_path'] == ''
    assert not (Path(repo.data_dir) / 'experiences_media' / f"{CANDIDATE['aweme_id']}.mp4").exists()
    # 事件序列：start → downloading → transcribing → transcribed → analyzing → delta×2 → completed → done
    kinds = [kind for kind, _ in event_stages(client.app.state.experience_runs.get(response.json()['run_id']))]
    assert kinds == ['start', 'progress', 'progress', 'progress', 'progress', 'delta', 'delta', 'progress', 'done']
    stages = [stage for _, stage in event_stages(client.app.state.experience_runs.get(response.json()['run_id']))]
    assert stages[:5] == [None, 'downloading', 'transcribing', 'transcribed', 'analyzing']


def test_analyze_run_keep_media_and_reuse_transcript(client, monkeypatch):
    repo = client.app.state.repo
    client.put('/api/settings/system', json=dict(
        chat_display_mode='merged', show_reasoning=True,
        agent_limits=dict(max_model_calls=50, max_tool_calls=50, context_characters=100000, max_seconds=600),
        asr_model='base', experience_keep_media=True))
    patch_full_pipeline(monkeypatch)
    record = create_records(client)['created'][0]
    response = client.post(f"/api/experiences/{record['id']}/analyze")
    join_run(client, response.json()['run_id'])
    experience = client.get(f"/api/experiences/{record['id']}").json()['experience']
    assert experience['asr_meta']['model'] == 'base'
    media = Path(repo.data_dir) / 'experiences_media' / f"{CANDIDATE['aweme_id']}.mp4"
    assert media.exists() and experience['media_path'].endswith('.mp4')
    # 重跑：有转写缓存 → 跳过下载与转写（直接 analyzing），媒体按设置保留
    calls = []
    monkeypatch.setattr('jobscope.douyin.fetch_video',
                        lambda *a, **k: calls.append(a) or dict(status='failed', message='不应再次下载'))
    response = client.post(f"/api/experiences/{record['id']}/analyze")
    join_run(client, response.json()['run_id'])
    assert client.get(f"/api/experiences/{record['id']}").json()['experience']['status'] == 'done'
    assert calls == []


def test_analyze_run_brief_fallback_without_asr(client, monkeypatch):
    monkeypatch.setattr('jobscope.asr.available', lambda: False)

    def fake_stream(config, system, user, **kw):
        assert '简介文案' in user and '语音逐字稿' not in user
        return '## 提问清单\n素材未提及具体问题', {}

    monkeypatch.setattr('jobscope.experience.stream_complete', fake_stream)
    record = create_records(client)['created'][0]
    response = client.post(f"/api/experiences/{record['id']}/analyze")
    join_run(client, response.json()['run_id'])
    experience = client.get(f"/api/experiences/{record['id']}").json()['experience']
    assert experience['status'] == 'done' and experience['mode'] == 'brief'
    assert experience['transcript'] == ''


def test_analyze_requires_analysis_binding(bare_client, monkeypatch):
    monkeypatch.setattr('jobscope.asr.available', lambda: True)
    record = create_records(bare_client)['created'][0]
    assert bare_client.post(f"/api/experiences/{record['id']}/analyze").status_code == 400


def test_analyze_conflict_single_active_run(client, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr('jobscope.asr.available', lambda: False)

    def gated_stream(config, system, user, **kw):
        gate.wait(timeout=5)
        return '内容', {}

    monkeypatch.setattr('jobscope.experience.stream_complete', gated_stream)
    record = create_records(client)['created'][0]
    first = client.post(f"/api/experiences/{record['id']}/analyze").json()
    assert client.post(f"/api/experiences/{record['id']}/analyze").status_code == 409
    gate.set()
    join_run(client, first['run_id'])


def test_analyze_cancel_discards_result(client, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr('jobscope.asr.available', lambda: False)

    def gated_stream(config, system, user, **kw):
        release.wait(timeout=5)
        return '完整分析', {}

    monkeypatch.setattr('jobscope.experience.stream_complete', gated_stream)
    record = create_records(client)['created'][0]
    run_id = client.post(f"/api/experiences/{record['id']}/analyze").json()['run_id']
    client.post(f'/api/experiences/runs/{run_id}/cancel')
    release.set()
    join_run(client, run_id)
    experience = client.get(f"/api/experiences/{record['id']}").json()['experience']
    assert experience['status'] == 'discovered'
    assert '取消' in experience['error']
    assert client.get(f"/api/experiences/{record['id']}").json()['active_run'] is None


def test_analyze_failure_marks_failed(client, monkeypatch):
    monkeypatch.setattr('jobscope.asr.available', lambda: True)
    monkeypatch.setattr('jobscope.douyin.fetch_video',
                        lambda aweme_id, out_path, data_dir=None:
                        dict(status='needs_verification', message='未收到视频详情。', path=''))
    record = create_records(client)['created'][0]
    run_id = client.post(f"/api/experiences/{record['id']}/analyze").json()['run_id']
    join_run(client, run_id)
    experience = client.get(f"/api/experiences/{record['id']}").json()['experience']
    assert experience['status'] == 'failed' and '视频详情' in experience['error']
    # 失败后可重试（状态回到处理中语义由 run 管理，这里只验证入口放行）
    monkeypatch.setattr('jobscope.asr.available', lambda: False)
    monkeypatch.setattr('jobscope.experience.stream_complete', lambda config, system, user, **kw: ('内容', {}))
    run_id = client.post(f"/api/experiences/{record['id']}/analyze").json()['run_id']
    join_run(client, run_id)
    assert client.get(f"/api/experiences/{record['id']}").json()['experience']['status'] == 'done'


def test_stale_sweep_rolls_back_processing_states(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBSCOPE_LLM_URL", "https://example.com/v1/chat/completions")
    monkeypatch.setenv("JOBSCOPE_LLM_MODEL", "test")
    app = create_app(tmp_path)
    repo = app.state.repo
    from jobscope.experience import new_experience
    stuck = repo.save_interview_experience(new_experience(CANDIDATE, 'k'))
    stuck['status'] = 'transcribing'
    repo.save_interview_experience(stuck)
    manager = ExperienceManager(repo)
    swept = repo.get_interview_experience(stuck['id'])
    assert swept['status'] == 'discovered' and '重启' in swept['error']
    assert manager.active_for_experience(stuck['id']) is None


# ---- 元信息 / 删除（含媒体）/ 分析中互斥 ----

def _make_media(repo, record, content=b'fake-mp4-bytes'):
    """造一个缓存视频文件并回填 media_path/media_bytes（模拟 keep_media 保留后的状态）。"""
    media = Path(repo.data_dir) / 'experiences_media' / f"{record['aweme_id']}.mp4"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(content)
    stored = repo.get_interview_experience(record['id'])
    stored['media_path'] = str(media.relative_to(repo.data_dir))
    stored['media_bytes'] = len(content)
    repo.save_interview_experience(stored)
    return media


def test_media_preview_and_delete(client):
    repo = client.app.state.repo
    record = create_records(client)['created'][0]
    media = _make_media(repo, record, b'preview-bytes')
    # 预览：文件在 → 200 且字节原样；文件不在 → 404
    response = client.get(f"/api/experiences/{record['id']}/media")
    assert response.status_code == 200 and response.content == b'preview-bytes'
    media.unlink()
    assert client.get(f"/api/experiences/{record['id']}/media").status_code == 404
    # 删缓存：文件与 media_path/media_bytes 一并清掉，记录保留
    _make_media(repo, record)
    data = client.delete(f"/api/experiences/{record['id']}/media")
    assert data.status_code == 200
    experience = data.json()['experience']
    assert experience['media_path'] == '' and experience['media_bytes'] == 0
    assert not media.exists()
    assert client.get(f"/api/experiences/{record['id']}").status_code == 200


def test_media_delete_blocked_while_transcribing(client):
    repo = client.app.state.repo
    record = create_records(client)['created'][0]
    media = _make_media(repo, record)
    stored = repo.get_interview_experience(record['id'])
    stored['status'] = 'transcribing'
    repo.save_interview_experience(stored)
    assert client.delete(f"/api/experiences/{record['id']}/media").status_code == 409
    assert client.delete('/api/experiences/media-cache').status_code == 409
    assert media.exists()
    # 清缓存只被处理中状态挡；恢复后可整批清
    stored['status'] = 'discovered'
    repo.save_interview_experience(stored)
    assert client.delete('/api/experiences/media-cache').status_code == 200


def test_media_cache_status_and_clear(client):
    repo = client.app.state.repo
    first = create_records(client)['created'][0]
    second = create_records(client, candidates=(CANDIDATE_B,))['created'][0]
    _make_media(repo, first, b'aaa')
    # 孤儿文件（记录已删/异常残留）也要进全局清空的管辖
    orphan = Path(repo.data_dir) / 'experiences_media' / '7700000000000000099.mp4'
    orphan.write_bytes(b'bb')
    status = client.get('/api/experiences/media-cache').json()
    assert status['count'] == 2 and status['bytes'] == 5  # aaa(3) + bb(2)
    result = client.delete('/api/experiences/media-cache')
    assert result.status_code == 200 and result.json()['cleared'] == 2
    assert not list((Path(repo.data_dir) / 'experiences_media').glob('*.mp4'))
    assert repo.get_interview_experience(first['id'])['media_path'] == ''
    assert repo.get_interview_experience(second['id'])['media_path'] == ''


def test_create_rejects_non_digit_aweme(client):
    body = dict(keyword='k', candidates=[dict(CANDIDATE, aweme_id='../../evil')])
    assert client.post('/api/experiences', json=body).status_code == 400


def test_patch_and_delete_experience(client, monkeypatch):
    record = create_records(client)['created'][0]
    patched = client.patch(f"/api/experiences/{record['id']}", json=dict(company='字节跳动', role='后端'))
    assert patched.status_code == 200
    assert patched.json()['experience']['company'] == '字节跳动'
    # 造一个媒体文件再删除：记录与文件一起清理
    media = Path(client.app.state.repo.data_dir) / 'experiences_media' / f"{record['aweme_id']}.mp4"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b'x')
    updated = client.app.state.repo.get_interview_experience(record['id'])
    updated['media_path'] = str(media.relative_to(client.app.state.repo.data_dir))
    client.app.state.repo.save_interview_experience(updated)
    assert client.delete(f"/api/experiences/{record['id']}").status_code == 200
    # 软删（批次 3 回收站）：媒体文件在彻底删除时才清理。
    assert media.exists()
    assert client.get(f"/api/experiences/{record['id']}").status_code == 404
    assert client.post(
        f"/api/recycle-bin/interview_experience/{record['id']}/purge"
    ).json() == {'ok': True}
    assert not media.exists()


def test_delete_blocked_while_running(client, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr('jobscope.asr.available', lambda: False)
    monkeypatch.setattr('jobscope.experience.stream_complete',
                        lambda config, system, user, **kw: (gate.wait(timeout=5), '')[1] or '内容')
    record = create_records(client)['created'][0]
    run_id = client.post(f"/api/experiences/{record['id']}/analyze").json()['run_id']
    assert client.delete(f"/api/experiences/{record['id']}").status_code == 409
    gate.set()
    join_run(client, run_id)


def test_list_filter_by_status(client):
    from jobscope import asr as asr_module
    create_records(client, candidates=(CANDIDATE,))
    create_records(client, candidates=(CANDIDATE_B,))
    listed = client.get('/api/experiences').json()
    assert listed['asr_installed'] is asr_module.available()
    assert len(listed['experiences']) == 2
    assert client.get('/api/experiences', params=dict(status='discovered')).json()['experiences']
    assert client.get('/api/experiences', params=dict(status='done')).json()['experiences'] == []


# ---- ASR 设置：状态 / 安装任务 / 模型下载任务 ----

def test_asr_status_endpoint(client):
    # ASR 是可选依赖：测试环境装没装 faster-whisper 都要过，跟随实际可用性断言。
    from jobscope import asr as asr_module
    status = client.get('/api/asr/status').json()
    assert status['installed'] is asr_module.available()
    assert status['configured_size'] == 'small'
    assert {item['key'] for item in status['sizes']} == {'tiny', 'base', 'small', 'medium'}
    assert 'asr' in status['model_dir'].replace('\\', '/')


def test_asr_install_task(client, monkeypatch):
    import jobscope.asr as asr_module
    holder = dict(installed=False)
    monkeypatch.setattr(asr_module, 'available', lambda: holder['installed'])

    def fake_pip(cmd, **kwargs):
        holder['installed'] = True
        return type('Proc', (), dict(returncode=0, stdout='Successfully installed faster-whisper', stderr=''))()

    import subprocess
    monkeypatch.setattr(subprocess, 'run', fake_pip)
    response = client.post('/api/asr/install')
    assert response.status_code == 200 and response.json()['task_id']
    task = wait_task(client, response.json()['task_id'])
    assert task['status'] == 'completed' and '安装完成' in task['message']
    # 已安装后再次调用：直接 already，不再起任务
    assert client.post('/api/asr/install').json()['already'] is True


def test_asr_install_failure(client, monkeypatch):
    import jobscope.asr as asr_module
    monkeypatch.setattr(asr_module, 'available', lambda: False)

    def fake_pip(cmd, **kwargs):
        return type('Proc', (), dict(returncode=1, stdout='', stderr='error: no network'))()

    import subprocess
    monkeypatch.setattr(subprocess, 'run', fake_pip)
    task_id = client.post('/api/asr/install').json()['task_id']
    task = wait_task(client, task_id)
    assert task['status'] == 'failed' and '手动' in task['message']


def test_asr_model_download_task(client, monkeypatch):
    monkeypatch.setattr('jobscope.asr.available', lambda: True)
    seen = []
    monkeypatch.setattr('jobscope.asr.download_model',
                        lambda size, progress=None: seen.append(size) or dict(size=size, model_dir='x'))
    response = client.post('/api/asr/models/small/download')
    task = wait_task(client, response.json()['task_id'])
    assert task['status'] == 'completed' and seen == ['small']
    assert client.post('/api/asr/models/large-v3/download').status_code == 422
    # 未装 ASR 时下载入口直接 400
    monkeypatch.setattr('jobscope.asr.available', lambda: False)
    assert client.post('/api/asr/models/small/download').status_code == 400


# ---- 反哺模拟面试：digest 组装与出题 payload 注入 ----

def test_experiences_digest_from(tmp_path):
    repo = Repository(tmp_path)
    from jobscope.experience import experiences_digest_from, new_experience
    hit = new_experience(CANDIDATE, '字节 面经')
    hit.update(company='字节跳动', role='后端', status='done',
               analysis=dict(markdown='## 提问清单\n- 高并发设计\n- 项目深挖', generated_at='2026-11-29'))
    repo.save_interview_experience(hit)
    digest = experiences_digest_from(repo, '字节跳动', '后端开发')
    assert '[面经]' in digest and '高并发设计' in digest and '求职日记' in digest
    assert experiences_digest_from(repo, '别的公司', '') == ''


def test_interview_material_injects_digest(client, monkeypatch):
    """面经反哺出题端到端：建场材料带 experiences 摘录，并随出题 payload 进模型调用。"""
    repo = client.app.state.repo
    from jobscope.experience import new_experience
    hit = new_experience(CANDIDATE, '字节 面经')
    hit.update(company='字节跳动', role='后端开发工程师', status='done',
               analysis=dict(markdown='## 提问清单\n- 高并发场景设计', generated_at='2026-11-29'))
    repo.save_interview_experience(hit)
    job = make_job(repo)
    captured = {}

    def fake_complete(config, system, user, **kwargs):
        captured['payload'] = json.loads(user)
        plan = dict(opening='你好，我是今天的面试官。', questions=[dict(
            topic='项目深挖', question='讲讲你最有代表性的项目？', focus='量化与个人动作',
            followups=['数据口径是什么？'], source='resume')])
        return json.dumps(plan, ensure_ascii=False), {}

    # build_question_plan 内延迟 import complete：patch 传输层才覆盖真实调用链
    monkeypatch.setattr('jobscope.model_transport.complete', fake_complete)
    response = client.post('/api/interview/sessions', json=dict(persona_id='product', job_id=job['id']))
    assert response.status_code == 200, response.text
    handle = client.app.state.interview_runs.get(response.json()['run_id'])
    if handle and handle.thread is not None:
        handle.thread.join(timeout=5)
    session = client.get(f"/api/interview/sessions/{response.json()['session_id']}").json()['session']
    assert '高并发场景设计' in session['material']['experiences']
    assert captured['payload']['experiences'] == session['material']['experiences']
