"""语音合成（TTS）：模拟面试提问朗读与语音模式。

默认接入 edge-tts（已纳入主 requirements.txt），同时保留引擎注册抽象，后续可平滑扩展
其他本地或远端 TTS 引擎。合成前清洗 Markdown 格式符号，避免朗读出星号/井号等标记。
"""
import importlib.util
import logging
import re

logger = logging.getLogger(__name__)

ENGINES = {
    'edge-tts': dict(
        label='Edge TTS（微软神经语音）',
        note='在线神经语音合成，中文自然度高，需联网使用',
    ),
}
DEFAULT_ENGINE = 'edge-tts'

EDGE_VOICES = [
    dict(id='zh-CN-XiaoxiaoNeural', label='晓晓（女声 · 温暖自然）', gender='female'),
    dict(id='zh-CN-YunxiNeural', label='云希（男声 · 沉稳专业）', gender='male'),
    dict(id='zh-CN-YunjianNeural', label='云健（男声 · 干练大气）', gender='male'),
    dict(id='zh-CN-XiaoyiNeural', label='晓伊（女声 · 亲切清晰）', gender='female'),
    dict(id='zh-CN-YunyangNeural', label='云扬（男声 · 干脆利落）', gender='male'),
    dict(id='zh-CN-XiaochenNeural', label='晓辰（女声 · 沉静理性）', gender='female'),
    dict(id='zh-CN-YunxiaNeural', label='云夏（男声 · 温和年轻）', gender='male'),
]
DEFAULT_VOICE = 'zh-CN-XiaoxiaoNeural'
DEFAULT_RATE = '+0%'
MAX_TEXT_CHARS = 4000

_VOICE_RE = re.compile(r'^[a-zA-Z0-9_-]{3,80}$')
_RATE_PCT_RE = re.compile(r'^([+-]?\d{1,3})%$')


def available(engine=DEFAULT_ENGINE):
    """探测指定 TTS 引擎依赖是否可用（不触发导入成本）。"""
    if engine == 'edge-tts':
        return importlib.util.find_spec('edge_tts') is not None
    return False


def normalize_rate(raw):
    """将语速规范化为 Edge TTS 格式（-30% ~ +50%，如 +0%、+15%、-10%）。"""
    if raw is None:
        return DEFAULT_RATE
    text = str(raw).strip()
    if not text:
        return DEFAULT_RATE
    match = _RATE_PCT_RE.match(text)
    if match:
        pct = max(-30, min(50, int(match.group(1))))
        return f'{pct:+d}%'
    try:
        factor = float(text)
    except ValueError:
        return DEFAULT_RATE
    # 兼容倍速写法（如 1.0 / 1.25 / 0.85）
    if 0.5 <= factor <= 2.0:
        pct = max(-30, min(50, round((factor - 1.0) * 100)))
        return f'{pct:+d}%'
    return DEFAULT_RATE


def normalize_voice(raw):
    """校验音色标识，非法或空值回落默认音色。"""
    text = str(raw or '').strip()
    if _VOICE_RE.match(text):
        return text
    return DEFAULT_VOICE


def clean_speech_text(text):
    """清洗 Markdown 标记为口语可读纯文本，保留数字、专有名词与标点停顿。"""
    cleaned = str(text or '')
    if not cleaned.strip():
        return ''
    # 围栏代码块仅去掉 ``` 语言标识壳，保留内容；行内反引号 unwrap
    cleaned = re.sub(r'```[a-zA-Z0-9_-]*\s*\n?', '', cleaned)
    cleaned = cleaned.replace('```', '')
    cleaned = re.sub(r'`([^`\n]+)`', r'\1', cleaned)
    # 图片与链接：保留可读文字，去掉 URL
    cleaned = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', cleaned)
    cleaned = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', cleaned)
    # 行首标题/引用/无序列表标记
    cleaned = re.sub(r'(?m)^\s{0,3}#{1,6}\s+', '', cleaned)
    cleaned = re.sub(r'(?m)^\s*>\s?', '', cleaned)
    cleaned = re.sub(r'(?m)^\s*[-*+]\s+', '', cleaned)
    # 行内强调（保留下划线标识符如 user_id）
    cleaned = re.sub(r'\*\*([^*\n]+)\*\*', r'\1', cleaned)
    cleaned = re.sub(r'__([^_\n]+)__', r'\1', cleaned)
    cleaned = re.sub(r'~~([^~\n]+)~~', r'\1', cleaned)
    cleaned = re.sub(r'(?<!\w)\*([^*\n]+)\*(?!\w)', r'\1', cleaned)
    cleaned = re.sub(r'\n{2,}', '\n', cleaned)
    cleaned = re.sub(r'[ \t]{2,}', ' ', cleaned)
    return cleaned.strip()[:MAX_TEXT_CHARS]


def status(configured=None):
    """设置页面板状态探测：已支持引擎、安装状态、预设音色与当前配置。"""
    cfg = configured or {}
    engine = cfg.get('tts_engine') if cfg.get('tts_engine') in ENGINES else DEFAULT_ENGINE
    voice = normalize_voice(cfg.get('tts_voice'))
    rate = normalize_rate(cfg.get('tts_rate'))
    return dict(
        installed=available(engine),
        default_engine=DEFAULT_ENGINE,
        configured_engine=engine,
        configured_voice=voice,
        configured_rate=rate,
        engines=[
            dict(
                key=key,
                **meta,
                installed=available(key),
                voices=EDGE_VOICES if key == 'edge-tts' else [],
            )
            for key, meta in ENGINES.items()
        ],
    )


async def _synthesize_edge(text, voice, rate):
    import edge_tts

    communicate = edge_tts.Communicate(text, voice, rate=rate)
    chunks = bytearray()
    async for chunk in communicate.stream():
        if chunk.get('type') == 'audio' and chunk.get('data'):
            chunks.extend(chunk['data'])
    if not chunks:
        raise ConnectionError('语音合成服务未返回音频数据，请稍后重试')
    return bytes(chunks)


async def synthesize(text, *, engine=DEFAULT_ENGINE, voice=DEFAULT_VOICE, rate=DEFAULT_RATE):
    """将文本合成为 MP3 音频字节流。"""
    if engine not in ENGINES:
        raise ValueError('未知的语音合成引擎')
    if not available(engine):
        raise ValueError(f'语音合成引擎 {engine} 尚未安装')
    cleaned = clean_speech_text(text)
    if not cleaned:
        raise ValueError('没有可朗读的文本内容')
    norm_voice = normalize_voice(voice)
    norm_rate = normalize_rate(rate)
    if engine == 'edge-tts':
        try:
            return await _synthesize_edge(cleaned, norm_voice, norm_rate)
        except ValueError:
            raise
        except ConnectionError:
            raise
        except Exception as exc:
            logger.warning('Edge TTS 合成失败：%s', exc)
            raise ConnectionError('语音合成连接失败，请检查网络或稍后重试') from None
    raise ValueError('未知的语音合成引擎')
