"""Workspace-local model configuration; public reads never expose credentials."""
import copy
import json
import os
import threading
import time
import uuid
from contextvars import ContextVar
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from . import secretbox
from .model_transport import OutputLimitError
from .repository import now

_active = ContextVar('jobscope_model_config', default=None)

# effective() 进程级缓存（2026-12-08 去等待）：中间件每个 /api 请求都组装一遍四 purpose
# 配置（三表读 + JSON + 密钥解密 ≈1-3ms 固定税），worker 线程的 use_config 也各来一遍。
# 按 (库文件路径, 库写版本) 失效——任何写事务换键（岗位写入也会换键，属于安全的过量失效，
# 只是少命中一次）；返回 deepcopy，防调用方原地修改污染缓存。
_EFFECTIVE_CACHE: dict = {}
_EFFECTIVE_LOCK = threading.Lock()


class ProviderInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: Literal['disabled', 'remote', 'local']
    channel: str = Field(default='custom', max_length=100)
    protocol: Literal['openai', 'anthropic'] = 'openai'
    url: str = Field(default='', max_length=2000)
    model: str = Field(default='', max_length=300)
    local_model: str = Field(default='', max_length=1000)
    key: str = Field(default='', max_length=4000)
    clear_key: bool = False
    # 上下文窗口大小只用于前端用量估算，不参与任何请求；留空按 128000 估算。
    context_tokens: int | None = Field(default=None, ge=4000, le=2_000_000)
    # 渠道级单次输出上限：连接测试要按它实测（见 _probe），超上限的上游 400 由 transport 钳制兜底。
    max_output_tokens: int | None = Field(default=None, ge=1000, le=262144)


class ModelSettingsInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    llm: ProviderInput | None = None
    embedding: ProviderInput | None = None


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: Literal['llm', 'embedding']
    config: ProviderInput
    channel_id: str | None = Field(default=None, max_length=100)


class AgentLimitsInput(BaseModel):
    """Agent 执行限额：只做类型校验，范围钳制在 SystemSettingsStore.save 里统一处理。"""
    model_config = ConfigDict(extra='forbid')
    max_model_calls: int = Field(ge=0, le=100000)
    max_tool_calls: int = Field(ge=0, le=100000)
    context_characters: int = Field(ge=0, le=10000000)
    max_seconds: int = Field(ge=0, le=100000)


class SystemSettingsInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    chat_display_mode: Literal['merged', 'sequential']
    show_reasoning: bool
    agent_limits: AgentLimitsInput
    # 扩展市场在线检索源：official 走官方接口，china 走国内镜像；缺省 official 兼容旧客户端。
    market_source: Literal['official', 'china'] = 'official'
    # 对话备用渠道（2026-11-25）：529 连续过载时 Agent 自动切换到的 llm_channels 渠道 id；
    # 空=不降级。渠道可后删——运行时解析失败只跳过降级，不拦截对话，所以保存时不做存在性硬校验。
    agent_fallback_channel: str = ''
    # 对话记忆（2026-11-25）：对话完成后自动提取跨会话用户事实/约束并在新会话召回注入；
    # 管理入口在「个人资料库」页的对话记忆分区（列表/启停/删除/清空）。
    chat_memory_enabled: bool = True
    # 上下文自动压缩（2026-12-05）：成功轮后可折叠历史超阈值即后台复用压缩 run；
    # 关闭后退回纯手动压缩。
    chat_auto_compress: bool = True
    # 每日自动备份（2026-12-05）：应用运行期间每 30 分钟检查一次，当天没备份过就落一份
    # （手动备份也算数）；RETENTION/PRE_RESTORE_RETENTION 自动裁剪。关闭退回纯手动。
    backup_auto_daily: bool = True
    # 数据裁剪（2026-12-05，口径经用户确认）：启动时删除超过 90 天的终态任务记录
    # （completed/backoff/skipped/partial），失败与待处理状态全保留；research_runs
    # 快照留最近 100 条。关闭后只增不减。
    auto_prune_enabled: bool = True
    # 标星即评估（2026-12-06 批次 2 D2）：新收藏的岗位自动后台起评估 run。
    # 仅完整 JD + 已绑定分析模型才触发，每日上限 20 份（analyze_runs.AUTO_ANALYZE_DAILY_CAP）。
    auto_analyze_on_star: bool = True
    # 标星即补齐求职参考（2026-12-11 易用性批次 4 杠杆 D）：新收藏 / 新标记已投递的岗位，
    # 后台自动为这家公司跑一遍一键完备（本地层先算，浏览器步骤排队）。受 predigest 的小时 / 日
    # 上限与去重闸约束。
    auto_research_on_star: bool = True
    # 面经 ASR（2026-11-29）：faster-whisper 档位与媒体保留。ASR 本体是可选依赖
    # （设置中心一键安装），档位只在转写时生效；媒体默认转写成功即删，轻量化。
    asr_model: Literal['tiny', 'base', 'small', 'medium'] = 'small'
    experience_keep_media: bool = False
    # 模拟面试 TTS（2026-12-01）：默认接入 edge-tts，保留引擎选择位以便后续扩展。
    tts_engine: Literal['edge-tts'] = 'edge-tts'
    tts_voice: str = Field(default='zh-CN-XiaoxiaoNeural', max_length=80)
    tts_rate: str = Field(default='+0%', max_length=16)


