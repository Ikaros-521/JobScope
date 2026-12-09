"""面经：抖音面试经验视频 → 本地 ASR 转写 → LLM 分析，产出 markdown 面经。

与逐字稿复盘（transcript.py）互补：那边整理「自己的真实面试」，这边整理「别人的
真实面试」——自媒体面经视频被动采集进项目浏览器后，转写+分析成备考用的提问清单
与考察重点，并反哺模拟面试出题（experiences_digest_from 注入建场材料）。

单条编排 analyze_experience 是唯一路径（同步/后台共用，on_event=None 即同步模式）：
下载（有转写缓存则跳过）→ ASR（faster-whisper 可选依赖；未装走 brief 降级，
只喂标题+简介，报告明确口径）→ 流式 LLM 生成 markdown。取消合作式：LLM 流在
结束后按取消丢弃（stream_complete 不支持中途打断，一次生成有预算上限，不值得为
它做进程级打断）；ASR 是单次有界本地调用不可中途打断——面经视频普遍 <10 分钟，
CPU small 档约 1-2 分钟，阶段边界检查 should_stop 即可。
"""
import logging
import re
import threading
import uuid
from pathlib import Path

from . import asr, douyin
from .model_transport import output_budget, stream_complete
from .repository import now
from .semantic import RunCancelled
from .settings import SystemSettingsStore, get_purpose_config

logger = logging.getLogger(__name__)

ANALYZE_MAX_TOKENS = 16000
MAX_TRANSCRIPT_CHARS = 12000      # 喂模型的逐字稿上限（≈6k token）
MAX_ASR_SEGMENTS = 400            # 落库的 ASR 段落封顶
DIGEST_PER_ITEM_CHARS = 1200      # 注入模拟面试材料时单条面经摘录上限
DIGEST_TOTAL_CHARS = 4000         # 注入总量上限（与 gap_digest 同级）

MEDIA_DIRNAME = 'experiences_media'

# ASR 阶段串行闸：faster-whisper 单模型 CPU 推理，多条面经并行起 run 时在此排队。
_ASR_LOCK = threading.Lock()


def media_path(data_dir, aweme_id):
    """媒体缓存路径：<data_dir>/experiences_media/<aweme_id>.mp4（随 data_dir 隔离，测试安全）。"""
    return Path(data_dir) / MEDIA_DIRNAME / f'{aweme_id}.mp4'


def new_experience(candidate, keyword, job_id=''):
    """从搜索候选建面经记录（discovered 待分析）；company/role 留待用户补充或绑岗位回填。"""
    return dict(
        id='E-' + uuid.uuid4().hex,
        source='douyin',
        keyword=str(keyword or '')[:100],
        job_id=str(job_id or ''),
        company='', role='',
        aweme_id=candidate['aweme_id'],
        title=candidate.get('title', ''),
        desc=candidate.get('desc', ''),
        author=candidate.get('author', ''),
        url=candidate.get('url', ''),
        kind=str(candidate.get('kind') or '')[:20],   # video|note|''：图文帖直接走简介版
        duration_sec=int(candidate.get('duration_sec') or 0),
        digg_count=int(candidate.get('digg_count') or 0),
        status='discovered', error='',
        mode='',                       # full（ASR 逐字稿）| brief（仅简介）
        transcript='', asr_segments=[], asr_meta=None,
        analysis=None,                 # dict(markdown, generated_at, mode)
        media_path='',                 # 相对 data_dir；转写成功默认删除
        created_at=now(),
    )


# ---- 搜索候选 LLM 初筛：辅助标记，失败不挡路 ----

_FILTER_SYSTEM = '''你是面经素材筛选员。给你一组抖音搜索结果（编号 标题 | 作者 | 时长 | 点赞），请挑出最可能是「真实求职面试经验分享」的条目。
排除：课程/培训机构推销、岗位招聘广告、与面试经验无关的内容、纯段子。
只输出JSON：{"keep":[编号,...],"drop_reasons":{"编号":"一句话理由",...}}'''


