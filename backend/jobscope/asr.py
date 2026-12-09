"""本地语音识别（faster-whisper）：面经视频转写的可选引擎。

轻量化约定（2026-11-29）：faster-whisper 是可选依赖（backend/requirements-asr.txt，
或设置中心「系统」页签一键安装），不装不影响任何其他功能；模型首次转写/手动下载时
落到项目根 .models/asr/（用户定规：模型默认缓存到当前项目路径；模型是只读资产，
跨实例、跨测试共享，不随 data_dir 隔离，也不进 .data/）。档位在设置中心选择。

转写用 language='zh' + VAD 过滤；音频解码走 faster-whisper 自带的 PyAV，
不需要系统 ffmpeg。loading/下载在锁内串行——ASR 是 CPU 重活，本来就该排队。
"""
import importlib.util
import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

# 模型缓存目录：项目根 .models/asr/（.gitignore 已排除）。parents[2]=项目根。
MODEL_DIR = Path(__file__).resolve().parents[2] / '.models' / 'asr'

# 档位元数据：体积是 HF Systran/faster-whisper-* 的约数；不含 large（轻量化不提供）。
SIZES = {
    'tiny': dict(label='Tiny', size_mb=75, note='最快最省，中文准确率低'),
    'base': dict(label='Base', size_mb=145, note='轻量档，中文一般'),
    'small': dict(label='Small', size_mb=484, note='推荐档，中文效果与速度均衡'),
    'medium': dict(label='Medium', size_mb=1531, note='效果好，CPU 明显较慢'),
}
DEFAULT_SIZE = 'small'

_lock = threading.Lock()
_transcribe_lock = threading.Lock()
_models = {}


def available():
    """faster-whisper 是否已装（可选依赖探测，不触发导入成本）。"""
    return importlib.util.find_spec('faster_whisper') is not None


def _downloaded(size):
    """该档位模型是否已缓存（HF hub 目录布局：models--Systran--faster-whisper-<size>）。"""
    try:
        return any(p.name.startswith(f'models--Systran--faster-whisper-{size}') for p in MODEL_DIR.iterdir())
    except OSError:
        return False


def status(configured_size=None):
    """设置页面板的状态探测：可用性、缓存目录、各档位下载情况。"""
    size = configured_size if configured_size in SIZES else DEFAULT_SIZE
    return dict(installed=available(), model_dir=str(MODEL_DIR),
                default_size=DEFAULT_SIZE, configured_size=size,
                sizes=[dict(key=key, **meta, downloaded=_downloaded(key)) for key, meta in SIZES.items()])


def get_model(size=DEFAULT_SIZE):
    """加载（必要时下载）并缓存 WhisperModel 单例；同档位进程内复用。

    首次调用会在锁内完成模型下载（数百 MB~1.5GB，视档位），属于预期内的慢操作——
    调用方都已在后台线程；下载由 faster-whisper 自带逻辑完成，缓存目录见 MODEL_DIR。
    """
    if size not in SIZES:
        raise ValueError('未知的 ASR 模型档位')
    from faster_whisper import WhisperModel
    with _lock:
        model = _models.get(size)
        if model is None:
            MODEL_DIR.mkdir(parents=True, exist_ok=True)
            if _downloaded(size):
                try:
                    logger.info('加载本地缓存 ASR 模型 size=%s dir=%s', size, MODEL_DIR)
                    model = WhisperModel(size, device='cpu', compute_type='int8',
                                         download_root=str(MODEL_DIR), local_files_only=True)
                except (OSError, ValueError) as exc:
                    logger.warning('本地缓存 ASR 模型不完整，尝试在线补全 size=%s：%s', size, exc)
            if model is None:
                logger.info('加载 ASR 模型 size=%s dir=%s（首次会自动下载）', size, MODEL_DIR)
                model = WhisperModel(size, device='cpu', compute_type='int8', download_root=str(MODEL_DIR))
            _models[size] = model
        return model


def transcribe(path, size=DEFAULT_SIZE, *, on_segment=None, max_chars=None, max_segments=None):
    """音频/视频文件 → 中文转写。返回 (segments, text, duration_sec)。

    segments 是懒生成器，迭代即真正转写（CPU 密集，调用方须已在后台线程）；
    VAD 过滤静音段。单次有界调用，不支持中途打断（见 experience.py docstring）。
    用 _transcribe_lock 串行化推理，防止面经后台转写与模拟面试语音输入并发访问同一模型实例。

    2026-12-09 去等待 B3：
    - on_segment(item, total_chars)：逐段回调——913s 视频全程黑屏转写改为可见进度
      （调用方自行节流推送频率）。
    - max_chars / max_segments：达到任一上限即在生成器边界 break，尾部不再转写——
      调用方（experience）本来就会把超限段落整段扔掉，提前停省 25~30% CPU；
      保留的前缀与转完再截完全一致（同序同文），输出口径不变。
    """
    model = get_model(size)
    with _transcribe_lock:
        raw, info = model.transcribe(
            str(path),
            language='zh',
            vad_filter=True,
            initial_prompt='以下是普通话的求职面试对话，请使用简体中文。',
        )
        segments = []
        total = 0
        for seg in raw:
            text = (seg.text or '').strip()
            if not text:
                continue
            item = dict(start=round(float(seg.start), 2), end=round(float(seg.end), 2), text=text[:2000])
            segments.append(item)
            total += len(text)
            if on_segment:
                on_segment(item, total)
            if max_segments is not None and len(segments) >= max_segments:
                break
            if max_chars is not None and total >= max_chars:
                break
    full = ''.join(seg['text'] for seg in segments)
    return segments, full, round(float(info.duration or 0), 1)


def download_model(size=DEFAULT_SIZE, progress=None):
    """预取模型（设置页「下载模型」按钮）：get_model 的下载副作用即下载，完成后校验落盘。"""
    if progress:
        progress(dict(stage='downloading', size=size, size_mb=SIZES[size]['size_mb']))
    get_model(size)
    if progress:
        progress(dict(stage='downloaded', size=size, downloaded=_downloaded(size)))
    if not _downloaded(size):
        raise ValueError('模型下载完成校验失败：缓存目录未出现该档位')
    return dict(size=size, model_dir=str(MODEL_DIR))
