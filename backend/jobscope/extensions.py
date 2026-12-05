"""Workspace extensions: explicit MCP connections and instruction-only skills."""
import asyncio
import hashlib
import io
import json
import os
import re
import logging
import threading
import time
import uuid
import zipfile
from datetime import timedelta
from urllib.parse import urlsplit

import anyio
import httpx
import yaml
from jsonschema import Draft202012Validator
from referencing import Registry
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

logger = logging.getLogger(__name__)


def _endpoint_hint(config):
    """日志用的连接标识：传输方式 + 主机名/命令名。token/headers/args 永不进日志。"""
    if config.get('transport') == 'stdio':
        return 'stdio:' + str(config.get('command', ''))
    return f"{config.get('transport')}:{urlsplit(str(config.get('url', ''))).hostname}"

from .chat import validate_model_url

SCRIPT_SUFFIXES = {'.py', '.sh', '.bash', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.ps1', '.bat', '.cmd', '.vbs', '.exe', '.dll', '.bin', '.so', '.dylib'}
RESOURCE_MAX_FILES = 20
RESOURCE_MAX_EACH = 60000
RESOURCE_MAX_TOTAL = 240000
ARCHIVE_MAX_BYTES = 2 * 1024 * 1024
ARCHIVE_MAX_ENTRIES = 60
ARCHIVE_MAX_ENTRY_BYTES = 8 * 1024 * 1024  # 单条目解压上限：压缩包本身 2MB，条目解压也不许超过此值
HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def normalize_skill_path(path):
    """Canonical slash path inside the skill folder; raises on traversal."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError('资源路径为空')
    clean = path.strip().replace('\\', '/')
    if clean.startswith('/') or clean.endswith('/'):
        raise ValueError(f'资源路径 {clean[:80]} 不能以斜杠开头或结尾')
    parts = clean.split('/')
    if any(part in {'', '.', '..'} for part in parts):
        raise ValueError(f'资源路径 {clean[:80]} 不允许空段、. 或 ..')
    if len(parts) > 5:
        raise ValueError(f'资源路径 {clean[:80]} 层级过深（最多 5 层）')
    if any(len(part) > 120 for part in parts):
        raise ValueError(f'资源路径 {clean[:80]} 段名过长')
    return clean


def parse_skill_markdown(content):
    """Shared SKILL.md parser: YAML frontmatter then body."""
    if not content.startswith('---\n') and not content.startswith('---\r\n'):
        raise ValueError('SKILL.md 须包含 YAML 元信息 name 和 description')
    parts = re.split(r'^---\s*$', content, maxsplit=2, flags=re.M)
    try:
        meta = yaml.safe_load(parts[1])
    except (yaml.YAMLError, RecursionError, IndexError):
        raise ValueError('Skill 元信息格式无效') from None
    if len(parts) < 3 or not isinstance(meta, dict) or not isinstance(meta.get('name'), str) or not isinstance(meta.get('description'), str):
        raise ValueError('SKILL.md 须包含字符串 name 和 description')
    name, description = meta['name'].strip(), meta['description'].strip()
    if not name or len(name) > 80 or not description or len(description) > 1000 or not parts[2].strip():
        raise ValueError('Skill 名称、描述或正文为空或过长')
    optional = {}
    if isinstance(meta.get('category'), str) and meta['category'].strip():
        optional['category'] = meta['category'].strip()[:20]
    if isinstance(meta.get('author'), str) and meta['author'].strip():
        optional['author'] = meta['author'].strip()[:60]
    keywords = meta.get('keywords')
    if isinstance(keywords, list) and keywords:
        words = [str(word).strip()[:20] for word in keywords if str(word).strip()][:8]
        if words:
            optional['keywords'] = words
    if isinstance(meta.get('icon'), str) and meta['icon'].strip():
        optional['icon'] = meta['icon'].strip()[:4]
    return name, description, parts[2].strip(), optional


def skill_entry(name, description, content, optional=None, resources=None, scripts=None):
    skill_id = 'S-' + hashlib.sha256(name.encode()).hexdigest()[:16]
    return dict(id=skill_id, name=name, description=description, content=content, enabled=True,
                resources=list(resources or []), scripts=list(scripts or []), **(optional or {}))


def public_skill(item):
    """Skills never expose raw resource text over the management API."""
    return {k: v for k, v in item.items() if k != 'content' and k != 'resources'} | {
        'resources': [dict(path=r['path'], characters=len(r.get('text', ''))) for r in item.get('resources', [])]}


def tool_alias(server_id, name):
    return 'mcp_' + hashlib.sha256((server_id + ':' + name).encode()).hexdigest()[:24]


def _protect_server_secrets(item):
    """agent_mcp 落库边界：token/env/headers 值转密文（幂等，见 secretbox）。"""
    from . import secretbox
    if item.get('token'):
        item['token'] = secretbox.protect(item['token'])
    item['env'] = {key: secretbox.protect(value) for key, value in (item.get('env') or {}).items()}
    item['headers'] = {key: secretbox.protect(value) for key, value in (item.get('headers') or {}).items()}
    return item


def _reveal_server_secrets(item):
    """agent_mcp 加载边界：密文转明文（历史明文原样放行，惰性迁移）。"""
    from . import secretbox
    if item.get('token'):
        item['token'] = secretbox.reveal(item['token'])
    item['env'] = {key: secretbox.reveal(value) for key, value in (item.get('env') or {}).items()}
    item['headers'] = {key: secretbox.reveal(value) for key, value in (item.get('headers') or {}).items()}
    return item


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class MCPInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=80)
    transport: Literal['http', 'sse', 'stdio'] = 'http'
    url: str = Field(default='', max_length=2000)
    command: str = Field(default='', max_length=1000)
    args: list[str] = Field(default_factory=list, max_length=40)
    env: dict[str, str] = Field(default_factory=dict, max_length=30)
    headers: dict[str, str] = Field(default_factory=dict, max_length=10)
    token: str = Field(default='', max_length=4000)
    clear_secrets: bool = False


class MCPPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool | None = None
    allowed_tools: list[str] | None = Field(default=None, max_length=50)
    auto_tools: list[str] | None = Field(default=None, max_length=50)


class SkillInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    content: str = Field(min_length=1, max_length=60000)


class SkillFileEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=400)
    text: str | None = Field(default=None, max_length=200000)


class SkillFilesInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    files: list[SkillFileEntry] = Field(min_length=1, max_length=ARCHIVE_MAX_ENTRIES)


class OnlineSkillInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    repo: str = Field(min_length=1, max_length=120)
    path: str = Field(min_length=1, max_length=200)


class SkillResourceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=400)


class ToggleInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    approved: bool
    approval_id: str = Field(min_length=1, max_length=100)
    # True 时同时把该工具加入当前会话白名单：本会话内后续调用不再逐次确认。
    grant: bool = False


def validate_schema(schema):
    if not isinstance(schema, dict) or len(json.dumps(schema)) > 16000:
        raise ValueError('工具参数结构无效或过大')
    # Never resolve external schema references supplied by a server.
    def visit(node, depth=0):
        if depth > 30:
            raise ValueError('工具参数结构层级过深')
        if isinstance(node, dict):
            if any(key in node for key in ('$dynamicRef', '$recursiveRef', '$id')):
                raise ValueError('工具参数结构不支持动态引用或 $id 重定位，请使用内联结构或本地 $defs 引用')
            if '$ref' in node and (not isinstance(node['$ref'], str) or not node['$ref'].startswith('#/')):
                raise ValueError('工具参数结构不支持外部引用，请使用内联结构或本地 $defs 引用')
            for value in node.values():
                visit(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                visit(value, depth + 1)
    visit(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except Exception:
        raise ValueError('工具参数结构不符合 JSON Schema') from None
    return schema


def schema_validator(schema):
    # Empty registry has an offline-only resolver; no urllib/network fallback.
    return Draft202012Validator(schema, registry=Registry())


class MCPClient:
    @staticmethod
    def _headers(config):
        merged = {}
        if config.get('token'):
            merged['Authorization'] = 'Bearer ' + config['token']
        merged.update({k: v for k, v in config.get('headers', {}).items()})
        return merged

    @staticmethod
    async def _list_via_session(session):
        tools, cursor = [], None
        for _ in range(5):
            result = await session.list_tools(cursor=cursor)
            for item in result.tools:
                if len(tools) >= 50:
                    break
                schema = validate_schema(item.inputSchema)
                tools.append(dict(name=item.name[:200], description=(item.description or '')[:1500], inputSchema=schema, annotations=item.annotations.model_dump(exclude_none=True) if item.annotations else {}))
            if not result.nextCursor or len(tools) >= 50 or result.nextCursor == cursor:
                break
            cursor = result.nextCursor
        return tools

    @staticmethod
    async def _request(config, operation):
        # 仅用于「测试并发现工具」的一次性连接；工具调用走 SESSION_POOL 常驻会话，
        # 否则 stdio 子进程会在调用后退出，@playwright/mcp 这类有状态服务无法跨调用保持浏览器。
        from contextlib import AsyncExitStack
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamablehttp_client
        with open(os.devnull, 'w') as errlog:
            async with AsyncExitStack() as stack:
                if config['transport'] == 'stdio':
                    streams = await stack.enter_async_context(stdio_client(StdioServerParameters(command=config['command'], args=config['args'], env=config['env']), errlog=errlog))
                else:
                    def factory(headers=None, timeout=None, auth=None):
                        return httpx.AsyncClient(headers=headers, timeout=timeout or 25, auth=auth, trust_env=False, follow_redirects=False)
                    # SSE 与 Streamable HTTP 共用同一组认证/自定义头，token 先设、自定义头可覆盖。
                    headers = MCPClient._headers(config)
                    if config['transport'] == 'sse':
                        streams = await stack.enter_async_context(sse_client(config['url'], headers=headers, timeout=timedelta(seconds=25), sse_read_timeout=timedelta(seconds=25), httpx_client_factory=factory))
                    else:
                        streams = await stack.enter_async_context(streamablehttp_client(config['url'], headers=headers, timeout=timedelta(seconds=25), sse_read_timeout=timedelta(seconds=25), httpx_client_factory=factory))
                session = await stack.enter_async_context(ClientSession(streams[0], streams[1], read_timeout_seconds=timedelta(seconds=25)))
                await session.initialize()
                return await MCPClient._list_via_session(session)

    @staticmethod
    async def discover(config):
        try:
            with anyio.fail_after(35):
                return await MCPClient._request(config, 'list')
        except Exception:
                logger.exception('MCP 连接或工具发现失败：%s', _endpoint_hint(config))
                raise ValueError('MCP 连接或工具发现失败。请检查服务是否启动、传输方式（Streamable HTTP / SSE / stdio）、命令/地址和认证。') from None

    @staticmethod
    def call(config, name, args, should_stop=None):
        # 常驻会话执行：同一服务器的调用复用同一 MCP 进程/连接（会话状态可串接）。
        try:
            result = SESSION_POOL.execute(config, lambda session: session.call_tool(name, args, read_timeout_seconds=timedelta(seconds=25)),
                                          should_stop=should_stop)
        except Exception:
            logger.exception('MCP 工具执行失败：%s %s', _endpoint_hint(config), name)
            raise ValueError('MCP 工具执行失败或超时；未自动重试，请检查服务状态。') from None
        text = '\n'.join(block.text for block in result.content if getattr(block, 'type', '') == 'text')
        if result.structuredContent:
            text += '\n' + json.dumps(result.structuredContent, ensure_ascii=False)
        return dict(text=text[:10000] or '工具未返回文本内容', is_error=bool(result.isError), truncated=len(text) > 10000)


class _MCPSession:
    """一个常驻 MCP 会话：专用线程 + 常驻事件循环 + 长命 AsyncExitStack。

    之前每次工具调用新建 AsyncExitStack 并在调用后销毁：stdio 子进程随之退出，
    浏览器等有状态服务被关闭，下一次调用只能拿到全新会话，多步操作无法串接。
    """

    def __init__(self, key, config):
        self.key = key
        self.config = config
        self.lock = threading.Lock()
        self.loop = asyncio.new_event_loop()
        self.stack = None
        self.session = None
        self.last_used = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f'mcp-{key[:8]}')
        self.thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    async def _setup(self):
        from contextlib import AsyncExitStack
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamablehttp_client
        stack = AsyncExitStack()
        try:
            config = self.config
            if config['transport'] == 'stdio':
                errlog = open(os.devnull, 'w')
                stack.callback(errlog.close)
                streams = await stack.enter_async_context(stdio_client(StdioServerParameters(command=config['command'], args=config['args'], env=config['env']), errlog=errlog))
            else:
                def factory(headers=None, timeout=None, auth=None):
                    return httpx.AsyncClient(headers=headers, timeout=timeout or 25, auth=auth, trust_env=False, follow_redirects=False)
                headers = MCPClient._headers(config)
                if config['transport'] == 'sse':
                    streams = await stack.enter_async_context(sse_client(config['url'], headers=headers, timeout=timedelta(seconds=25), sse_read_timeout=timedelta(seconds=25), httpx_client_factory=factory))
                else:
                    streams = await stack.enter_async_context(streamablehttp_client(config['url'], headers=headers, timeout=timedelta(seconds=25), sse_read_timeout=timedelta(seconds=25), httpx_client_factory=factory))
            session = await stack.enter_async_context(ClientSession(streams[0], streams[1], read_timeout_seconds=timedelta(seconds=25)))
            await session.initialize()
            self.stack, self.session = stack, session
        except Exception:
            logger.exception('MCP 会话建立失败：%s', _endpoint_hint(self.config))
            try:
                await stack.aclose()
            except Exception:
                pass
            raise

    def call(self, coro_factory, timeout=45, should_stop=None):
        with self.lock:
            self.last_used = time.time()
            if self.session is None:
                self._await(asyncio.run_coroutine_threadsafe(self._setup(), self.loop), timeout, should_stop, 'MCP 会话启动')
            future = asyncio.run_coroutine_threadsafe(coro_factory(self.session), self.loop)
            return self._await(future, timeout, should_stop, 'MCP 工具执行')

    @staticmethod
    def _await(future, timeout, should_stop, label):
        if should_stop is None:
            return future.result(timeout)
        # 停止感知等待：用户点停止后放弃阻塞等待（放弃时整个会话由池丢弃），
        # 否则思考型/浏览器型工具的长调用会一直占着这把会话锁，拖住停止后的下一轮调用。
        import concurrent.futures
        deadline = time.time() + timeout
        while True:
            if should_stop():
                future.cancel()
                raise ValueError(f'{label}已随本轮停止而中止')
            remaining = deadline - time.time()
            if remaining <= 0:
                future.cancel()
                raise TimeoutError(f'{label}超时')
            try:
                return future.result(min(0.25, remaining))
            except concurrent.futures.TimeoutError:
                continue

    def close(self):
        with self.lock:
            self.session = None
            if self.loop.is_closed():
                return
            if self.loop.is_running():
                async def _aclose():
                    if self.stack is not None:
                        try:
                            await self.stack.aclose()
                        except Exception:
                            pass
                try:
                    # 先优雅关闭传输（终止 stdio 子进程）；超时则放弃收尾，daemon 线程随进程退出。
                    asyncio.run_coroutine_threadsafe(_aclose(), self.loop).result(10)
                except Exception:
                    pass
                self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=3)
            self.loop.close()


class MCPSessionPool:
    """按配置指纹复用常驻 MCP 会话；空闲超时回收，进程退出由 daemon 线程自然终止。"""

    def __init__(self, idle_seconds=600):
        self.idle_seconds = idle_seconds
        self.entries = {}
        self._lock = threading.Lock()

    def _reap(self):
        stale = [key for key, entry in self.entries.items() if time.time() - entry.last_used > self.idle_seconds]
        for key in stale:
            self.drop(key, self.entries.get(key))

    def execute(self, config, coro_factory, timeout=45, should_stop=None):
        with self._lock:
            self._reap()
            key = fingerprint(config)
            entry = self.entries.get(key)
            if entry is None:
                entry = _MCPSession(key, config)
                self.entries[key] = entry
        try:
            return entry.call(coro_factory, timeout, should_stop)
        except Exception:
            # 传输断开/超时/随停止放弃：丢弃该会话（终止其 stdio 子进程/浏览器），下次调用重建；
            # MCP 业务错误（isError 结果）不抛异常、不丢弃。
            self.drop(key, entry)
            raise

    def drop(self, key, entry):
        if entry is not None and self.entries.get(key) is entry:
            self.entries.pop(key, None)
        if entry is not None:
            entry.close()

    def shutdown_all(self):
        with self._lock:
            for key, entry in list(self.entries.items()):
                self.drop(key, entry)


SESSION_POOL = MCPSessionPool()


class ExtensionStore:
    def __init__(self, repo):
        self.repo = repo
        with repo.connection() as conn:
            conn.executescript('''CREATE TABLE IF NOT EXISTS agent_mcp(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS agent_skills(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS agent_pending(run_id TEXT PRIMARY KEY,state TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS agent_market(payload TEXT NOT NULL,fetched_at REAL NOT NULL);''')
            conn.execute('CREATE TABLE IF NOT EXISTS agent_private_conversations(id TEXT PRIMARY KEY)')
            # 会话级工具授权：审批卡「本会话始终允许」写入；权限按会话隔离，不跨会话蔓延。
            conn.execute('''CREATE TABLE IF NOT EXISTS agent_tool_grants(
                conversation_id TEXT NOT NULL, server_id TEXT NOT NULL, tool_name TEXT NOT NULL,
                created REAL NOT NULL, PRIMARY KEY(conversation_id, server_id, tool_name))''')

    def mark_private(self, conversation_id):
        with self.repo.connection() as conn:
            conn.execute('INSERT OR IGNORE INTO agent_private_conversations VALUES (?)', (conversation_id,))

    def is_private(self, conversation_id):
        with self.repo.connection() as conn:
            return conn.execute('SELECT 1 FROM agent_private_conversations WHERE id=?', (conversation_id,)).fetchone() is not None

    def grant_tool(self, conversation_id, server_id, tool_name):
        with self.repo.connection() as conn:
            conn.execute('INSERT OR IGNORE INTO agent_tool_grants VALUES (?,?,?,?)', (conversation_id, server_id, tool_name, time.time()))

    def has_grant(self, conversation_id, server_id, tool_name):
        with self.repo.connection() as conn:
            return conn.execute('SELECT 1 FROM agent_tool_grants WHERE conversation_id=? AND server_id=? AND tool_name=?',
                                (conversation_id, server_id, tool_name)).fetchone() is not None

    def clear_grants(self, conversation_id):
        with self.repo.connection() as conn:
            conn.execute('DELETE FROM agent_tool_grants WHERE conversation_id=?', (conversation_id,))

    def _all(self, table):
        with self.repo.connection() as conn:
            items = [json.loads(row[0]) for row in conn.execute(f'SELECT payload FROM {table} ORDER BY id')]
        if table == 'agent_mcp':
            # 密钥静态加密（2026-12-05 审计）：加载边界解密，业务层（MCP 鉴权、
            # _scrub_secrets 脱敏清单）始终见明文；public_server 不返回这些字段。
            for item in items:
                _reveal_server_secrets(item)
        return items

    def _put(self, table, item):
        if table == 'agent_mcp':
            _protect_server_secrets(item)
        with self.repo.connection() as conn:
            conn.execute(f'INSERT OR REPLACE INTO {table} VALUES (?,?)', (item['id'], json.dumps(item, ensure_ascii=False)))

    def mcp(self, server_id):
        return next((item for item in self._all('agent_mcp') if item['id'] == server_id), None)

    @staticmethod
    def public_server(item):
        return {**{k: v for k, v in item.items() if k not in {'token', 'env', 'headers'}}, 'token_set': bool(item.get('token')), 'env_keys': sorted(item.get('env', {})), 'headers_set': sorted(item.get('headers', {}))}

    def public(self):
        return dict(servers=[self.public_server(item) for item in self._all('agent_mcp')], skills=[public_skill(item) for item in self._all('agent_skills')])

    def market_cache(self):
        with self.repo.connection() as conn:
            row = conn.execute('SELECT payload,fetched_at FROM agent_market ORDER BY fetched_at DESC LIMIT 1').fetchone()
        return (json.loads(row[0]), row[1]) if row else (None, None)

    def save_market_cache(self, payload):
        with self.repo.connection() as conn:
            conn.execute('DELETE FROM agent_market')
            conn.execute('INSERT INTO agent_market VALUES (?,?)', (json.dumps(payload, ensure_ascii=False), time.time()))

    def save_server(self, data, server_id=None):
        old = self.mcp(server_id) if server_id else None
        if server_id and not old:
            raise ValueError('MCP 连接不存在')
        if not old and len(self._all('agent_mcp')) >= 12:
            raise ValueError('最多保存 12 个 MCP 连接')
        item = data.model_dump(exclude={'clear_secrets'})
        item['name'] = item['name'].strip()
        if not item['name']:
            raise ValueError('请填写连接名称')
        if item['transport'] in ('http', 'sse'):
            item['url'] = validate_model_url(item['url'].strip())
            item['command'] = ''
        elif not item['command'].strip() or any('\x00' in value for value in [item['command'], *item['args']]):
            raise ValueError('请填写可执行命令及独立参数，不支持空命令或空字符')
        if any(len(k) > 200 or len(v) > 4000 for k, v in item['env'].items()):
            raise ValueError('环境变量名称或值过长')
        item['headers'] = {k.strip(): v for k, v in item.get('headers', {}).items() if k.strip()}
        if any(not HEADER_NAME.match(k) for k in item['headers']):
            raise ValueError('自定义请求头名称不符合 HTTP 头格式，请使用英文字母、数字与 - _ 等常规字符')
        if any(len(k) > 200 or len(v) > 2000 for k, v in item['headers'].items()):
            raise ValueError('自定义请求头名称或值过长')
        if item['token'] and any(k.lower() == 'authorization' for k in item['headers']):
            raise ValueError('认证令牌与自定义 Authorization 头重复，请只保留一种认证方式')
        binding = lambda value: (value['transport'], value['url']) if value['transport'] in ('http', 'sse') else (value['transport'], value['command'], value['args'])
        if old and not data.clear_secrets:
            if binding(item) != binding(old) and (old.get('token') or old.get('env') or old.get('headers')):
                raise ValueError('更换 MCP 地址或命令时，请选择清除旧凭证后重新填写')
            item['token'] = item['token'] or old.get('token', '')
            item['env'] = item['env'] or old.get('env', {})
            item['headers'] = item['headers'] or old.get('headers', {})
        item.update(id=server_id or 'M-' + uuid.uuid4().hex[:16], enabled=False, allowed_tools=[], auto_tools=[], tools=[], tested=False)
        self._put('agent_mcp', item)
        return self.public_server(item)

    def patch_server(self, server_id, data):
        item = self.mcp(server_id)
        if not item:
            raise ValueError('MCP 连接不存在')
        names = {tool['name'] for tool in item['tools']}
        changes = data.model_dump(exclude_none=True)
        if changes.get('enabled') and not item['tested']:
            raise ValueError('请先测试连接并发现工具')
        if any(set(changes.get(key, [])) - names for key in ('allowed_tools', 'auto_tools')):
            raise ValueError('只能启用本次测试实际发现的工具')
        item.update(changes)
        if set(item['auto_tools']) - set(item['allowed_tools']):
            raise ValueError('自动执行工具必须同时被启用')
        self._put('agent_mcp', item)
        return self.public_server(item)

    async def test_server(self, server_id):
        item = self.mcp(server_id)
        if not item:
            raise ValueError('MCP 连接不存在')
        tools = await MCPClient.discover(item)
        # Testing updates the catalogue, but never grants execution permission.
        item.update(tools=tools, tested=True, enabled=False, allowed_tools=[], auto_tools=[])
        self._put('agent_mcp', item)
        return self.public_server(item)

    def _store_skill(self, item):
        skills = self._all('agent_skills')
        if len(skills) >= 30 and not any(existing['id'] == item['id'] for existing in skills):
            raise ValueError('最多保存 30 个 Skills')
        self._put('agent_skills', item)
        return public_skill(item)

    def save_skill(self, content):
        name, description, body, optional = parse_skill_markdown(content)
        return self._store_skill(skill_entry(name, description, body, optional))

    def _classify_entries(self, skill_md, entries):
        """entries: [(path, text|None)]; None text means script/binary — recorded, never stored."""
        root = skill_md[:-len('SKILL.md')]
        resources, scripts = [], []
        for path, text in entries:
            relative = path[len(root):] if root and path.startswith(root) else path
            if relative == 'SKILL.md':
                continue
            if relative.split('/')[-1].rsplit('.', 1)[-1].lower() in {suffix[1:] for suffix in SCRIPT_SUFFIXES} or text is None:
                if len(scripts) >= RESOURCE_MAX_FILES:
                    continue
                scripts.append(relative)
                continue
            if len(resources) >= RESOURCE_MAX_FILES:
                raise ValueError(f'文本资源最多 {RESOURCE_MAX_FILES} 个文件，请精简 {relative}')
            if len(text) > RESOURCE_MAX_EACH:
                raise ValueError(f'资源 {relative} 超过 {RESOURCE_MAX_EACH} 字符')
            resources.append(dict(path=relative, text=text))
        if sum(len(r['text']) for r in resources) > RESOURCE_MAX_TOTAL:
            raise ValueError(f'文本资源总量超过 {RESOURCE_MAX_TOTAL} 字符')
        return resources, scripts

    def save_skill_files(self, files):
        if not files or len(files) > ARCHIVE_MAX_ENTRIES:
            raise ValueError(f'Skill 文件数量需在 1–{ARCHIVE_MAX_ENTRIES} 之间')
        entries = []
        for row in files:
            path = normalize_skill_path(row.get('path'))
            text = row.get('text')
            entries.append((path, text if isinstance(text, str) else None))
        skill_md = next((path for path, _ in entries if path == 'SKILL.md'), None) \
            or next((path for path, _ in entries if path.endswith('/SKILL.md') and path.count('/') == 1), None)
        if not skill_md:
            raise ValueError('多文件 Skill 必须包含 SKILL.md（根目录或单层子目录内）')
        content = next((text for path, text in entries if path == skill_md), None)
        if not isinstance(content, str):
            raise ValueError('SKILL.md 无法按文本读取，请确认编码为 UTF-8')
        name, description, body, optional = parse_skill_markdown(content)
        resources, scripts = self._classify_entries(skill_md, entries)
        return self._store_skill(skill_entry(name, description, body, optional, resources, scripts))

    def save_skill_archive(self, raw: bytes):
        if len(raw) > ARCHIVE_MAX_BYTES:
            raise ValueError('zip 包超过 2 MB，请精简后再导入')
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
                infos = [info for info in bundle.infolist() if not info.filename.endswith('/')]
                if len(infos) > ARCHIVE_MAX_ENTRIES:
                    raise ValueError(f'Skill 压缩包最多包含 {ARCHIVE_MAX_ENTRIES} 个文件')
                files = []
                for info in infos:
                    # 解压上限（2026-12-05 审计 P2）：600KB 压缩包内的条目声明解压后
                    # 数十 MB（压缩炸弹）也会被 bundle.read 整块读进内存。
                    if info.file_size > ARCHIVE_MAX_ENTRY_BYTES:
                        raise ValueError(f'压缩包内 {info.filename} 解压后超过 '
                                         f'{ARCHIVE_MAX_ENTRY_BYTES // (1024 * 1024)} MB，请精简后再导入')
                    data = bundle.read(info)
                    if b'\x00' in data:
                        text = None
                    else:
                        try:
                            text = data.decode('utf-8')
                        except UnicodeDecodeError:
                            text = None
                    files.append(dict(path=info.filename, text=text))
        except zipfile.BadZipFile:
            raise ValueError('无法读取 zip 文件，请确认是有效的 Skill 压缩包') from None
        return self.save_skill_files(files)

    def export_skill(self, skill_id):
        item = next((s for s in self._all('agent_skills') if s['id'] == skill_id), None)
        if not item:
            raise ValueError('Skill 不存在')
        meta = {key: item[key] for key in ('name', 'description', 'category', 'author', 'keywords', 'icon') if item.get(key)}
        front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
        document = f'---\n{front}\n---\n\n{item["content"]}\n'
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr('SKILL.md', document)
            for resource in item.get('resources', []):
                bundle.writestr(resource['path'], resource['text'])
            bundle.writestr('jobscope-skill.json', json.dumps(dict(name=item['name'], scripts=item.get('scripts', []), note='脚本文件仅登记路径，不包含内容，也不会被执行'), ensure_ascii=False, indent=2))
        return buffer.getvalue(), item['name']

    def toggle_skill(self, skill_id, enabled):
        skill = next((item for item in self._all('agent_skills') if item['id'] == skill_id), None)
        if not skill:
            raise ValueError('Skill 不存在')
        skill['enabled'] = enabled
        self._put('agent_skills', skill)
        return public_skill(skill)

    def read_resource(self, skill_id, path):
        item = next((s for s in self._all('agent_skills') if s['id'] == skill_id), None)
        if not item:
            raise ValueError('Skill 不存在')
        resource = next((r for r in item.get('resources', []) if r['path'] == path), None)
        if not resource:
            raise ValueError('资源不存在或不是文本资源')
        return dict(path=resource['path'], text=resource['text'], characters=len(resource['text']))

    def delete(self, kind, item_id):
        table = {'mcp': 'agent_mcp', 'skills': 'agent_skills'}[kind]
        with self.repo.connection() as conn:
            conn.execute(f'DELETE FROM {table} WHERE id=?', (item_id,))

    def pending(self, run_id, payload):
        # 落库前抹掉备用渠道 key（2026-12-05 审计）：state 里的 fallback_config 含渠道
        # 密钥，落 agent_pending 等于密钥明文入库且在 TTL 内可读。活 state 不动（本轮
        # 529 切换还要用），只净化落库副本；claim 按 fallback_channel_id 重解 key。
        persisted = payload
        fallback = payload.get('fallback_config') if isinstance(payload, dict) else None
        if isinstance(fallback, dict) and fallback.get('key'):
            persisted = {**payload, 'fallback_config': {**fallback, 'key': ''}}
        with self.repo.connection() as conn:
            conn.execute("DELETE FROM agent_pending WHERE created<?", (time.time() - 3600,))
            conn.execute('INSERT OR REPLACE INTO agent_pending VALUES (?,?,?,?)', (run_id, 'waiting', json.dumps(persisted, ensure_ascii=False), time.time()))

    def claim(self, run_id, approval_id):
        with self.repo.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT state,payload,created FROM agent_pending WHERE run_id=?', (run_id,)).fetchone()
            if not row or row['state'] != 'waiting' or row['created'] < time.time() - 3600:
                raise ValueError('待确认调用不存在、已处理或已过期，请重新提问')
            payload = json.loads(row['payload'])
            if payload['run']['pending']['approval_id'] != approval_id:
                raise ValueError('此确认已失效，请确认当前显示的具体工具调用')
            # pending 落库时抹掉了备用渠道 key：按渠道 id 重解（渠道已删则留空，
            # 529 降级按「配置失效静默不启用」处理，不影响主回答）。
            fallback = payload.get('fallback_config') if isinstance(payload, dict) else None
            if isinstance(fallback, dict) and not fallback.get('key') and payload.get('fallback_channel_id'):
                try:
                    from .settings import LlmChannelStore
                    channel = LlmChannelStore(self.repo).get(str(payload['fallback_channel_id']))
                    if channel:
                        payload['fallback_config'] = {**fallback, 'key': channel.get('key', '')}
                except Exception:
                    pass
            conn.execute("UPDATE agent_pending SET state='claimed' WHERE run_id=?", (run_id,))
            return payload

    def finish_pending(self, run_id):
        with self.repo.connection() as conn:
            conn.execute('DELETE FROM agent_pending WHERE run_id=?', (run_id,))