def filter_candidates(config, candidates, *, should_stop=None):
    """LLM 按标题/简介初筛：给 candidates 原地打 recommended 标记。失败静默降级（初筛只是辅助）。

    config 由调用方显式传入（任务线程没有请求中间件的线程级配置，不能依赖 contextvar）。
    """
    if not candidates:
        return candidates, ''
    lines = '\n'.join(
        f"{index + 1}. {item.get('title', '')} | @{item.get('author', '')} | {item.get('duration_sec', 0)}s | 赞{item.get('digg_count', 0)}"
        for index, item in enumerate(candidates))
    keep, note = set(), ''
    try:
        from .interview import _parse_json
        from .model_transport import complete
        if should_stop is not None and should_stop():
            raise ValueError('已取消')
        content, _ = complete(config, _FILTER_SYSTEM, lines, temperature=.2,
                              max_tokens=output_budget(config, 2000), timeout=300)
        match = re.search(r'\{.*\}', content, re.DOTALL)
        raw = _parse_json(match.group(0) if match else content)
        for value in raw.get('keep') or []:
            try:
                index = int(value)
            except (TypeError, ValueError):
                continue
            if 1 <= index <= len(candidates):
                keep.add(index - 1)
    except Exception as exc:
        logger.warning('面经候选初筛失败（降级为全部未标注）：%s', exc)
        return candidates, '初筛未完成，已返回全部候选'
    for index, item in enumerate(candidates):
        item['recommended'] = index in keep
    marked = len(keep)
    note = f'初筛标记 {marked} 条最像真实面经' if marked else '初筛未找到明显像面经的条目，全部返回待人工判断'
    return candidates, note


# ---- 分析：下载 → ASR → 流式 LLM（单一路径，同步/后台共用） ----

_ANALYZE_SYSTEM = '''你是求职面试情报分析官。输入是一份面经素材：视频标题、简介，可能还有语音转写的逐字稿（ASR 转写可能有错别字，人名/术语按上下文校正）。请把它整理成一份供求职者备考的结构化面经。
要求：
1. 忠于素材：只整理素材里实际提到的信息，绝不虚构或脑补；素材没提到的分节写「素材未提及」。
2. 逐字稿是口语转写：把碎句合并成通顺表述，但保留原始信息（公司/岗位/轮次/问题原话/流程/结果），不添加素材之外的内容。
3. 自媒体内容可能夸大或过时：夸张、绝对化、与常识冲突的说法在「可信度提示」里点出。
4. 输出 markdown，固定分节：
## 公司与岗位概况
## 面试流程与轮次
## 提问清单
（尽量保留问题原话按轮次排列；素材没提具体问题就写「素材未提及具体问题」）
## 考察重点与风格
## 备考建议
## 可信度提示
直接输出 markdown 正文，不要额外说明。'''


def _material_block(record, job):
    """喂模型的素材：标题/简介 + 逐字稿（full 模式）+ JD 上下文（绑岗位时）。"""
    parts = [f'视频标题：{record.get("title", "")}',
             f'作者：{record.get("author", "")}（自媒体，内容为口述分享）']
    desc = ' '.join(str(record.get('desc') or '').split())
    if desc:
        parts.append(f'简介文案：{desc[:2000]}')
    transcript = ' '.join(str(record.get('transcript') or '').split())
    if transcript:
        parts.append(f'语音逐字稿（ASR 转写，可能有错别字）：\n{transcript[:MAX_TRANSCRIPT_CHARS]}')
    if job:
        jd = ' '.join(str(job.get('description') or '').split())[:2000]
        if jd:
            parts.append(f'参考 JD（求职者关注的岗位，分析时对照其要求）：{jd}')
    return '\n\n'.join(parts)