class QuotaInput(BaseModel):
    """订阅制渠道的配额限额：按套餐自填，配额浮窗据此与用量台账结算余量。"""
    model_config = ConfigDict(extra='forbid')
    unit: Literal['requests', 'tokens'] = 'requests'
    five_hour: int | None = Field(default=None, ge=1, le=10_000_000)
    weekly: int | None = Field(default=None, ge=1, le=100_000_000)


class LlmChannelInput(BaseModel):
    """一条可保存的对话渠道：密钥与连接信息的唯一事实源，功能绑定指向它。"""
    model_config = ConfigDict(extra='forbid')
    id: str | None = Field(default=None, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    channel: str = Field(default='custom', max_length=100)
    protocol: Literal['openai', 'anthropic'] = 'openai'
    url: str = Field(default='', max_length=2000)
    model: str = Field(default='', max_length=300)
    models: list[str] = Field(default_factory=list, max_length=200)
    embeddings: list[str] = Field(default_factory=list, max_length=200)
    key: str = Field(default='', max_length=4000)
    clear_key: bool = False
    context_tokens: int | None = Field(default=None, ge=4000, le=2_000_000)
    max_output_tokens: int | None = Field(default=None, ge=1000, le=262144)
    # 配额（2026-12-05）：5 小时 / 周度限额，留空的窗口不结算；单位是请求数或 token 数。
    quota: QuotaInput | None = None
    # 推理档位（2026-12-05）：档位键 → 并入请求体的参数片段（见 reasoning.py），深度校验在保存处。
    reasoning: dict[str, dict] | None = None
    reasoning_default: str = Field(default='', max_length=32)


def environment():
    def remote(prefix):
        url, model, key = (os.getenv('JOBSCOPE_' + prefix + part, '') for part in ('_URL', '_MODEL', '_KEY'))
        return dict(mode='remote' if url and model else 'disabled', channel='custom', protocol=os.getenv('JOBSCOPE_' + prefix + '_PROTOCOL', 'openai'), url=url, model=model, key=key, local_model='', source='environment' if any((url, model, key)) else 'default')
    result = dict(llm=remote('LLM'), embedding=remote('EMBEDDING'))
    local = os.getenv('JOBSCOPE_EMBEDDING_LOCAL_MODEL', '')
    if local:
        result['embedding'].update(mode='local', local_model=local, source='environment')
    # 抽取/分析未绑定时跟随对话默认；这里是线程级兜底（正式组装在 ModelSettings.effective）。
    result['extraction'] = dict(result['llm'])
    result['analysis'] = dict(result['llm'])
    return result


def get_model_config(target='llm'):
    return (_active.get() or environment())[target].copy()


def get_purpose_config(purpose='extraction'):
    return (_active.get() or environment())[purpose].copy()


def get_active_configs():
    """当前线程生效的四 purpose 全典（use_config 挂的即它；无则线程级 environment 兜底）。

    给「worker → 再开线程池」的链路用：contextvar 不跨线程，池子任务要重新 use_config
    必须挂这个全典——挂单 purpose 的 config 会让池内 get_purpose_config[purpose] KeyError。
    """
    return (_active.get() or environment()).copy()


def purpose_configured(purpose):
    return get_purpose_config(purpose)['mode'] == 'remote'


class use_config:
    """Bind model config for the current thread (background run workers have no request context)."""

    def __init__(self, config):
        self._config = config
        self._token = None

    def __enter__(self):
        self._token = _active.set(self._config)
        return self._config

    def __exit__(self, *exc_info):
        _active.reset(self._token)
        return False


class ModelSettings:
    def __init__(self, repo):
        self.repo = repo
        with repo.connection() as conn:
            # effective() 单连接读三表的前提：这里的建表口径与 ModelBindings/LlmChannelStore
            # 各自的构造器完全一致（IF NOT EXISTS 幂等），避免组装配置时逐 store 再开连接建表。
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS model_settings(target TEXT PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS model_bindings(purpose TEXT PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS llm_channels(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
            ''')

    def channel_payload(self, channel_id):
        return LlmChannelStore(self.repo).get(channel_id)

    def effective(self):
        """组装四个 purpose 的生效配置（进程级缓存，见模块头 _EFFECTIVE_CACHE）。

        失效键 = (库文件路径, 库写版本)：任何写事务都会换键重建，读路径全程命中。
        返回深拷贝——调用方（resolve_llm_config / worker 线程）拿到的永远是独立副本。"""
        cache_key = (str(self.repo.path), self.repo.data_version())
        path_key = str(self.repo.path)
        with _EFFECTIVE_LOCK:
            hit = _EFFECTIVE_CACHE.get(path_key)
        if hit is not None and hit[0] == cache_key:
            return copy.deepcopy(hit[1])
        result = self._build_effective()
        with _EFFECTIVE_LOCK:
            _EFFECTIVE_CACHE[path_key] = (cache_key, result)
        return copy.deepcopy(result)

    def _build_effective(self):
        """缓存未命中时的真实组装：单连接读齐 model_settings / model_bindings / llm_channels
        三表，替代逐 store 各开连接（外加两次构造器建表 DDL）的固定税。"""
        result = environment()
        with self.repo.connection() as conn:
            for row in conn.execute('SELECT target,payload FROM model_settings'):
                saved = json.loads(row[1])
                # 密钥静态加密（2026-12-05 审计）：加载边界解密（历史明文原样放行，惰性迁移）。
                if saved.get('key'):
                    saved['key'] = secretbox.reveal(saved['key'])
                result[row[0]].update(**dict(channel='custom', protocol='openai') | saved, source='saved')
            bindings = {row['purpose']: json.loads(row['payload'])
                        for row in conn.execute('SELECT purpose,payload FROM model_bindings')}
            channels = {}
            for row in conn.execute('SELECT id,payload FROM llm_channels'):
                payload = json.loads(row[1])
                if payload.get('key'):
                    payload['key'] = secretbox.reveal(payload['key'])
                channels[row[0]] = payload

        def resolve(purpose):
            binding = bindings.get(purpose)
            if not binding or binding.get('kind') in (None, 'inherit'):
                return None
            kind = binding.get('kind')
            if kind == 'disabled':
                return dict(mode='disabled', channel='custom', protocol='openai', url='', model='', key='', local_model='', source='binding')
            if kind == 'local':
                return dict(mode='local', channel='custom', protocol='openai', url='', model='', key='', local_model=binding.get('local_model', ''), source='binding')
            payload = channels.get(binding.get('channel_id', ''))
            if payload is None:
                return None  # 渠道已被删除：回落默认配置，绑定在功能页可见为“渠道已删除”
            protocol = payload.get('protocol', 'openai')
            if purpose == 'embedding' and protocol == 'anthropic':
                return None
            from .model_transport import endpoint
            url = payload['url']
            if purpose == 'embedding':
                url = endpoint(url, 'openai', 'embedding')
                protocol = 'openai'
            return dict(mode='remote', channel=payload.get('channel', 'custom'), protocol=protocol, url=url,
                        model=binding.get('model') or payload.get('model', ''), key=payload.get('key', ''),
                        local_model='', context_tokens=payload.get('context_tokens'),
                        max_output_tokens=payload.get('max_output_tokens'),
                        saved_channel_id=payload['id'], source='binding',
                        # 推理档位随渠道走；会话级选择由 RunManager.resolve_llm_config 叠在 reasoning_level 上。
                        reasoning=payload.get('reasoning') or {}, reasoning_default=payload.get('reasoning_default') or '',
                        reasoning_level='')

        agent = resolve('agent')
        if agent:
            result['llm'] = agent
        embedding = resolve('embedding')
        if embedding:
            result['embedding'] = embedding
        for purpose in ('extraction', 'analysis'):
            result[purpose] = resolve(purpose) or dict(result['llm'])
        return result

    @staticmethod
    def public(config):
        return {target: {**{k: v for k, v in value.items() if k != 'key'}, 'key_set': bool(value.get('key'))} for target, value in config.items()}

    def prepare(self, target, value, current, *, require_model=True):
        from .chat import validate_model_url
        from .channels import channel_by_id
        from .model_transport import endpoint
        data = value.model_dump(exclude={'clear_key'})
        data = {k: v.strip() if isinstance(v, str) else v for k, v in data.items()}
        if target == 'llm' and data['mode'] == 'local':
            raise ValueError('对话模型请使用远端或本机 HTTP 兼容接口')
        old = current[target]
        channel = channel_by_id(data['channel'])
        if 'protocol' not in value.model_fields_set:
            data['protocol'] = channel['protocol']
        if target == 'embedding' and (data['protocol'] == 'anthropic' or channel['embeddings'] is None) and data['mode'] == 'remote':
            raise ValueError('该渠道或协议不支持 Embeddings，请选择支持向量模型的渠道')
        if data['mode'] == 'remote':
            data['url'] = data['url'] or channel['url']
            if data['url']:
                data['url'] = endpoint(data['url'], data['protocol'], target)
        # Disabled/local payloads need not repeat inactive fields. Preserve their
        # binding rather than moving an existing credential to another URL.
        if data['mode'] != 'remote':
            data['url'] = data['url'] or old.get('url', '')
            data['model'] = data['model'] or old.get('model', '')
            data['local_model'] = data['local_model'] or old.get('local_model', '')
            for field in ('channel', 'protocol'):
                if field not in value.model_fields_set:
                    data[field] = old.get(field, data[field])
        if not data['key'] and not value.clear_key:
            previous_url = endpoint(old['url'], old.get('protocol', 'openai'), target) if old.get('url') else ''
            current_url = endpoint(data['url'], data['protocol'], target) if data['url'] else ''
            if old.get('key') and (current_url != previous_url or data['protocol'] != old.get('protocol', 'openai')):
                raise ValueError('更换服务地址时请重新填写密钥，或勾选清除密钥')
            data['key'] = old.get('key', '')
        if data['mode'] == 'remote':
            if not data['url'] or (require_model and not data['model']):
                raise ValueError('请选择渠道或填写接口地址，并选择或输入模型 ID')
            validate_model_url(data['url'])
        if data['mode'] == 'local' and not data['local_model']:
            raise ValueError('请填写已缓存的本地模型名称或路径')
        return data

    def save(self, data):
        with self.repo.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = self.effective()
            updates = {target: self.prepare(target, value, current) for target, value in [('llm', data.llm), ('embedding', data.embedding)] if value is not None}
            for target, value in updates.items():
                payload = {**value, 'key': secretbox.protect(value.get('key', ''))}
                conn.execute('INSERT OR REPLACE INTO model_settings VALUES (?,?)', (target, json.dumps(payload, ensure_ascii=False)))
        return self.public(self.effective())

    def connection_config(self, target, value, channel_id=None, *, require_model=True):
        current = self.effective()
        if channel_id:
            channel = LlmChannelStore(self.repo).get(channel_id)
            if target == 'embedding':
                # 已保存渠道的向量测试：渠道是地址与密钥的事实源，向量端点固定走 OpenAI 兼容协议；
                # 预设目录里部分渠道 embeddings=None，这里以渠道自己登记的向量模型为准，改挂 custom 绕开预设门禁。
                if channel.get('protocol') == 'anthropic':
                    raise ValueError('Anthropic 协议渠道不提供向量模型，请选择其他渠道')
                from .model_transport import endpoint
                current['embedding'] = dict(mode='remote', channel='custom', protocol='openai',
                                            url=endpoint(channel['url'], 'openai', 'embedding'),
                                            model='', key=channel.get('key', ''), local_model='', source='saved-channel')
                value = value.model_copy(update=dict(channel='custom', protocol='openai'))
            else:
                current['llm'] = channel
        return self.prepare(target, value, current, require_model=require_model)

    @staticmethod
    def _probe_failure_message(exc):
        if isinstance(exc, OutputLimitError):
            return '服务已连接，模型已响应，但测试输出额度耗尽，尚未生成最终答案。不是地址或密钥错误；可换用非推理模型后重试。配置未被本次测试修改。'
        if isinstance(exc, httpx.TimeoutException):
            return '推理请求超时，尚未验证最终回答。模型列表与推理接口耗时不同，请稍后重试或检查渠道的推理服务。配置未被本次测试修改。'
        return '连接测试失败，请检查接口地址、模型、密钥或本地模型缓存。配置未被本次测试修改。'

    def _probe(self, target, config):
        """一次连接探测：embedding 返回向量维度，llm 只要求有效回答；失败抛原始异常。"""
        from .model_transport import complete, output_budget
        if target == 'embedding':
            from .research.providers import EmbeddingProvider
            vectors = EmbeddingProvider(config=config).embed(['连接测试'])
            if not vectors or not len(vectors[0]):
                raise ValueError('向量服务未返回有效向量')
            return len(vectors[0])
        # 按渠道登记的输出上限实测（max_tokens 只是上限不费 token）：固定 1024 会把
        # 「渠道上限 > 模型真实上限」这类冲突瞒到复盘/出题真跑时才炸（2026-11-21 复盘 400）。
        complete(config, '', '请只回复 OK。这是连接测试。', max_tokens=output_budget(config, 1024), timeout=60)
        return None

    def _probe_timed(self, target, config, record=None):
        """带计时探测；record(ok, duration_ms) 在成败两种情况下都会被调用一次，随后异常统一映射为 ConnectionError。"""
        start = time.perf_counter()
        try:
            dimensions = self._probe(target, config)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, OSError) as exc:
            # OutputLimitError 是 ValueError 子类，靠 isinstance 区分「连通但输出耗尽」。
            if record:
                record(False, round((time.perf_counter() - start) * 1000))
            raise ConnectionError(self._probe_failure_message(exc)) from None
        duration_ms = round((time.perf_counter() - start) * 1000)
        if record:
            record(True, duration_ms)
        return dimensions, duration_ms

    def _record_channel_test(self, channel_id, target, data, ok, duration_ms):
        """把测试结果并入渠道 last_test（成败都记），仅当测试的就是已保存的地址与协议时写入，
        避免把编辑中未保存的草稿地址记到渠道头上。"""
        from .model_transport import endpoint
        try:
            channel = LlmChannelStore(self.repo).get(channel_id)
        except ValueError:
            return
        if data.get('protocol', 'openai') != channel.get('protocol', 'openai'):
            return
        expected = channel.get('url', '') if target == 'llm' else endpoint(channel.get('url', ''), 'openai', 'embedding')
        if data.get('url') != expected:
            return
        LlmChannelStore(self.repo).record_test(channel_id, dict(
            target=target, model=data.get('model', ''), ok=ok, duration_ms=duration_ms, at=now()))

    def _apply_learned_cap(self, channel_id, config, target):
        """complete() 触上游 max_tokens 上限后记下的实测值回写渠道：配置即自检，
        用户不用去服务商文档查输出上限（2026-11-21 复盘 400：手填 256000 > 真实 131072）。"""
        from .model_transport import learned_cap
        if target != 'llm' or not channel_id:
            return None
        cap = learned_cap(config)
        if not cap:
            return None
        store = LlmChannelStore(self.repo)
        try:
            channel = store.get(channel_id)
        except ValueError:
            return None
        # 上限是按「这条渠道的地址+协议」实测的：编辑中换了地址的草稿不回写。
        if channel.get('url') != config.get('url') or channel.get('protocol', 'openai') != config.get('protocol', 'openai'):
            return None
        current = channel.get('max_output_tokens')
        clamped = min(int(current), cap) if current else cap
        if current == clamped:
            return None
        channel['max_output_tokens'] = clamped
        with self.repo.connection() as conn:
            conn.execute('INSERT OR REPLACE INTO llm_channels VALUES (?,?)', (channel_id, json.dumps(channel, ensure_ascii=False)))
        return clamped

    def test(self, target, value, channel_id=None):
        data = self.connection_config(target, value, channel_id)
        if data['mode'] == 'disabled':
            raise ValueError('请先选择一个模型连接方式')
        if target == 'llm' and channel_id:
            try:
                stored = LlmChannelStore(self.repo).get(channel_id)
            except ValueError:
                stored = None
            if stored and stored.get('url') == data.get('url'):
                # 测的就是这条渠道已保存的地址。渠道身份带进调用配置：台账才会把这次测试归到它头上
                # （配额浮窗按渠道结算；此前连接测试在台账里是无渠道的行，烧的额度算不到任何渠道）。
                data['saved_channel_id'] = channel_id
                # 渠道详情页的直测不带输出上限：补上渠道登记值，测试才按真实预算触发上限钳制。
                if data.get('max_output_tokens') is None:
                    data['max_output_tokens'] = stored.get('max_output_tokens')
        dimensions, duration_ms = self._probe_timed(
            target, data,
            None if not channel_id else lambda ok, ms: self._record_channel_test(channel_id, target, data, ok, ms))
        adjusted = self._apply_learned_cap(channel_id, data, target)
        return dict(ok=True, dimensions=dimensions, duration_ms=duration_ms,
                    message='连接成功；仅验证服务与响应格式，未评估回答质量',
                    adjusted_max_output=adjusted)

    def test_purpose(self, purpose):
        """按「功能与模型」当前生效配置实测：embedding 走向量端点，其余走对话补全。"""
        from .bindings import PURPOSES
        if purpose not in PURPOSES:
            raise ValueError('未知的模型用途')
        # effective() 的键是 llm/embedding/extraction/analysis：agent 与抽取/分析都是对话补全。
        row = self.effective().get('embedding' if purpose == 'embedding' else 'llm') or {}
        if row.get('mode') != 'remote':
            raise ValueError('该功能未配置远端模型，请先绑定渠道与模型')
        target = 'embedding' if purpose == 'embedding' else 'llm'
        channel_id = row.get('saved_channel_id')
        dimensions, duration_ms = self._probe_timed(
            target, row,
            None if not channel_id else lambda ok, ms: LlmChannelStore(self.repo).record_test(
                channel_id, dict(target=target, model=row.get('model', ''), ok=ok, duration_ms=ms, at=now())))
        adjusted = self._apply_learned_cap(channel_id, row, target)
        return dict(ok=True, dimensions=dimensions, duration_ms=duration_ms,
                    message='连接成功；已按该功能当前生效的渠道与模型实测',
                    adjusted_max_output=adjusted)

    def discover(self, target, value, channel_id=None):
        from .model_transport import endpoint, headers
        data = self.connection_config(target, value, channel_id, require_model=False)
        if data['mode'] != 'remote':
            raise ValueError('在线模型列表需要 API 连接')
        models = set()
        meta = {}
        # Anthropic lists are paginated. Bound both pages and total entries.
        url = endpoint(data['url'], data['protocol'], 'models')
        try:
            with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
                after = None
                for _ in range(5):
                    kwargs = dict(headers=headers(data))
                    if data['protocol'] == 'anthropic':
                        kwargs['params'] = dict(limit=100, **({'after_id': after} if after else {}))
                    response = client.get(url, **kwargs)
                    response.raise_for_status()
                    if len(response.content) > 2000000:
                        raise ValueError()
                    result = response.json()
                    rows = result['data']
                    if not isinstance(rows, list):
                        raise ValueError()
                    for row in rows[:1000]:
                        name = row.get('id') if isinstance(row, dict) else None
                        if isinstance(name, str) and name.strip() and len(name) <= 300:
                            name = name.strip()
                            models.add(name)
                            # OpenAI 兼容网关常在 /models 里带每模型能力元数据：抓回来供前端回填
                            # 输出上限/上下文，用户不用去服务商文档查（2026-11-21 复盘 400 的教训）。
                            info = {}
                            for key, raw, bound in (('max_output_tokens', row.get('max_output_tokens'), (256, 2_000_000)),
                                                    ('context_tokens', row.get('context_length', row.get('context_window')), (1000, 20_000_000))):
                                try:
                                    count = int(raw)
                                except (TypeError, ValueError):
                                    continue
                                if bound[0] <= count <= bound[1]:
                                    info[key] = count
                            if info:
                                meta.setdefault(name, {}).update(info)
                    if data['protocol'] != 'anthropic' or not result.get('has_more'):
                        break
                    next_id = result.get('last_id')
                    if not isinstance(next_id, str) or not next_id or next_id == after:
                        break
                    after = next_id
            return dict(models=sorted(models)[:1000], meta=meta, source='live', message='账户返回的模型列表；具体调用权限请通过测试确认')
        except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError):
            raise ConnectionError('获取模型失败，请检查渠道地址、密钥和账户权限。该渠道也可能不提供模型列表；可搜索预设或手动输入模型 ID 后测试。') from None


class LlmChannelStore:
    """已保存的渠道清单：每条渠道自带连接信息、密钥与模型列表；功能绑定指向它。"""

    def __init__(self, repo):
        self.repo = repo
        with repo.connection() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS llm_channels(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')

    def list(self):
        with self.repo.connection() as conn:
            rows = conn.execute('SELECT payload FROM llm_channels').fetchall()
        channels = [json.loads(row[0]) for row in rows]
        for item in channels:
            # 密钥静态加密（2026-12-05 审计）：加载边界解密，业务层与 UI 逻辑不变
            # （public() 本就不回 key）。
            if item.get('key'):
                item['key'] = secretbox.reveal(item['key'])
        channels.sort(key=lambda item: (item.get('created_at', ''), item.get('id', '')))
        return channels

    @staticmethod
    def public(channels):
        return [{**{k: v for k, v in item.items() if k != 'key'}, 'key_set': bool(item.get('key'))} for item in channels]

    def get(self, channel_id):
        with self.repo.connection() as conn:
            row = conn.execute('SELECT payload FROM llm_channels WHERE id=?', (channel_id,)).fetchone()
        if row is None:
            raise ValueError('渠道不存在或已删除')
        payload = json.loads(row[0])
        if payload.get('key'):
            payload['key'] = secretbox.reveal(payload['key'])
        return payload

    def save(self, data):
        from .chat import validate_model_url
        from .channels import channel_by_id
        from .model_transport import endpoint
        stored = {item['id']: item for item in self.list()}
        channel_id = data.id or 'LC-' + uuid.uuid4().hex[:12]
        old = stored.get(channel_id, {})
        if not data.id:
            # 同名视为同一条渠道：再保存一次是编辑而非无限增长。
            for item in stored.values():
                if item.get('name') == data.name.strip():
                    channel_id, old = item['id'], item
                    break
        channel = channel_by_id(data.channel)
        url = (data.url or '').strip() or channel['url']
        if not url:
            raise ValueError('请填写该渠道的服务地址')
        url = endpoint(url, data.protocol, 'llm')
        validate_model_url(url)
        # 与全局设置同一套凭证规则：换了地址或协议就必须重填密钥，不能把旧密钥发给新主机。
        if old and not data.clear_key and not data.key.strip() and old.get('key'):
            if url != old.get('url') or data.protocol != old.get('protocol'):
                raise ValueError('更换服务地址或协议时请重新填写密钥，或勾选清除密钥')
        models = [m.strip()[:300] for m in data.models if isinstance(m, str) and m.strip()][:200]
        if not models:
            # 渠道预设与上次保存的列表都比空列表有用，避免保存后下拉里没有可选模型。
            models = old.get('models') or list(channel.get('models') or [])[:200]
        embeddings = [m.strip()[:300] for m in data.embeddings if isinstance(m, str) and m.strip()][:200]
        if not embeddings:
            embeddings = old.get('embeddings') or list(channel.get('embeddings') or [])[:200]
        payload = dict(id=channel_id, name=data.name.strip()[:100], channel=data.channel, protocol=data.protocol,
                       url=url, model=data.model.strip()[:300], models=models, embeddings=embeddings,
                       context_tokens=data.context_tokens, max_output_tokens=data.max_output_tokens,
                       created_at=old.get('created_at') or now(), updated_at=now())
        if data.clear_key:
            payload['key'] = ''
        elif data.key.strip():
            payload['key'] = secretbox.protect(data.key.strip())
        else:
            payload['key'] = secretbox.protect(old.get('key', ''))
        from .reasoning import default_level, validate_mapping
        # 推理档位：请求里带了该字段就按请求走（None=清掉），没带（老客户端）保留原值。
        reasoning = validate_mapping(data.reasoning if 'reasoning' in data.model_fields_set else old.get('reasoning'))
        preferred = (data.reasoning_default if 'reasoning_default' in data.model_fields_set else old.get('reasoning_default')) or ''
        quota = data.quota.model_dump() if data.quota is not None else (old.get('quota') if 'quota' not in data.model_fields_set else None)
        payload.update(reasoning=reasoning, reasoning_default=default_level(reasoning, preferred.strip()),
                       quota=quota or None)
        with self.repo.connection() as conn:
            conn.execute('INSERT OR REPLACE INTO llm_channels VALUES (?,?)', (channel_id, json.dumps(payload, ensure_ascii=False)))
        # 返回给调用方（端点→前端）前还原为入参形态：明文 key 从不回传前端，端点侧
        # 会转 public；这里 protect 后再 reveal 保证幂等语义对调用方透明。
        payload['key'] = secretbox.reveal(payload['key'])
        return payload

    def delete(self, channel_id):
        with self.repo.connection() as conn:
            cursor = conn.execute('DELETE FROM llm_channels WHERE id=?', (channel_id,))
            if cursor.rowcount == 0:
                raise ValueError('渠道不存在或已删除')

    def record_test(self, channel_id, record):
        """把最近一次连接测试结果（含失败）并入渠道 payload；渠道页与状态条据此持久展示，不再依赖前端会话内存。"""
        payload = self.get(channel_id)
        payload['last_test'] = dict(target=record['target'], model=str(record.get('model', ''))[:300],
                                    ok=bool(record['ok']), duration_ms=int(record['duration_ms']), at=record['at'])
        key = payload.get('key')
        with self.repo.connection() as conn:
            conn.execute('INSERT OR REPLACE INTO llm_channels VALUES (?,?)',
                         (channel_id, json.dumps({**payload, 'key': secretbox.protect(key)}, ensure_ascii=False)))
        return payload['last_test']

    def activate(self, channel_id, bindings):
        """设为对话默认：写一条指向渠道的绑定，不复制密钥——渠道是唯一事实源。"""
        payload = self.get(channel_id)
        if not payload.get('model'):
            raise ValueError('该渠道还没有默认模型，请先在渠道里填写默认模型')
        return bindings.save('agent', dict(kind='channel', channel_id=channel_id, model=payload.get('model')))


# Agent 执行限额默认值：general_agent 的模块常量从这里取，保证设置页与代码同一份事实。
AGENT_LIMIT_DEFAULTS = dict(max_model_calls=60, max_tool_calls=50, context_characters=160000, max_seconds=900)


class SystemSettingsStore:
    """系统级参数（聊天显示模式、思维链显隐、Agent 执行限额、市场检索源）：默认值合并，保存时钳制范围。"""

    DISPLAY_MODES = ('merged', 'sequential')
    # 误填 0 会直接废掉 Agent，天文数字会撑爆上下文/时限，保存时一律钳回该范围。
    LIMIT_RANGES = dict(max_model_calls=(1, 200), max_tool_calls=(1, 300),
                        context_characters=(10000, 1000000), max_seconds=(60, 7200))

    def __init__(self, repo):
        self.repo = repo
        with repo.connection() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS system_settings(key TEXT PRIMARY KEY,payload TEXT NOT NULL)')

    @staticmethod
    def _sanitize_limits(value):
        limits = dict(AGENT_LIMIT_DEFAULTS)
        for key, (low, high) in SystemSettingsStore.LIMIT_RANGES.items():
            try:
                limits[key] = min(high, max(low, int(value.get(key, limits[key]))))
            except (TypeError, ValueError):
                continue
        return limits

    def effective(self):
        result = dict(chat_display_mode='merged', show_reasoning=True, agent_limits=dict(AGENT_LIMIT_DEFAULTS),
                      market_source='official', agent_fallback_channel='', chat_memory_enabled=True,
                      chat_auto_compress=True, backup_auto_daily=True, auto_prune_enabled=True,
                      auto_analyze_on_star=True,
                      auto_research_on_star=True,
                      asr_model='small', experience_keep_media=False,
                      tts_engine='edge-tts', tts_voice='zh-CN-XiaoxiaoNeural', tts_rate='+0%')
        with self.repo.connection() as conn:
            for row in conn.execute('SELECT key,payload FROM system_settings'):
                saved = json.loads(row[1])
                if row[0] == 'agent_limits':
                    result['agent_limits'].update(self._sanitize_limits(saved))
                elif row[0] in result:
                    result[row[0]] = saved
        return result

    def save(self, data):
        from . import tts
        if data.chat_display_mode not in self.DISPLAY_MODES:
            raise ValueError('未知的聊天显示模式')
        limits = self._sanitize_limits(data.agent_limits.model_dump())
        fallback_channel = str(data.agent_fallback_channel or '').strip()[:200]
        tts_voice = tts.normalize_voice(data.tts_voice)
        tts_rate = tts.normalize_rate(data.tts_rate)
        with self.repo.connection() as conn:
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('chat_display_mode', json.dumps(data.chat_display_mode)))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('show_reasoning', json.dumps(bool(data.show_reasoning))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('agent_limits', json.dumps(limits, ensure_ascii=False)))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('market_source', json.dumps(data.market_source)))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('agent_fallback_channel', json.dumps(fallback_channel)))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('chat_memory_enabled', json.dumps(bool(data.chat_memory_enabled))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('chat_auto_compress', json.dumps(bool(data.chat_auto_compress))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('backup_auto_daily', json.dumps(bool(data.backup_auto_daily))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('auto_prune_enabled', json.dumps(bool(data.auto_prune_enabled))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('auto_analyze_on_star', json.dumps(bool(data.auto_analyze_on_star))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('auto_research_on_star', json.dumps(bool(data.auto_research_on_star))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('asr_model', json.dumps(data.asr_model)))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('experience_keep_media', json.dumps(bool(data.experience_keep_media))))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('tts_engine', json.dumps(data.tts_engine)))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('tts_voice', json.dumps(tts_voice)))
            conn.execute('INSERT OR REPLACE INTO system_settings VALUES (?,?)',
                         ('tts_rate', json.dumps(tts_rate)))
        return self.effective()