def analyze_experience(repo, record, *, on_event=None, should_stop=None):
    """单条面经的分析编排（唯一路径）。原地更新并落库 record，返回它。

    on_event(kind, data) 穿入进度与流式 delta（progress: downloading/transcribing/
    analyzing/completed + brief_note；delta: markdown 增量）；should_stop 在阶段边界
    检查，命中抛 RunCancelled（转写缓存已落库保留，重试跳过下载+ASR）。
    """

    def emit(kind, **data):
        if on_event:
            on_event(kind, data)

    settings = SystemSettingsStore(repo).effective()
    size = settings.get('asr_model') if settings.get('asr_model') in asr.SIZES else asr.DEFAULT_SIZE
    keep_media = bool(settings.get('experience_keep_media'))
    # 图文帖（kind=note）没有语音可转写，即使装了 ASR 也直接走简介版。
    is_note = record.get('kind') == 'note'
    asr_ready = record.get('transcript') or (asr.available() and not is_note)
    record['mode'] = 'full' if asr_ready else 'brief'

    if not record.get('transcript'):
        if not asr_ready:
            # brief 降级：轻量化承诺——不装 ASR 也能用，仅按标题+简介分析并明确口径。
            if is_note:
                emit('progress', stage='brief_note',
                     note='这是图文帖（无语音），仅按标题与文案分析')
            else:
                emit('progress', stage='brief_note',
                     note='未安装本地语音识别（ASR），仅按视频标题与简介分析；安装后在设置中心选择档位即可获得完整逐字稿分析')
        else:
            record['status'] = 'downloading'
            record['error'] = ''
            record = repo.save_interview_experience(record)
            emit('progress', stage='downloading')
            target = media_path(repo.data_dir, record['aweme_id'])
            outcome = douyin.fetch_video(record['aweme_id'], target, data_dir=repo.data_dir)
            if outcome.get('status') != 'completed':
                raise ValueError(outcome.get('message') or '视频下载失败')
            record['media_path'] = str(target.relative_to(repo.data_dir))
            try:
                record['media_bytes'] = target.stat().st_size
            except OSError:
                record['media_bytes'] = 0
            if should_stop is not None and should_stop():
                raise RunCancelled()
            record['status'] = 'transcribing'
            record = repo.save_interview_experience(record)
            emit('progress', stage='transcribing')
            # 逐段进度 + 达量即停（2026-12-09 B3）：转写期间每 10 段推一次进度，
            # 累计正文达到落库上限就不再转写尾部（尾部本来就会被截掉，省 25~30% CPU）；
            # 保留前缀与「转完再截」完全一致。
            seg_progress = dict(count=0)

            def on_asr_segment(_item, total_chars):
                seg_progress['count'] += 1
                if seg_progress['count'] % 10 == 0:
                    emit('progress', stage='transcribing',
                         segment_count=seg_progress['count'], chars=total_chars)

            with _ASR_LOCK:
                segments, text, duration = asr.transcribe(target, size, on_segment=on_asr_segment,
                                                          max_chars=MAX_TRANSCRIPT_CHARS,
                                                          max_segments=MAX_ASR_SEGMENTS)
            record['transcript'] = text.strip()[:MAX_TRANSCRIPT_CHARS]
            record['asr_segments'] = segments[:MAX_ASR_SEGMENTS]
            record['asr_meta'] = dict(model=size, duration_sec=duration,
                                      segment_count=len(record['asr_segments']))
            if not keep_media:
                try:
                    target.unlink(missing_ok=True)
                    record['media_path'] = ''
                    record['media_bytes'] = 0
                except OSError:
                    pass
            # 转写缓存落库：此后取消/失败重试都跳过下载+ASR。
            record = repo.save_interview_experience(record)
            emit('progress', stage='transcribed', segment_count=len(record['asr_segments']))

    if should_stop is not None and should_stop():
        raise RunCancelled()

    record['status'] = 'analyzing'
    record['error'] = ''
    record = repo.save_interview_experience(record)
    emit('progress', stage='analyzing')
    job = repo.job(record['job_id']) if record.get('job_id') else None
    config = get_purpose_config('analysis')
    content, _ = stream_complete(config, _ANALYZE_SYSTEM, _material_block(record, job),
                                 temperature=.3, max_tokens=output_budget(config, ANALYZE_MAX_TOKENS),
                                 timeout=600, on_delta=lambda text: emit('delta', text=text))
    # LLM 流不支持中途打断（见模块 docstring）：流结束后按取消丢弃结果，状态回滚。
    if should_stop is not None and should_stop():
        raise RunCancelled()
    markdown = (content or '').strip()
    if not markdown:
        raise ValueError('分析结果为空，请重试')
    record['analysis'] = dict(markdown=markdown, generated_at=now(), mode=record['mode'])
    record['status'] = 'done'
    record['error'] = ''
    record = repo.save_interview_experience(record)
    emit('progress', stage='completed')
    logger.info('面经分析完成 id=%s mode=%s 字数=%s', record['id'], record['mode'], len(markdown))
    return record


# ---- 反哺模拟面试：材料注入 digest ----

def experiences_digest_from(repo, company, job_title, *, limit=3):
    """同公司/同岗位的已完成面经 → 建场材料摘录（仿 company_brief_from 的取数口径）。"""
    records = repo.experiences_matching(company, job_title)
    parts = []
    for record in records[:limit]:
        markdown = ' '.join(str((record.get('analysis') or {}).get('markdown') or '').split())
        if not markdown:
            continue
        label = '·'.join(filter(None, [record.get('company') or record.get('keyword', ''), record.get('role', '')]))
        parts.append(f'[面经] {label}（抖音@{record.get("author", "")}《{record.get("title", "")}》）：{markdown[:DIGEST_PER_ITEM_CHARS]}')
    return '\n'.join(parts)[:DIGEST_TOTAL_CHARS]
