"""SQLite persistence. All source revisions are immutable evidence records."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _pid_alive(pid):
    """进程是否存活。Windows 绝不能用 os.kill(pid, 0)——那会 TerminateProcess；
    OpenProcess + GetExitCodeProcess：拿不到句柄即已退出；退出码 ≠ STILL_ACTIVE(259)
    即已退出（刚退出的进程在句柄被持有时 OpenProcess 仍成功，只看句柄会误判存活）。
    系统进程查询受限 → 保守当作存活。非 Windows 用信号 0 探测。"""
    if not pid or pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 0x103  # STILL_ACTIVE
            return True  # 查询失败（权限）：保守当作存活
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# 数据裁剪（2026-12-05 审计 P2 收尾，口径经用户确认）：tasks 只删「终态噪声」——
# completed/backoff/skipped/partial 超过 90 天；failed/needs_login/needs_verification/
# identity_pending 等可行动、可诊断状态全量保留。research_runs 快照前端不读历史，
# 只留最近 100 条。挂在启动清扫上执行（实例感知守卫内），开关 auto_prune_enabled 默认开。
# cancelled（2026-12-11 批次 2）：用户在浏览器队列里主动取消的排队任务，同样是噪声。
RECORD_RETENTION_DAYS = 90
RUN_SNAPSHOT_KEEP = 100
PRUNE_NOISE_STATUSES = frozenset({'completed', 'backoff', 'skipped', 'partial', 'cancelled'})

# 版本化迁移（2026-11-28）：(目标 user_version, SQL) 升序追加，启动时按版本号执行一次。
# 示例：MIGRATIONS.append((2, "ALTER TABLE jobs ADD COLUMN x TEXT NOT NULL DEFAULT ''"))
BASELINE_SCHEMA_VERSION = 1
# v2（2026-12-05）：会话级推理档位。''=跟随渠道默认；非空必须是渠道推理映射里的档位键（保存处校验）。
# 加列后 conversations 的位置式 INSERT 一律改显式列名，否则新会话会因列数不齐插入失败。
MIGRATIONS: list[tuple[int, str]] = [
    (2, "ALTER TABLE conversations ADD COLUMN reasoning_level TEXT NOT NULL DEFAULT ''"),
    # v3（2026-12-06 批次 3 回收站）：个人资料条目软删标记。其余三张回收站表
    # （interview_sessions/transcripts/experiences）是 payload JSON 快照表，
    # deleted_at 直接写进 payload，不需要加列。
    (3, "ALTER TABLE profile_entries ADD COLUMN deleted_at TEXT"),
    # v4（2026-12-06 会话任务归组）：会话来源标记。'task'=由「让 Agent 协同补齐」
    # 等任务入口创建（预填指令落全新会话时随首轮 run 传入）；''=普通对话。
    # 只做展示分组，不影响任何 mode/权限/模型语义。
    (4, "ALTER TABLE conversations ADD COLUMN origin TEXT NOT NULL DEFAULT ''"),
]


def now():
    return datetime.now(timezone.utc).isoformat()


# 业务时区（东八区）：落库时刻一律 UTC（now()），「今天是哪天」用这里换算。
BUSINESS_TZ = timezone(timedelta(hours=8))


def business_today():
    """业务日期（YYYY-MM-DD，东八区）：与前端本地日期同口径。此前 5 处用 now()[:10]
    （UTC 日历日），北京时间 0-8 点会比前端晚一天——今日任务/逾期判定/当日计数错位
    （2026-11-28 审计 P2-10）。与 UTC 戳比较时逐条 astimezone 换算，不要 substr 截前 10 位。"""
    return datetime.now(BUSINESS_TZ).strftime('%Y-%m-%d')


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# 失败博物馆归档行护栏（单用户场景远用不到，防失控增长）。
MAX_ATTRIBUTION_ROWS = 500

# 资料库来源类型分组（2026-12-06 D9 公司优先）：列表筛选（page 的 kind_group）与 chips 计数
# （evidence_kind_counts）共用这一份，改分组只改这里。两处各写一份时漂过：web_review 归自述组后
# 计数没跟上（评价原文被计进「其他」），岗位快照被计进「其他」却筛不出来。
# 「其他」不是清单而是兜底：不属于以下四组的 kind 全归它（含岗位快照 job_posting）。
EVIDENCE_KIND_GROUPS = {
    'disclosure': ('disclosure', 'disclosure_metadata'),
    'web': ('web_company_profile',),
    # web_review：社交评价原文（rubric-11），匿名个人经历陈述口径，归自述组。
    'statement': ('company_statement', 'web_review'),
    'derived': ('local_computation',),
}
EVIDENCE_KIND_GROUP_OF = {kind: group for group, kinds in EVIDENCE_KIND_GROUPS.items() for kind in kinds}


def evidence_kind_group(kind):
    """一条资料的来源类型分组；未登记的 kind 归「其他」。"""
    return EVIDENCE_KIND_GROUP_OF.get(kind, 'other')


def iso_week_start(value):
    """ISO 周锚点：该时刻所在周的周一 00:00。事件戳统一 UTC，周界也按 UTC 切
    （与跟进截止日按本地日历日的口径不同：周报是统计聚合，差 8 小时只影响跨周零点附近的归属）。"""
    from datetime import datetime, timedelta, timezone
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    start = value - timedelta(days=value.weekday())
    return start.replace(hour=0, minute=0, second=0, microsecond=0)


class Repository:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "jobscope.sqlite3"
        # data_version 探测连接（见 data_version()）：常驻同一条连接才能测出外部写；
        # 请求线程不固定 → check_same_thread=False + 锁串行（仓库各处并发调用）。
        self._version_conn: sqlite3.Connection | None = None
        self._version_lock = threading.Lock()
        self.ensure_schema()

    INSTANCE_LOCK = '.instance-lock'

    def _claim_instance_lock(self):
        """把当前 pid 写进数据目录锁文件，返回「锁内是另一个存活实例」。
        第二实例照常启动（数据只读与既有任务都可见），但启动清扫会跳过——
        不再把第一个实例正在跑的任务误标为失败（2026-12-05 审计 P2）。
        旧锁为死进程/无锁时正常接管并清扫。无 atexit 清理：残留锁的下一次
        init 判 pid 已死即接管。"""
        lock = self.data_dir / self.INSTANCE_LOCK
        previous = ''
        try:
            previous = lock.read_text(encoding='ascii', errors='ignore').strip()
        except OSError:
            pass
        pid = int(previous) if previous.isdigit() else 0
        other_live = bool(pid) and pid != os.getpid() and _pid_alive(pid)
        try:
            lock.write_text(str(os.getpid()), encoding='ascii')
        except OSError:
            pass
        return other_live

    def ensure_schema(self):
        """建库 + 迁移 + 中断清扫整套幂等 DDL。__init__ 首次调用；备份恢复（backup.restore）
        覆盖活库后再调一次——「恢复自旧版本备份」的库会被拉回当前代码的 schema，
        不必重启（2026-12-05 审计遗留）。幂等：重复执行是全套 IF NOT EXISTS / table_info 兜底。"""
        self.other_live_instance = self._claim_instance_lock()
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS evidence (id TEXT PRIMARY KEY, identity TEXT UNIQUE NOT NULL, company TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS job_evidence (job_id TEXT REFERENCES jobs(id), evidence_id TEXT REFERENCES evidence(id), PRIMARY KEY(job_id,evidence_id));
                CREATE TABLE IF NOT EXISTS resume (id INTEGER PRIMARY KEY CHECK(id=1), text TEXT NOT NULL, format TEXT NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, job_id TEXT REFERENCES jobs(id), created_at TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, scope TEXT NOT NULL, messages TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS companies (id TEXT PRIMARY KEY, name TEXT NOT NULL, credit_code TEXT NOT NULL DEFAULT '', aliases TEXT NOT NULL DEFAULT '[]', payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS company_signals (id TEXT PRIMARY KEY, company_id TEXT NOT NULL REFERENCES companies(id), identity TEXT UNIQUE NOT NULL, rule TEXT NOT NULL, dimension TEXT NOT NULL, source_class TEXT NOT NULL, evidence_id TEXT NOT NULL, observed_at TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS company_reliability (company_id TEXT REFERENCES companies(id), input_hash TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(company_id, input_hash));
                CREATE TABLE IF NOT EXISTS company_merge_proposals (id TEXT PRIMARY KEY, company_a TEXT NOT NULL, company_b TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, resolved_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS resume_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, job_id TEXT NOT NULL DEFAULT '', company TEXT NOT NULL DEFAULT '', job_title TEXT NOT NULL DEFAULT '', jd_digest TEXT NOT NULL DEFAULT '', base_text TEXT NOT NULL DEFAULT '', markdown TEXT NOT NULL, template_id TEXT NOT NULL DEFAULT 'classic', notes TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS wage_baselines (id TEXT PRIMARY KEY, city TEXT NOT NULL, role TEXT NOT NULL, education TEXT NOT NULL, year TEXT NOT NULL, monthly_median REAL NOT NULL, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS profile_entries (id TEXT PRIMARY KEY, category TEXT NOT NULL, title TEXT NOT NULL, org TEXT NOT NULL DEFAULT '', period TEXT NOT NULL DEFAULT '', content TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1, deleted_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requirement_overrides (job_id TEXT NOT NULL REFERENCES jobs(id), quote_digest TEXT NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, PRIMARY KEY(job_id, quote_digest));
                CREATE TABLE IF NOT EXISTS interview_sessions (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS interview_transcripts (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                -- 面经（2026-11-29）：抖音面试经验视频采集→ASR→LLM 分析的单条记录（payload JSON 快照）。
                CREATE TABLE IF NOT EXISTS interview_experiences (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS job_pipeline_events (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id), from_status TEXT NOT NULL DEFAULT '', to_status TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outreach_versions (id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), kind TEXT NOT NULL, text TEXT NOT NULL, origin TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, used_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS gap_narratives (id TEXT PRIMARY KEY, origin TEXT NOT NULL DEFAULT '', job_id TEXT NOT NULL DEFAULT '', job_title TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runway_profile (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jd_assessments (id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS interview_attributions (id TEXT PRIMARY KEY, session_id TEXT UNIQUE NOT NULL, source TEXT NOT NULL, job_id TEXT NOT NULL DEFAULT '', company TEXT NOT NULL DEFAULT '', job_title TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                -- 面试备战计划（2026-11-24）：计划头 + 每日任务，规则生成、本地打卡。日期口径 business_today()（东八区业务日）。
                CREATE TABLE IF NOT EXISTS prep_plans (id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'active', days INTEGER NOT NULL DEFAULT 14, start_date TEXT NOT NULL, end_date TEXT NOT NULL, created_from TEXT NOT NULL DEFAULT 'generic', focus TEXT NOT NULL DEFAULT '[]', source_sessions TEXT NOT NULL DEFAULT '[]', origin TEXT NOT NULL DEFAULT 'rules', diagnosis TEXT NOT NULL DEFAULT '', prefs TEXT NOT NULL DEFAULT '{}', conversation_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS prep_tasks (id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, day_index INTEGER NOT NULL, date TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', topic TEXT NOT NULL DEFAULT '', minutes INTEGER NOT NULL DEFAULT 15, required INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT '', session_id TEXT NOT NULL DEFAULT '', job_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', note TEXT NOT NULL DEFAULT '', completed_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
                -- Agent 工具结果存档（2026-11-25）：响应式压缩把长工具结果正文落档，短桩带 tool_call_id 指回，
                -- archive_read 工具取回原文；只存「模型曾看到」的截断后正文，不做无限备份。
                CREATE TABLE IF NOT EXISTS agent_tool_archives (conversation_id TEXT NOT NULL, tool_call_id TEXT NOT NULL, content TEXT NOT NULL, chars INTEGER NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(conversation_id, tool_call_id));
                -- 对话记忆（2026-11-25，s09 借鉴）：对话完成后自动提取的跨会话用户事实/约束，
                -- 新会话召回注入 system prompt。独立于 profile_entries：preference 类会被评估
                -- 事实池（preference_statements）与工坊取材按 category 捞取，语义与读取器都不同。
                CREATE TABLE IF NOT EXISTS chat_memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, tag TEXT NOT NULL DEFAULT '', source_conversation_id TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            """)
            self._migrate_conversations(conn)
            # profile_entries.source 记录条目来源（笔记库导入的「规范化库根::相对路径」锚点），幂等重导靠它原位更新。
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(profile_entries)')}
            if 'source' not in columns:
                conn.execute("ALTER TABLE profile_entries ADD COLUMN source TEXT NOT NULL DEFAULT ''")
            # resume_versions.pinned：岗位绑定「评估用」简历（同岗位互斥），评估适配自动取用。
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(resume_versions)')}
            if 'pinned' not in columns:
                conn.execute('ALTER TABLE resume_versions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0')
            # resume_versions.typography：排版设置 JSON（字体/字号/行距/页边距/一页纸），随版本保存。
            if 'typography' not in columns:
                conn.execute("ALTER TABLE resume_versions ADD COLUMN typography TEXT NOT NULL DEFAULT '{}'")
            # prep_tasks.job_id 是初版建表后补的列；CREATE TABLE IF NOT EXISTS 对既有库不加列，
            # 缺列会让整批任务 INSERT 失败，只留下「有计划、0 任务」的空壳（进度全是 0/0）。
            # 任何按列写入的新字段都必须走这里，不能只改上面的建表语句。
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(prep_tasks)')}
            if 'job_id' not in columns:
                conn.execute("ALTER TABLE prep_tasks ADD COLUMN job_id TEXT NOT NULL DEFAULT ''")
            # prep_plans 的 AI 诊断/自定义参数：同样按既有库补列。
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(prep_plans)')}
            for name, definition in (('origin', "TEXT NOT NULL DEFAULT 'rules'"),
                                     ('diagnosis', "TEXT NOT NULL DEFAULT ''"),
                                     ('prefs', "TEXT NOT NULL DEFAULT '{}'"),
                                     ('conversation_id', "TEXT NOT NULL DEFAULT ''")):
                if name not in columns:
                    conn.execute(f'ALTER TABLE prep_plans ADD COLUMN {name} {definition}')
            # job_preferences 并入 profile_entries（2026-11-18）：偏好申报本就是个人资料的一种立场
            # 条目，category='preference' 承载；原 dimension 降为标签（模型注入只取 statement，无损），
            # title 用维度中文名，id 原样保留（已存报告的 fact_ids 引用不失效）。迁移后旧表退役删除。
            legacy_tables = {row['name'] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'job_preferences' in legacy_tables:
                dimension_names = {'preference': '求职偏好', 'skill': '技能',
                                   'experience': '经历与职责', 'industry': '行业与业务'}
                rows = conn.execute('SELECT id, dimension, statement, enabled, created_at, updated_at FROM job_preferences').fetchall()
                for row in rows:
                    # 列名显式：profile_entries 表尾追加过 source 列，物理列序非建表顺序，位置插值会错位。
                    conn.execute('INSERT INTO profile_entries (id,category,title,org,period,content,tags,enabled,source,created_at,updated_at) '
                                 'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                                 (row['id'], 'preference', dimension_names.get(row['dimension'], row['dimension']), '', '',
                                  row['statement'], json.dumps([row['dimension']], ensure_ascii=False),
                                  int(row['enabled']), '', row['created_at'], row['updated_at']))
                conn.execute('DROP TABLE job_preferences')
            # 读路径高频查询的二级索引（放在 _migrate_conversations 之后：conversations 的
            # updated_at 等列由迁移补齐）。列表排序、公司过滤、取最新报告与最新会话不再随数据量
            # 增长退化为全表扫描；首次对既有库建索引是一次性开销。
            conn.executescript("""
                CREATE INDEX IF NOT EXISTS idx_evidence_company ON evidence(company);
                CREATE INDEX IF NOT EXISTS idx_jobs_updated ON jobs(updated_at);
                CREATE INDEX IF NOT EXISTS idx_company_reliability_lookup ON company_reliability(company_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_company_signals_company ON company_signals(company_id);
                CREATE INDEX IF NOT EXISTS idx_conversations_scope ON conversations(scope, updated_at);
                CREATE INDEX IF NOT EXISTS idx_prep_tasks_plan_date ON prep_tasks(plan_id, date);
                CREATE INDEX IF NOT EXISTS idx_prep_tasks_plan_status ON prep_tasks(plan_id, status);
                -- 外键子表按 job_id 的点查（收藏页/详情/漏斗归因逐表聚合，2026-11-28 审计 P1-5）。
                CREATE INDEX IF NOT EXISTS idx_reports_job ON reports(job_id);
                CREATE INDEX IF NOT EXISTS idx_pipeline_events_job ON job_pipeline_events(job_id);
                CREATE INDEX IF NOT EXISTS idx_overrides_job ON requirement_overrides(job_id);
                CREATE INDEX IF NOT EXISTS idx_resume_versions_job ON resume_versions(job_id, pinned);
            """)
            self._backfill_salary_numbers(conn)
            self._apply_migrations(conn)
            prune_enabled = self._auto_prune_enabled(conn)
            # A previous process can no longer complete its in-flight synchronous tasks.
            # 同数据目录的第二个存活实例不清扫（2026-12-05 审计 P2）：启动清扫曾经
            # 无差别执行，起第二个实例会把第一个实例正在跑的任务误标为失败。
            # 数据裁剪同守卫：另一实例的 research_runs 行还在活跃写入，不动。
            if not getattr(self, 'other_live_instance', False):
                try:
                    self.purge_expired_recycle()
                except (sqlite3.OperationalError, ValueError):
                    pass  # 回收站清扫失败不阻断启动（表/列尚在迁移中也无妨）
                cutoff = (datetime.now(timezone.utc) - timedelta(days=RECORD_RETENTION_DAYS))
                prune_ids = []
                for row in conn.execute("SELECT id,payload FROM tasks").fetchall():
                    task = json.loads(row["payload"])
                    if task["status"] == "running":
                        task.update(status="failed", message="上次进程中断，请重新采集")
                        conn.execute("UPDATE tasks SET payload=? WHERE id=?", (json.dumps(task, ensure_ascii=False), row["id"]))
                    elif prune_enabled and task["status"] in PRUNE_NOISE_STATUSES and self._older_than(task.get("created_at"), cutoff):
                        prune_ids.append(row["id"])
                if prune_ids:
                    for task_id in prune_ids:
                        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
                    logging.getLogger(__name__).info('数据裁剪：删除 %s 条超过 %s 天的终态任务记录', len(prune_ids), RECORD_RETENTION_DAYS)
                if prune_enabled:
                    # research_runs 快照前端不读历史（运行状态走内存注册表），只留最近
                    # RUN_SNAPSHOT_KEEP 条——按 created_at 倒序保留。表由 ResearchIndex
                    # 创建，新库 init 期还不存在 → 跳过（建表后的下次启动自然生效）。
                    try:
                        conn.execute('DELETE FROM research_runs WHERE id NOT IN '
                                     '(SELECT id FROM research_runs ORDER BY created_at DESC LIMIT ?)', (RUN_SNAPSHOT_KEEP,))
                    except sqlite3.OperationalError:
                        pass

    @staticmethod
    def _older_than(stamp, cutoff):
        """created_at（UTC ISO）早于 cutoff 判定；解析失败保守保留（不删看不懂的行）。"""
        if not stamp:
            return False
        try:
            return datetime.fromisoformat(str(stamp)) < cutoff
        except ValueError:
            return False

    @staticmethod
    def _auto_prune_enabled(conn):
        try:
            row = conn.execute("SELECT payload FROM system_settings WHERE key='auto_prune_enabled'").fetchone()
            return json.loads(row[0]) if row is not None else True
        except (sqlite3.OperationalError, ValueError):
            return True  # system_settings 表还没建（新库 init 期）或值损坏：默认开

    def _apply_migrations(self, conn):
        """版本化迁移（2026-11-28 审计 P1-7）：schema 变更一律追加到模块级 MIGRATIONS，
        按 PRAGMA user_version 顺序执行一次。建表基线仍是各模块的幂等 CREATE IF NOT EXISTS
        （不搬——搬动 54 条 DDL 的回归风险远大于收益），此前的 ALTER 有 PRAGMA table_info
        幂等兜底，保持原样；新变更进 MIGRATIONS 即获得版本轨迹。"""
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        for target, sql in MIGRATIONS:
            if version >= target:
                continue
            try:
                conn.execute(sql)
            except sqlite3.OperationalError as exc:
                # 存量库的 user_version 从未写过（执行器此前没接线）：列可能已被别的途径补上，
                # 重复加列不算失败，记下版本继续；其余错误照常抛出，不让坏迁移静默通过。
                if 'duplicate column name' not in str(exc).lower():
                    raise
            version = target
        if version < BASELINE_SCHEMA_VERSION:
            version = BASELINE_SCHEMA_VERSION
        if conn.execute('PRAGMA user_version').fetchone()[0] != version:
            conn.execute(f'PRAGMA user_version={version}')

    @staticmethod
    def _salary_numbers(text):
        # 延迟导入：repository 是最底层，analysis 面向模型侧且会继续演化。
        from .analysis import parse_salary
        parsed = parse_salary(text or '')
        return {'salary_monthly_min': parsed['monthly_min'], 'salary_monthly_max': parsed['monthly_max'], 'salary_parsed': True}

    def _backfill_salary_numbers(self, conn):
        """老档案只有薪资原文；薪资区间筛选需要每月数值，启动时补算一次。"""
        rows = conn.execute("SELECT id, payload FROM jobs WHERE json_extract(payload,'$.salary_parsed') IS NULL AND trim(coalesce(json_extract(payload,'$.salary'),'')) != ''").fetchall()
        for row in rows:
            item = json.loads(row['payload'])
            item.update(self._salary_numbers(item.get('salary')))
            conn.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(item, ensure_ascii=False), row['id']))

    def _migrate_conversations(self, conn):
        columns = {row['name'] for row in conn.execute('PRAGMA table_info(conversations)')}
        for name, definition in (
            ('title', "TEXT NOT NULL DEFAULT ''"),
            ('created_at', "TEXT NOT NULL DEFAULT ''"),
            ('updated_at', "TEXT NOT NULL DEFAULT ''"),
            ('mode', "TEXT NOT NULL DEFAULT 'research'"),
            ('model', "TEXT NOT NULL DEFAULT ''"),
            ('llm_channel', "TEXT NOT NULL DEFAULT ''"),
            # 工具权限档位：confirm=逐次确认 autonomous=只读/白名单自动 full=全部自动；存量会话迁移为自主，兼容 auto_tools 现状。
            ('permission_mode', "TEXT NOT NULL DEFAULT 'autonomous'"),
        ):
            if name not in columns:
                conn.execute(f'ALTER TABLE conversations ADD COLUMN {name} {definition}')
        # Legacy global conversations bound agent_mode into the scope; modes are now switchable per conversation.
        for row in conn.execute('SELECT id,scope FROM conversations').fetchall():
            try:
                scope = json.loads(row['scope'])
            except ValueError:
                continue
            if scope.get('kind') == 'global' and 'agent_mode' in scope:
                scope.pop('agent_mode')
                conn.execute('UPDATE conversations SET scope=? WHERE id=?', (json.dumps(scope, sort_keys=True, ensure_ascii=False), row['id']))
        conn.execute("UPDATE conversations SET created_at=?, updated_at=? WHERE created_at='' OR updated_at=''", (now(), now()))

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        # WAL 下小事务不再每笔强制 fsync，批量保存岗位从分钟级降到秒级。
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def save_evidence(self, data, source="user_import"):
        with self.connection() as conn:
            return self._save_evidence(conn, data, source)

    def _save_evidence(self, conn, data, source="user_import"):
        item = {"title": "资料", "url": "", "company": "", "kind": "user_material", "text": "", "published_at": None, **data}
        item.pop("id", None)
        item["source"] = source
        item["content_hash"] = digest(item["text"])
        identity = digest(json.dumps([source, item["company"], item["url"], item["kind"], item["title"], item["published_at"], item["content_hash"]], ensure_ascii=False))
        # Manual provenance is part of identity: equal text from different jobs or notes
        # must not silently reuse another supplement's attribution.
        if item.get('original_job_id') or item.get('source_note'):
            identity = digest(json.dumps([identity, item.get('original_job_id'), item.get('source_note')], ensure_ascii=False))
        item.update(id="E-" + identity[:24], collected_at=now())
        conn.execute("INSERT OR IGNORE INTO evidence VALUES (?,?,?,?,?)", (item["id"], identity, item["company"], item["kind"], json.dumps(item, ensure_ascii=False)))
        # 与 save_job 同一口径：证据落库即登记其公司主体，资料库随材料生长（已绑码主体的名字不另起裸名行）。
        if str(item["company"]).strip():
            self._register_company(conn, item["company"])
        return json.loads(conn.execute("SELECT payload FROM evidence WHERE identity=?", (identity,)).fetchone()["payload"])

    def save_job(self, data, source):
        item = {"title": "", "company": "", "description": "", "location": "", "salary": "", "url": "", "tags": [], **data}
        item.update(self._salary_numbers(item["salary"]))
        key = item.get("external_id") or item.get("url") or json.dumps([item["title"], item["company"], item["location"]], ensure_ascii=False)
        item["id"] = "J-" + digest(source + ":" + str(key))[:24]
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT payload FROM jobs WHERE id=?', (item['id'],)).fetchone()
            previous = json.loads(row['payload']) if row else None
            if previous and previous.get('description_status') == 'complete' and item.get('description_status') != 'complete':
                for field in ('description', 'description_status', 'detail_collected_at', 'detail_source_url', 'detail_transport'):
                    if field in previous:
                        item[field] = previous[field]
            # 收藏标记是用户意图不是采集数据：重采集整包覆盖 payload 时必须幸存，
            # 否则一次日常刷新就把用户标过的岗位全部静默取消收藏。
            # 机会管线状态与跟进信息（2026-11-17/18）、去重标记（2026-11-19）同为用户意图，随收藏一起幸存。
            # 求职线标记（2026-11-22 P1）与平台投递溯源（2026-11-23）同理（2026-11-24 补入：此前漏了
            # pipeline_track，一次重采集就把「转型线」静默抹掉）。
            # 待决策结论（2026-12-12 批次 7B）：「不投」「稍后」同是用户意图，不进名单就会被一次
            # 日常刷新抹掉、岗位重新回到待决策队列顶部。
            if previous:
                for field in ('starred', 'starred_at', 'pipeline_status', 'pipeline_status_changed_at',
                              'pipeline_note', 'pipeline_due', 'pipeline_track', 'applied_at', 'applied_source',
                              'duplicate_of', 'decide', 'decide_until', 'decided_at'):
                    if field in previous:
                        item[field] = previous[field]
            item['platform_tags'] = list(dict.fromkeys(data.get('platform_tags', data.get('tags', []))))
            item['personal_tags'] = list((previous or {}).get('personal_tags', []))
            if previous and 'personal_tags' not in previous:
                item['personal_tags'] = list(previous.get('tags', []))
            item['tags'] = list(dict.fromkeys(item['platform_tags'] + item['personal_tags']))
            if previous and previous.get('description_source') == 'user':
                for field in ('description', 'description_status', 'description_source', 'description_source_note', 'manual_description_at', 'manual_description_evidence_id'):
                    if field in previous:
                        item[field] = previous[field]
            item.update(source=source, updated_at=now(), evidence_ids=[])
            # Every job revision retains a complete attributable snapshot.
            body = "\n".join([item["title"], item["company"], item["location"], item["salary"], (data.get("description", "") if item.get("description_source") == "user" else item["description"])])
            evidence = self._save_evidence(conn, dict(title=item["title"], company=item["company"], url=item["url"], kind="job_posting", text=body, published_at=item.get("published_at")), source)
            conn.execute("INSERT INTO jobs VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at", (item["id"], json.dumps(item, ensure_ascii=False), item["updated_at"]))
            conn.execute("INSERT OR IGNORE INTO job_evidence VALUES (?,?)", (item["id"], evidence["id"]))
            # 岗位/证据落库时顺带登记公司主体，公司资料库随采集生长。这里登记的是平台或用户
            # 给出的数据本体，不是查询参数，不违反「拼错的查询不留 companies 行」的读路径约定；
            # 也只登记存在、不做变体合并——错合并比漏登记更糟，合并仍由 reliability 流程的
            # credit_code 强键完成。空名不登记：那不是主体，只是缺失字段。
            # 名字已是某个已绑码主体的名/别名时不另起裸名行（_register_company，2026-12-11）。
            if str(item["company"]).strip():
                self._register_company(conn, item["company"])
        return self.job(item["id"])

    def link_evidence(self, job_id, evidence_id):
        with self.connection() as conn:
            conn.execute("INSERT OR IGNORE INTO job_evidence VALUES (?,?)", (job_id, evidence_id))

    def job(self, job_id):
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return None
            item = json.loads(row["payload"])
            item["evidence_ids"] = [r[0] for r in conn.execute("SELECT evidence_id FROM job_evidence WHERE job_id=? ORDER BY rowid", (job_id,))]
            return item

    def jobs(self, q="", location="", include_duplicates=False):
        # 全量读回是 compare/details-status/reliability 等重端点的底座：逐条 self.job() 是
        # 每行一次新连接的 N+1，几千份档案就是几千次连接。这里单连接两次查询等价替换。
        # 去重标记的重复项默认不进统计与回顾（主记录已代表）；需要看全量时显式传 include_duplicates。
        with self.connection() as conn:
            rows = conn.execute("SELECT payload FROM jobs ORDER BY updated_at DESC").fetchall()
            linked = {}
            for job_id, evidence_id in conn.execute("SELECT job_id, evidence_id FROM job_evidence ORDER BY rowid"):
                linked.setdefault(job_id, []).append(evidence_id)
            items = []
            for row in rows:
                item = json.loads(row["payload"])
                if not include_duplicates and item.get("duplicate_of"):
                    continue
                item["evidence_ids"] = linked.get(item["id"], [])
                items.append(item)
        return [item for item in items if q.casefold() in " ".join([item["title"], item["company"], item["description"]]).casefold() and location.casefold() in item["location"].casefold()]

    def evidence(self, company=None, q="", include_job_postings=True):
        with self.connection() as conn:
            rows = conn.execute("SELECT payload FROM evidence" + (" WHERE company=?" if company is not None else "") + " ORDER BY rowid DESC", (company,) if company is not None else ()).fetchall()
        items = [json.loads(r["payload"]) for r in rows]
        return [item for item in items if (include_job_postings or item["kind"] != "job_posting") and q.casefold() in (item["title"] + " " + item["text"]).casefold()]

    def job_evidence(self, job_id):
        with self.connection() as conn:
            rows = conn.execute("SELECT e.payload FROM evidence e JOIN job_evidence j ON e.id=j.evidence_id WHERE j.job_id=? ORDER BY e.rowid DESC", (job_id,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def get_evidence(self, evidence_id):
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM evidence WHERE id=?", (evidence_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def company_evidence(self, name, aliases=(), page=1, page_size=10):
        """实体口径的证据索引：本体与别名都算这家主体，只回元数据不回正文。

        正文一律按 evidence_id 走 get_evidence / project_read 读取，Agent 按需展开时才把全文拉进上下文。
        """
        names = sorted({name, *aliases})
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT payload FROM evidence WHERE company IN ({','.join('?' * len(names))}) ORDER BY rowid DESC",
                tuple(names)).fetchall()
        items = [json.loads(row["payload"]) for row in rows]
        total = len(items)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        keys = ("id", "title", "kind", "source", "url", "collected_at", "published_at")
        return dict(total=total, page=page, pages=pages,
                    evidence=[{key: item.get(key) for key in keys} for item in items[(page - 1) * page_size:page * page_size]])

    def resume(self):
        with self.connection() as conn:
            row = conn.execute("SELECT text,format,revision FROM resume WHERE id=1").fetchone()
            return dict(row) if row else dict(text="", format="text", revision=0)

    def save_resume(self, text, format):
        old = self.resume()
        revision = old["revision"] + int((old["text"], old["format"]) != (text, format))
        with self.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO resume VALUES (1,?,?,?)", (text, format, revision))
        return self.resume()

    # ---- 简历工坊：每次针对岗位的定制结果保存为一个可二次编辑的投递版本 ----

    _VERSION_COLUMNS = "id,title,job_id,company,job_title,jd_digest,base_text,markdown,template_id,notes,created_at,updated_at,pinned,typography"

    def list_resume_versions(self, job_id=None):
        """存档摘要（新→旧）；job_id 给定时只看绑定该岗位的版本。"""
        with self.connection() as conn:
            sql = "SELECT id,title,job_id,company,job_title,template_id,pinned,created_at,updated_at,length(markdown) AS characters FROM resume_versions"
            params = ()
            if job_id:
                sql += " WHERE job_id=?"
                params = (job_id,)
            rows = conn.execute(sql + " ORDER BY updated_at DESC", params).fetchall()
            return [dict(row, pinned=bool(row['pinned'])) for row in rows]

    def set_pinned_resume_version(self, version_id, pinned):
        """岗位级「评估用」标记：pin 时清除同岗位其他 pin（互斥），返回更新后整行；版本不存在返回 None。"""
        version = self.resume_version(version_id)
        if version is None:
            return None
        with self.connection() as conn:
            if pinned:
                conn.execute('UPDATE resume_versions SET pinned=0 WHERE job_id=? AND id!=?', (version['job_id'], version_id))
            conn.execute('UPDATE resume_versions SET pinned=? WHERE id=?', (int(pinned), version_id))
        return self.resume_version(version_id)

    def pinned_resume_version(self, job_id):
        """该岗位当前「评估用」的存档版本；未 pin 返回 None（调用方回退全局我的简历）。"""
        with self.connection() as conn:
            row = conn.execute("SELECT id,title,markdown,template_id,updated_at FROM resume_versions WHERE job_id=? AND pinned=1 ORDER BY updated_at DESC LIMIT 1", (job_id,)).fetchone()
        return dict(row) if row else None

    def resume_version(self, version_id):
        with self.connection() as conn:
            row = conn.execute(f"SELECT {self._VERSION_COLUMNS} FROM resume_versions WHERE id=?", (version_id,)).fetchone()
        if row is None:
            return None
        item = dict(row, pinned=bool(row['pinned']))
        try:
            item["notes"] = json.loads(item.get("notes") or "[]")
        except ValueError:
            item["notes"] = []
        try:
            item["typography"] = json.loads(item.get("typography") or "{}")
        except ValueError:
            item["typography"] = {}
        return item

    def save_resume_version(self, data):
        """带 id 更新既有版本，否则新建；更新时保留创建时间与 base_text 原快照。"""
        existing = self.resume_version(data["id"]) if data.get("id") else None
        timestamp = now()
        if existing:
            fields = {key: data[key] for key in ("title", "job_id", "company", "job_title", "jd_digest", "markdown", "template_id", "typography") if key in data}
            fields["notes"] = json.dumps(data.get("notes", existing["notes"]), ensure_ascii=False)
            if "typography" in fields:
                fields["typography"] = json.dumps(fields["typography"] if fields["typography"] is not None else {}, ensure_ascii=False)
            fields["updated_at"] = timestamp
            with self.connection() as conn:
                conn.execute(f"UPDATE resume_versions SET {','.join(key + '=?' for key in fields)} WHERE id=?", (*fields.values(), data["id"]))
            return self.resume_version(data["id"])
        item = dict(job_id="", company="", job_title="", jd_digest="", base_text="", notes=[], template_id="classic", typography={})
        item.update(data)
        item["notes"] = json.dumps(item["notes"], ensure_ascii=False)
        item["typography"] = json.dumps(item.get("typography") or {}, ensure_ascii=False)
        with self.connection() as conn:
            cursor = conn.execute(
                "INSERT INTO resume_versions (title,job_id,company,job_title,jd_digest,base_text,markdown,template_id,notes,created_at,updated_at,typography) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (item["title"], item["job_id"], item["company"], item["job_title"], item["jd_digest"], item["base_text"], item["markdown"], item["template_id"], item["notes"], timestamp, timestamp, item["typography"]),
            )
            version_id = cursor.lastrowid
        return self.resume_version(version_id)

    def delete_resume_version(self, version_id):
        with self.connection() as conn:
            cursor = conn.execute("DELETE FROM resume_versions WHERE id=?", (version_id,))
            return cursor.rowcount > 0

    # ── 个人资料库（2026-11-17）：完整版个人材料，与「我的简历」分离 ──
    # 简历因匹配度与篇幅常是阉割版；这里存完整的项目经历等工作材料，简历工坊优化时按需取材。
    # 条目是用户手写的第一手事实，不属于任何外部来源体系。

    @staticmethod
    def _profile_row(row):
        item = dict(row)
        try:
            item['tags'] = json.loads(item.get('tags') or '[]')
        except ValueError:
            item['tags'] = []
        item['enabled'] = bool(item.get('enabled'))
        return item

    def profile_entry(self, entry_id):
        with self.connection() as conn:
            row = conn.execute(
                'SELECT * FROM profile_entries WHERE id=? AND deleted_at IS NULL',
                (entry_id,)).fetchone()
        return None if row is None else self._profile_row(row)

    def profile_entries(self, enabled_only=False):
        """全量条目：按类别名内分组顺序（category, created_at）排列，前端按类别分组展示。"""
        # 软删过滤（批次 3 回收站）：deleted_at 非空即已进回收站，所有业务读路径不可见。
        clause = ' WHERE deleted_at IS NULL' + (' AND enabled=1' if enabled_only else '')
        with self.connection() as conn:
            rows = conn.execute(f'SELECT * FROM profile_entries{clause} ORDER BY category, created_at').fetchall()
        return [self._profile_row(row) for row in rows]

    def profile_entry_by_source(self, source):
        """按来源锚点取条目（笔记库 Agent 导入的幂等锚点）：没有就是 None。"""
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM profile_entries WHERE source=? AND deleted_at IS NULL', (source,)).fetchone()
        return None if row is None else self._profile_row(row)

    def save_profile_entry(self, data):
        """带 id 更新既有条目，否则新建；更新时保留创建时间，enabled 恒为 0/1 整数。"""
        timestamp = now()
        item = {**dict(category='project', title='', org='', period='', content='', tags=[], enabled=True, source=''), **data}
        if item.get('tags') is None:
            item['tags'] = []  # PATCH 未携带 tags 时保持空集，不让 None 进 json.dumps
        item['tags'] = json.dumps(list(dict.fromkeys(item['tags'])), ensure_ascii=False)
        item['enabled'] = 1 if item['enabled'] else 0
        with self.connection() as conn:
            if item.get('id') and self.profile_entry(item['id']):
                fields = {key: item[key] for key in ('category', 'title', 'org', 'period', 'content', 'tags', 'enabled', 'source')}
                fields['updated_at'] = timestamp
                conn.execute(f'UPDATE profile_entries SET {",".join(key + "=?" for key in fields)} WHERE id=?',
                             (*fields.values(), item['id']))
            else:
                item['id'] = 'P-' + uuid.uuid4().hex[:20]
                item['created_at'] = timestamp
                # 列名显式：迁移给表尾追加过 source 列，物理列序不再是建表顺序，位置插值会错位。
                conn.execute('INSERT INTO profile_entries (id,category,title,org,period,content,tags,enabled,source,created_at,updated_at) '
                             'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                             (item['id'], item['category'], item['title'], item['org'], item['period'],
                              item['content'], item['tags'], item['enabled'], item.get('source', ''),
                              item['created_at'], timestamp))
        return self.profile_entry(item['id'])

    def patch_profile_entry(self, entry_id, patch):
        """部分更新（启停开关等）：在已存条目上合并，缺省字段保持原值；条目不存在返回 None。"""
        existing = self.profile_entry(entry_id)
        if existing is None:
            return None
        base = {key: existing[key] for key in ('category', 'title', 'org', 'period', 'content', 'tags', 'enabled')}
        return self.save_profile_entry({**base, **patch, 'id': entry_id})

    def delete_profile_entry(self, entry_id):
        with self.connection() as conn:
            return conn.execute('DELETE FROM profile_entries WHERE id=?', (entry_id,)).rowcount > 0

    def soft_delete_profile_entry(self, entry_id):
        """软删（批次 3 回收站）：置 deleted_at，读路径统一过滤；恢复清标记。"""
        with self.connection() as conn:
            return conn.execute(
                'UPDATE profile_entries SET deleted_at=? WHERE id=? AND deleted_at IS NULL',
                (now(), entry_id)).rowcount > 0

    # ---- 模拟面试：场次 = 画像/材料/题单/进度的整体快照（payload JSON，jobs 同款模式） ----

    def save_interview_session(self, session):
        session = {**session, 'updated_at': now()}
        with self.connection() as conn:
            conn.execute('INSERT INTO interview_sessions (id,payload,updated_at) VALUES (?,?,?) '
                         'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at',
                         (session['id'], json.dumps(session, ensure_ascii=False), session['updated_at']))
        return session

    def interview_sessions(self, limit=100):
        """场次摘要（新→旧）：列表页只要标题与状态，不解析完整 payload 的材料与题单。"""
        with self.connection() as conn:
            rows = conn.execute("SELECT id, payload FROM interview_sessions WHERE json_extract(payload,'$.deleted_at') IS NULL ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            payload = json.loads(row['payload'])
            persona = payload.get('persona') or {}
            result.append(dict(id=row['id'], title=payload.get('title', '模拟面试'), company=payload.get('company', ''),
                               job_id=payload.get('job_id', ''), status=payload.get('status', 'planning'),
                               persona_name=persona.get('name', ''), round_label=persona.get('round_label', ''),
                               has_report=bool(payload.get('report')), created_at=payload.get('created_at', ''),
                               updated_at=payload.get('updated_at', '')))
        return result

    def get_interview_session(self, session_id):
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM interview_sessions WHERE id=? AND json_extract(payload,'$.deleted_at') IS NULL", (session_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def delete_interview_session(self, session_id):
        """软删（批次 3 回收站）：只标记 deleted_at，不做任何级联——对话与归因在
        彻底删除（purge）时才连带；恢复即回到列表，零丢失。"""
        return self._soft_delete_payload_row("interview_sessions", session_id)

    # ---- 面试备战计划（2026-11-24）：计划头 + 每日任务；归档不删除，历史打卡可回看 ----

    @staticmethod
    def _prep_plan_row(row):
        if row is None:
            return None
        item = dict(row)
        item['focus'] = json.loads(item.get('focus') or '[]')
        item['source_sessions'] = json.loads(item.get('source_sessions') or '[]')
        item['prefs'] = json.loads(item.get('prefs') or '{}')
        return item

    _PREP_PLAN_UPSERT = ('INSERT INTO prep_plans (id,status,days,start_date,end_date,created_from,focus,source_sessions,origin,diagnosis,prefs,conversation_id,created_at,updated_at) '
                         'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                         'status=excluded.status, days=excluded.days, start_date=excluded.start_date, end_date=excluded.end_date, '
                         'created_from=excluded.created_from, focus=excluded.focus, source_sessions=excluded.source_sessions, '
                         'origin=excluded.origin, diagnosis=excluded.diagnosis, prefs=excluded.prefs, conversation_id=excluded.conversation_id, '
                         'updated_at=excluded.updated_at')
    _PREP_TASK_INSERT = ('INSERT INTO prep_tasks (id,plan_id,day_index,date,kind,title,detail,topic,minutes,required,source,session_id,job_id,status,note,completed_at,created_at) '
                         'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)')

    @staticmethod
    def _prep_plan_params(plan):
        """显式列名参数：列序迁移后位置式插入会静默错位（项目已有教训）。"""
        item = {**plan, 'origin': plan.get('origin') or 'rules', 'diagnosis': plan.get('diagnosis') or '',
                'prefs': plan.get('prefs') or {}, 'conversation_id': plan.get('conversation_id') or '',
                'updated_at': now()}
        return item, (item['id'], item['status'], item['days'], item['start_date'], item['end_date'],
                      item['created_from'], json.dumps(item['focus'], ensure_ascii=False),
                      json.dumps(item['source_sessions'], ensure_ascii=False), item['origin'],
                      item['diagnosis'], json.dumps(item['prefs'], ensure_ascii=False),
                      item['conversation_id'], item['created_at'], item['updated_at'])

    @staticmethod
    def _prep_task_rows(tasks):
        stamp = now()
        return [dict(task, created_at=task.get('created_at') or stamp) for task in tasks]

    @classmethod
    def _prep_task_params(cls, rows):
        return [(row['id'], row['plan_id'], row['day_index'], row['date'], row['kind'], row['title'],
                 row['detail'], row['topic'], row['minutes'], row['required'], row['source'], row['session_id'],
                 row.get('job_id', ''), row['status'], row['note'], row['completed_at'], row['created_at'])
                for row in rows]

    def save_prep_plan(self, plan):
        item, params = self._prep_plan_params(plan)
        with self.connection() as conn:
            conn.execute(self._PREP_PLAN_UPSERT, params)
        return dict(item)  # focus/source_sessions 已经是列表，不需要再解一次 JSON

    def save_prep_plan_with_tasks(self, plan, tasks):
        """计划头与任务同一事务：任何一列写失败都不能留下 0 任务的空壳计划。"""
        item, plan_params = self._prep_plan_params(plan)
        task_params = self._prep_task_params(self._prep_task_rows(tasks))
        with self.connection() as conn:
            conn.execute(self._PREP_PLAN_UPSERT, plan_params)
            conn.executemany(self._PREP_TASK_INSERT, task_params)
        return dict(item)

    def get_prep_plan(self, plan_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM prep_plans WHERE id=?', (plan_id,)).fetchone()
        return self._prep_plan_row(row)

    def active_prep_plan(self):
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM prep_plans WHERE status='active' ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
        return self._prep_plan_row(row)

    def prep_plans(self, limit=10):
        with self.connection() as conn:
            rows = conn.execute('SELECT * FROM prep_plans ORDER BY created_at DESC, rowid DESC LIMIT ?', (limit,)).fetchall()
        return [self._prep_plan_row(row) for row in rows]

    def archive_prep_plans(self, except_id=None):
        """生成新计划前把其余 active 归档；同日幂等命中时不影响原计划。"""
        with self.connection() as conn:
            if except_id:
                return conn.execute("UPDATE prep_plans SET status='archived', updated_at=? WHERE status='active' AND id!=?", (now(), except_id)).rowcount
            return conn.execute("UPDATE prep_plans SET status='archived', updated_at=? WHERE status='active'", (now(),)).rowcount

    def archive_prep_plan(self, plan_id):
        with self.connection() as conn:
            return conn.execute("UPDATE prep_plans SET status='archived', updated_at=? WHERE id=? AND status='active'", (now(), plan_id)).rowcount > 0

    def save_prep_tasks(self, tasks):
        """一次事务批量落任务，避免 14×2 条任务产生多次 WAL 提交。"""
        params = self._prep_task_params(self._prep_task_rows(tasks))
        with self.connection() as conn:
            conn.executemany(self._PREP_TASK_INSERT, params)
        return len(params)

    def prep_tasks(self, plan_id):
        with self.connection() as conn:
            rows = conn.execute('SELECT * FROM prep_tasks WHERE plan_id=? ORDER BY day_index, kind, rowid', (plan_id,)).fetchall()
        return [dict(row) for row in rows]

    def prep_task(self, task_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM prep_tasks WHERE id=?', (task_id,)).fetchone()
        return dict(row) if row else None

    def prep_tasks_for_date(self, plan_id, date):
        with self.connection() as conn:
            rows = conn.execute('SELECT * FROM prep_tasks WHERE plan_id=? AND date=? ORDER BY kind, rowid', (plan_id, date)).fetchall()
        return [dict(row) for row in rows]

    def update_prep_task(self, task_id, status, note=None):
        """状态流转：done/skip 记完成时刻，reopen 清空；note 仅在传入时覆盖。"""
        task = self.prep_task(task_id)
        if task is None or status not in ('pending', 'done', 'skipped'):
            return None
        stamp = now() if status in ('done', 'skipped') else ''
        final_note = task['note'] if note is None else note
        with self.connection() as conn:
            conn.execute('UPDATE prep_tasks SET status=?, note=?, completed_at=? WHERE id=?',
                         (status, final_note[:500], stamp, task_id))
        return self.prep_task(task_id)

    def edit_prep_task(self, task_id, fields):
        """字段级修改（对话调整用）：白名单列显式拼 SET，其余字段一律拒绝。"""
        allowed = ('title', 'detail', 'minutes', 'kind', 'date', 'day_index', 'required', 'topic')
        sets = [(name, fields[name]) for name in allowed if name in fields]
        if not sets:
            return self.prep_task(task_id)
        sql = 'UPDATE prep_tasks SET ' + ', '.join(f'{name}=?' for name, _ in sets) + ' WHERE id=?'
        with self.connection() as conn:
            conn.execute(sql, [value for _, value in sets] + [task_id])
        return self.prep_task(task_id)

    def delete_prep_task(self, task_id):
        with self.connection() as conn:
            return conn.execute('DELETE FROM prep_tasks WHERE id=?', (task_id,)).rowcount > 0

    # ---- 真实面试逐字稿：导入 → 标注 → 复盘（payload JSON 快照，interview_sessions 同款模式） ----

    def save_interview_transcript(self, transcript):
        transcript = {**transcript, 'updated_at': now()}
        with self.connection() as conn:
            conn.execute('INSERT INTO interview_transcripts (id,payload,updated_at) VALUES (?,?,?) '
                         'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at',
                         (transcript['id'], json.dumps(transcript, ensure_ascii=False), transcript['updated_at']))
        return transcript

    def interview_transcripts(self, limit=100):
        """逐字稿摘要（新→旧）：列表页只要岗位锚点与状态，不解析完整 payload 的段落与报告。"""
        with self.connection() as conn:
            rows = conn.execute("SELECT id, payload FROM interview_transcripts WHERE json_extract(payload,'$.deleted_at') IS NULL ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            payload = json.loads(row['payload'])
            result.append(dict(id=row['id'], job_id=payload.get('job_id', ''), job_title=payload.get('job_title', ''),
                               company=payload.get('company', ''), status=payload.get('status', 'imported'),
                               segment_count=len(payload.get('segments') or []), has_report=bool(payload.get('report')),
                               created_at=payload.get('created_at', ''), updated_at=payload.get('updated_at', '')))
        return result

    def get_interview_transcript(self, transcript_id):
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM interview_transcripts WHERE id=? AND json_extract(payload,'$.deleted_at') IS NULL", (transcript_id,)).fetchone()
        return json.loads(row['payload']) if row else None

    def delete_interview_transcript(self, transcript_id):
        """软删（批次 3 回收站）：归档级联在彻底删除时才发生。"""
        return self._soft_delete_payload_row("interview_transcripts", transcript_id)

    # ---- 面经：抖音面试经验视频（payload JSON 快照，interview_transcripts 同款模式） ----

    def save_interview_experience(self, experience):
        experience = {**experience, 'updated_at': now()}
        with self.connection() as conn:
            conn.execute('INSERT INTO interview_experiences (id,payload,updated_at) VALUES (?,?,?) '
                         'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at',
                         (experience['id'], json.dumps(experience, ensure_ascii=False), experience['updated_at']))
        return experience

    def interview_experiences(self, limit=200):
        """面经摘要（新→旧）：列表页只要来源锚点与状态，不解析完整 payload 的逐字稿与分析。"""
        with self.connection() as conn:
            rows = conn.execute("SELECT id, payload FROM interview_experiences WHERE json_extract(payload,'$.deleted_at') IS NULL ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            payload = json.loads(row['payload'])
            result.append(dict(id=row['id'], aweme_id=payload.get('aweme_id', ''), source=payload.get('source', 'douyin'),
                               keyword=payload.get('keyword', ''), job_id=payload.get('job_id', ''),
                               company=payload.get('company', ''), role=payload.get('role', ''),
                               title=payload.get('title', ''), author=payload.get('author', ''),
                               url=payload.get('url', ''), kind=payload.get('kind', ''),
                               duration_sec=payload.get('duration_sec', 0),
                               digg_count=payload.get('digg_count', 0), status=payload.get('status', 'discovered'),
                               error=payload.get('error', ''), mode=payload.get('mode', ''),
                               has_analysis=bool(payload.get('analysis')), created_at=payload.get('created_at', ''),
                               updated_at=payload.get('updated_at', '')))
        return result

    def get_interview_experience(self, experience_id):
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM interview_experiences WHERE id=? AND json_extract(payload,'$.deleted_at') IS NULL", (experience_id,)).fetchone()
        return json.loads(row['payload']) if row else None

    def experience_by_aweme(self, aweme_id):
        """幂等闸：同一抖音视频在库里只留一条面经记录。"""
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM interview_experiences WHERE json_extract(payload, \'$.aweme_id\')=? AND json_extract(payload,\'$.deleted_at\') IS NULL", (str(aweme_id),)).fetchone()
        return json.loads(row['payload']) if row else None

    def experiences_matching(self, company, job_title):
        """出题注入查询：done 状态、按公司名（互为子串）或岗位词交集匹配，新→旧。

        数据量级是个位数到几十条，全量扫描 payload 后内存过滤即可，不值得加索引。
        """
        company_key = (company or '').strip().casefold()
        title_key = (job_title or '').strip().casefold()
        title_tokens = {token for token in re.split(r'[\s/·、，,（）()\-]+', title_key) if len(token) >= 2}
        with self.connection() as conn:
            rows = conn.execute("SELECT payload FROM interview_experiences WHERE json_extract(payload,'$.deleted_at') IS NULL ORDER BY updated_at DESC").fetchall()
        matched = []
        for row in rows:
            payload = json.loads(row['payload'])
            if payload.get('status') != 'done':
                continue
            rec_company = (payload.get('company') or '').strip().casefold()
            rec_words = ' '.join(filter(None, [payload.get('company', ''), payload.get('role', ''),
                                               payload.get('keyword', ''), payload.get('title', '')])).casefold()
            hit = bool(company_key and rec_company and (company_key in rec_company or rec_company in company_key))
            if not hit and title_tokens:
                hit = sum(1 for token in title_tokens if token in rec_words) >= max(1, len(title_tokens) // 2)
            if hit:
                matched.append(payload)
        return matched

    def delete_interview_experience(self, experience_id):
        """软删（批次 3 回收站）：媒体文件级联在彻底删除时才发生。"""
        return self._soft_delete_payload_row("interview_experiences", experience_id)

    # ---- 回收站（2026-12-06 批次 3 D6 尾项）：内容资产删除=标记 30 天后悔期 ----
    # 四张表里三张是 payload JSON 快照（deleted_at 写进 payload），profile_entries
    # 走 deleted_at 列。软删不做任何级联；级联（对话/归因/媒体文件）在 purge 时才发生。

    _RECYCLE_PAYLOAD_TABLES = ('interview_sessions', 'interview_transcripts', 'interview_experiences')
    _RECYCLE_KINDS = {
        'interview_session': ('interview_sessions', 'title', '面试场次'),
        'interview_transcript': ('interview_transcripts', 'job_title', '面试逐字稿'),
        'interview_experience': ('interview_experiences', 'company', '面经'),
        'profile_entry': ('profile_entries', 'title', '资料条目'),
    }

    def _soft_delete_payload_row(self, table, row_id):
        with self.connection() as conn:
            row = conn.execute(f'SELECT payload FROM {table} WHERE id=?', (row_id,)).fetchone()
            if row is None:
                return False
            payload = json.loads(row['payload'])
            if payload.get('deleted_at'):
                return True  # 已在回收站：幂等成功
            payload['deleted_at'] = now()
            conn.execute(f'UPDATE {table} SET payload=?, updated_at=? WHERE id=?',
                         (json.dumps(payload, ensure_ascii=False), now(), row_id))
            return True

    def soft_delete_interview_transcript(self, transcript_id):
        return self._soft_delete_payload_row('interview_transcripts', transcript_id)

    def soft_delete_interview_experience(self, experience_id):
        return self._soft_delete_payload_row('interview_experiences', experience_id)

    def recycle_bin(self):
        """回收站清单（新→旧）：四类内容资产里带软删标记的条目。"""
        items = []
        with self.connection() as conn:
            for table in self._RECYCLE_PAYLOAD_TABLES:
                kind = next(key for key, (t, _, _) in self._RECYCLE_KINDS.items() if t == table)
                for row in conn.execute(
                        f"SELECT id, payload FROM {table} WHERE json_extract(payload,'$.deleted_at') IS NOT NULL "
                        f"ORDER BY json_extract(payload,'$.deleted_at') DESC"):
                    payload = json.loads(row['payload'])
                    items.append(dict(kind=kind, id=row['id'], title=payload.get('title', '')
                                      or payload.get('job_title', '') or payload.get('company', '') or '未命名',
                                      deleted_at=payload.get('deleted_at', '')))
            rows = conn.execute(
                'SELECT id, title, deleted_at FROM profile_entries WHERE deleted_at IS NOT NULL '
                'ORDER BY deleted_at DESC').fetchall()
        for row in rows:
            items.append(dict(kind='profile_entry', id=row['id'], title=row['title'],
                              deleted_at=row['deleted_at']))
        items.sort(key=lambda item: item['deleted_at'], reverse=True)
        return items

    def restore_recycle_item(self, kind, item_id):
        """从回收站恢复：清掉软删标记，条目原样回到业务列表。"""
        if kind == 'profile_entry':
            with self.connection() as conn:
                return conn.execute(
                    'UPDATE profile_entries SET deleted_at=NULL WHERE id=? AND deleted_at IS NOT NULL',
                    (item_id,)).rowcount > 0
        table = self._RECYCLE_KINDS.get(kind, (None,))[0]
        if table is None:
            raise ValueError('未知的回收站条目类型')
        with self.connection() as conn:
            row = conn.execute(f'SELECT payload FROM {table} WHERE id=?', (item_id,)).fetchone()
            if row is None:
                return False
            payload = json.loads(row['payload'])
            if not payload.get('deleted_at'):
                return True  # 本就活着：幂等成功
            payload.pop('deleted_at', None)
            conn.execute(f'UPDATE {table} SET payload=? WHERE id=?',
                         (json.dumps(payload, ensure_ascii=False), item_id))
            return True

    def purge_recycle_item(self, kind, item_id):
        """彻底删除：硬删 + 该类条目的全部级联（软删时没动的东西在这里清零）。"""
        if kind == 'profile_entry':
            with self.connection() as conn:
                return conn.execute('DELETE FROM profile_entries WHERE id=?', (item_id,)).rowcount > 0
        table = self._RECYCLE_KINDS.get(kind, (None,))[0]
        if table is None:
            raise ValueError('未知的回收站条目类型')
        media_path = None
        with self.connection() as conn:
            if kind == 'interview_session':
                # 连带：场次对话 + 失败博物馆归档（与旧 DELETE 端点级联一致）
                conn.execute("DELETE FROM conversations WHERE json_extract(scope,'$.kind')='interview' "
                             "AND json_extract(scope,'$.session_id')=?", (item_id,))
                conn.execute('DELETE FROM interview_attributions WHERE session_id=?', (item_id,))
            elif kind == 'interview_transcript':
                conn.execute('DELETE FROM interview_attributions WHERE session_id=?', (item_id,))
            elif kind == 'interview_experience':
                row = conn.execute('SELECT payload FROM interview_experiences WHERE id=?', (item_id,)).fetchone()
                if row is not None:
                    media_path = (json.loads(row['payload']).get('media_path') or '').strip()
            deleted = conn.execute(f'DELETE FROM {table} WHERE id=?', (item_id,)).rowcount > 0
        if deleted and kind == 'interview_experience' and media_path:
            # 媒体缓存随记录清理；相对路径限定在数据目录内，防异常 payload 越界。
            try:
                target = (self.data_dir / media_path).resolve()
                target.relative_to(self.data_dir.resolve())
                target.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
        return deleted

    def purge_expired_recycle(self, days=30):
        """启动清扫（实例感知守卫内调用）：超过后悔期的软删条目彻底删除。"""
        from datetime import datetime, timedelta, timezone
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        purged = 0
        for item in self.recycle_bin():
            if item['deleted_at'] and item['deleted_at'] < cutoff:
                try:
                    purged += 1 if self.purge_recycle_item(item['kind'], item['id']) else 0
                except (ValueError, OSError):
                    continue  # 单条失败不阻断清扫
        return purged

    def save_report(self, report):
        with self.connection() as conn:
            conn.execute("INSERT INTO reports VALUES (?,?,?,?)", (str(uuid.uuid4()), report["job_id"], now(), json.dumps(report, ensure_ascii=False)))

    def list_reports(self, job_id):
        """评估报告摘要（新→旧，created_at 同秒按写入序）+ 最近一份完整报告；查无则 ([], None)。"""
        with self.connection() as conn:
            rows = conn.execute('SELECT id, created_at, payload FROM reports WHERE job_id = ? ORDER BY created_at DESC, rowid DESC', (job_id,)).fetchall()
        summaries = []
        for row in rows:
            payload = json.loads(row['payload'])
            summaries.append(dict(id=row['id'], created_at=row['created_at'], method=payload.get('method'), score=payload.get('score')))
        return summaries, (json.loads(rows[0]['payload']) if rows else None)

    def count_reports_since(self, day_prefix):
        """某日前缀（UTC 日期）以来已落评估报告总数：标星即评估的每日上限护栏。

        按 UTC 日前缀近似——护栏防的是误触发的调用洪水，不是精确计费配额；
        量级评估：每份报告一行，count 走全表也可忽略。"""
        with self.connection() as conn:
            return conn.execute('SELECT count(*) FROM reports WHERE substr(created_at,1,10) >= ?',
                                (day_prefix,)).fetchone()[0]

    def get_report(self, job_id, report_id):
        with self.connection() as conn:
            row = conn.execute('SELECT payload FROM reports WHERE job_id = ? AND id = ?', (job_id, report_id)).fetchone()
        return json.loads(row['payload']) if row else None

    def update_report(self, report_id, payload):
        with self.connection() as conn:
            conn.execute('UPDATE reports SET payload=? WHERE id=?', (json.dumps(payload, ensure_ascii=False), report_id))

    # ---- 求职偏好：category='preference' 的资料条目，启用即注入评估管线作已确认事实 ----

    def preference_statements(self):
        """启用的求职偏好条目 → 评估管线的已确认事实（id+statement 口径，与简历解析事实同形）。"""
        return [{'id': item['id'], 'statement': item['content']}
                for item in self.profile_entries(enabled_only=True) if item['category'] == 'preference']

    # ---- 需求状态手动改判：按岗位 + jd_quote 摘要记忆，重评自动沿用 ----

    def save_override(self, job_id, quote_digest, status, note=''):
        with self.connection() as conn:
            conn.execute('INSERT INTO requirement_overrides (job_id, quote_digest, status, note, updated_at) VALUES (?,?,?,?,?) '
                         'ON CONFLICT(job_id, quote_digest) DO UPDATE SET status=excluded.status, note=excluded.note, updated_at=excluded.updated_at',
                         (job_id, quote_digest, status, note, now()))

    def list_overrides(self, job_id):
        with self.connection() as conn:
            rows = conn.execute('SELECT quote_digest, status, note FROM requirement_overrides WHERE job_id=?', (job_id,)).fetchall()
        return {row['quote_digest']: dict(status=row['status'], note=row['note']) for row in rows}

    def report_job_ids(self):
        """有评估报告的岗位 id 集合：回填/批量评估的「没评过」闸一次查询，不逐岗问。"""
        with self.connection() as conn:
            return {row[0] for row in conn.execute('SELECT DISTINCT job_id FROM reports')}

    def task(self, task_id):
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM tasks WHERE id=?", (task_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def create_task(self, source, query, **extra):
        # extra：落在任务体上的附加标记（如自动预消化的 auto=True），不影响既有读取方。
        task = dict(id="T-" + uuid.uuid4().hex, source=source, query=query, status="running", message="采集中", created_at=now(), count=0, **extra)
        self.update_task(task)
        return task

    def update_task(self, task):
        # 任务耗时补齐（2026-12-11 易用性批次 2）：每次落盘都盖 updated_at，终态任务的
        # updated_at − created_at 即耗时（此前 57% 的任务没有 updated_at，算不出耗时；排队等浏览器
        # 的时间也由此可查）。queue_position 是排队中的瞬态字段（browser_queue 写入）：任务一离开
        # running 就不再带着它，免得终态记录里残留一个过期位次。
        if task.get('status') != 'running':
            task.pop('queue_position', None)
        task['updated_at'] = now()
        with self.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO tasks VALUES (?,?)", (task["id"], json.dumps(task, ensure_ascii=False)))

    def tasks(self):
        with self.connection() as conn:
            return [json.loads(row[0]) for row in conn.execute("SELECT payload FROM tasks ORDER BY rowid DESC LIMIT 100")]

    def active_task_count(self, query):
        """同一关键词（公司名）下在途（running / pending）的任务数。

        自动预消化的去重闸（2026-12-11 批次 4）：这家公司已有检索 / 信号任务在跑或排队，
        就不再起第二批。重启遗留的 running 任务由启动清扫标为中断，不会把去重闸永久堵死。"""
        with self.connection() as conn:
            return conn.execute("SELECT count(*) FROM tasks WHERE json_extract(payload,'$.query')=? "
                                "AND json_extract(payload,'$.status') IN ('running','pending')", (query,)).fetchone()[0]

    def count_auto_research_since(self, prefix):
        """某时间前缀（UTC，小时 'YYYY-MM-DDTHH' 或日期 'YYYY-MM-DD'）以来自动预消化发起的
        一键完备批次数——每批恰有一条带 auto 标记的重算任务，按它计数。与 count_reports_since
        同一口径：护栏防的是触发洪水，不是精确配额。"""
        with self.connection() as conn:
            # tasks 表只有 id / payload 两列，时间戳在任务体里。
            return conn.execute("SELECT count(*) FROM tasks WHERE json_extract(payload,'$.auto')=1 "
                                "AND json_extract(payload,'$.source')='reliability_compute' "
                                "AND substr(json_extract(payload,'$.created_at'),1,?)>=?",
                                (len(prefix), prefix)).fetchone()[0]

    def auto_research_in_flight(self):
        """在途（重算任务还在 running）的自动预消化批次数：补位循环同一时刻只放一批。"""
        with self.connection() as conn:
            return conn.execute("SELECT count(*) FROM tasks WHERE json_extract(payload,'$.auto')=1 "
                                "AND json_extract(payload,'$.source')='reliability_compute' "
                                "AND json_extract(payload,'$.status')='running'").fetchone()[0]

    def researched_companies_since(self, completed_since, failed_since=''):
        """近期检索过的公司名集合——自动预消化的新鲜度口径。

        completed_since（ISO，UTC）以来跑完过一键完备（重算任务 completed，手动 / 自动发起都算）的
        公司算新鲜；failed_since 以来失败过的也算近期试过（给失败一个短冷却，免得一家注定失败的
        公司每个补位周期都被重试、白白占用限速额度）。按任务判而不是按报告的 computed_at：自动
        路径会先用手头材料把报告算一遍，报告刚更新不等于外部检索做过。"""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT json_extract(payload,'$.query') AS company, json_extract(payload,'$.status') AS status, "
                "json_extract(payload,'$.created_at') AS created_at FROM tasks "
                "WHERE json_extract(payload,'$.source')='reliability_compute' "
                "AND json_extract(payload,'$.created_at')>=?", (min(completed_since, failed_since),)).fetchall()
        fresh = set()
        for row in rows:
            if (row['status'] == 'completed' and row['created_at'] >= completed_since) or \
                    (row['status'] == 'failed' and failed_since and row['created_at'] >= failed_since):
                fresh.add(str(row['company'] or '').strip())
        return fresh

    def starred_companies(self, skip=frozenset()):
        """管理篮子（已收藏；给管线状态会自动收藏）里的公司名，最近更新的在前；skip 里的不返回。
        去重标记的重复项不算。自动预消化的补位查询：篮子里还有哪些公司的参考没备好。"""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT json_extract(payload,'$.company') AS company, max(updated_at) AS touched "
                "FROM jobs WHERE json_extract(payload,'$.duplicate_of') IS NULL "
                "AND json_extract(payload,'$.starred')=1 GROUP BY json_extract(payload,'$.company')").fetchall()
        order = {}
        for row in rows:
            name = str(row['company'] or '').strip()
            if name and name not in skip:
                order[name] = max(order.get(name, ''), row['touched'] or '')
        return [name for name, _ in sorted(order.items(), key=lambda item: item[1], reverse=True)]

    @staticmethod
    def _job_filters(q='', location='', source='', salary_min=None, salary_max=None, starred=False, pipeline_status=''):
        """薪资区间按重叠判定：只要岗位月薪范围与给定区间有交集就算命中，面议/年薪等无法解析的岗位自然落选。

        去重标记（2026-11-19）的重复项一律不进列表：它们是同一岗位的次要记录，主记录已代表；
        详情按 id 直读仍可见（那里能看到「与 X 视为同一岗位」并拆开）。"""
        where, params = ["json_extract(payload,'$.duplicate_of') IS NULL"], []
        if q:
            where.append("instr(lower(json_extract(payload,'$.title') || ' ' || json_extract(payload,'$.company') || ' ' || json_extract(payload,'$.description')),lower(?)) > 0")
            params.append(q)
        if location:
            where.append("instr(lower(json_extract(payload,'$.location')),lower(?)) > 0")
            params.append(location)
        if source:
            where.append("json_extract(payload,'$.source')=?")
            params.append(source)
        if salary_min is not None:
            where.append("json_extract(payload,'$.salary_monthly_max')>=?")
            params.append(salary_min)
        if salary_max is not None:
            where.append("json_extract(payload,'$.salary_monthly_min')<=?")
            params.append(salary_max)
        if starred:
            # JSON true 经 json_extract 折算成 1：只认显式收藏，旧行（字段缺失=NULL）与已取消（false=0）都不算。
            where.append("json_extract(payload,'$.starred')=1")
        # 机会管线（2026-11-17）：'tracked' 是全部在管岗位，其余按状态精确匹配；空串不过滤。
        if pipeline_status == 'tracked':
            where.append("json_extract(payload,'$.pipeline_status') IS NOT NULL")
        elif pipeline_status:
            where.append("json_extract(payload,'$.pipeline_status')=?")
            params.append(pipeline_status)
        return where, params

    def job_ids(self, q='', location='', source='', salary_min=None, salary_max=None, starred=False, limit=20000, pipeline_status=''):
        """供“选择筛选结果全部”：同一套筛选条件返回全部命中 id。"""
        where, params = self._job_filters(q, location, source, salary_min, salary_max, starred, pipeline_status)
        clause = ' WHERE ' + ' AND '.join(where) if where else ''
        with self.connection() as conn:
            total = conn.execute('SELECT count(*) FROM jobs' + clause, params).fetchone()[0]
            rows = conn.execute('SELECT id FROM jobs' + clause + ' ORDER BY updated_at DESC, id DESC LIMIT ?', [*params, limit]).fetchall()
        return [row['id'] for row in rows], total

    def update_jobs(self, ids, patch):
        """批量规范化字段（地点/薪资/标签/收藏/管线状态与跟进信息）。原位改 payload：id 不重排、不新增证据快照。

        管线状态（2026-11-17）与收藏共用一个篮子：给未收藏岗位设状态会自动收藏（进入管理视图）；
        取消收藏时管线状态一并清掉（离开篮子即离开管线）。'' 表示显式移出管线。
        跟进信息（2026-11-18）：note/due 独立于状态可改（清空状态/取消收藏时连带清掉），
        '' 显式清空、缺省不动。求职线（2026-11-22 P1）：main/shift 双轨标记，同 note/due 语义。
        待决策结论（2026-12-12 批次 7B）：decide='no'（不投）/ 'later'（稍后，decide_until 到期回队列），
        '' 撤销；标星或给状态（去投）时连带清掉——岗位已经离开待决策。"""
        fields = {key: patch[key] for key in ('location', 'salary', 'tags', 'starred', 'pipeline_status',
                                              'pipeline_note', 'pipeline_due', 'pipeline_track',
                                              'decide', 'decide_days') if key in patch}
        if not fields:
            return 0
        from . import decide_queue
        updated = 0
        # 整批单事务（2026-11-28 审计 P1-5）：此前逐岗位开连接起事务，N 条 = N 次写库
        # 往返，且批内部分失败会留下半更新状态；批量语义本就该 all-or-nothing。
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for job_id in dict.fromkeys(ids):
                row = conn.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
                item = json.loads(row['payload']) if row else None
                if item is None:
                    continue
                # 事件流锚点：先记旧状态再动 payload——下面的 update 顺序里 pipeline_status 会被先行覆盖。
                previous_status = str(item.get('pipeline_status') or '')
                if 'tags' in fields:
                    item.setdefault('platform_tags', [])
                    item['personal_tags'] = list(dict.fromkeys(fields['tags']))
                item.update({key: value for key, value in fields.items()
                             if key not in ('tags', 'pipeline_note', 'pipeline_due', 'pipeline_track',
                                            'decide', 'decide_days')})
                if 'tags' in fields:
                    item['tags'] = list(dict.fromkeys(item['platform_tags'] + item['personal_tags']))
                # 跟进信息/求职线：空串显式清空（键整个移除），缺省不动。
                for key in ('pipeline_note', 'pipeline_due', 'pipeline_track'):
                    if key in fields:
                        if fields[key]:
                            item[key] = fields[key]
                        else:
                            item.pop(key, None)
                if fields.get('starred'):
                    item['starred_at'] = now()
                elif 'starred' in fields:
                    item.pop('starred_at', None)
                    # 取消收藏即移出管线：状态、变化时间与跟进信息跟着清掉，避免留下不可见的幽灵跟踪。
                    for key in ('pipeline_status', 'pipeline_status_changed_at', 'pipeline_note', 'pipeline_due', 'pipeline_track'):
                        item.pop(key, None)
                if fields.get('pipeline_status') == '':
                    for key in ('pipeline_status', 'pipeline_status_changed_at', 'pipeline_note', 'pipeline_due', 'pipeline_track'):
                        item.pop(key, None)
                elif fields.get('pipeline_status'):
                    item['pipeline_status'] = fields['pipeline_status']
                    item['pipeline_status_changed_at'] = now()
                    if not item.get('starred'):
                        item['starred'] = True
                        item['starred_at'] = now()
                # 待决策结论：标星 / 给状态说明岗位已经去投或进了管线，结论一并清掉（两者同批传时以去投为准）。
                left_queue = bool(fields.get('starred')) or bool(fields.get('pipeline_status'))
                decision = '' if left_queue else fields.get('decide')
                if decision == '':
                    for key in ('decide', 'decide_until', 'decided_at'):
                        item.pop(key, None)
                elif decision:
                    item['decide'] = decision
                    item['decided_at'] = now()
                    if decision == 'later':
                        days = max(1, min(decide_queue.DECIDE_MAX_DAYS,
                                          int(fields.get('decide_days') or decide_queue.DECIDE_SNOOZE_DAYS)))
                        item['decide_until'] = decide_queue.snooze_until(business_today(), days)
                    else:
                        item.pop('decide_until', None)
                if 'salary' in fields:
                    item.update(self._salary_numbers(item['salary']))
                item['evidence_ids'] = []
                item['updated_at'] = now()
                conn.execute('UPDATE jobs SET payload=?, updated_at=? WHERE id=?', (json.dumps(item, ensure_ascii=False), item['updated_at'], job_id))
                # 状态事件流（2026-11-22）：任何路径造成的状态变化（换状态、显式移出、取消收藏连带清状态）
                # 都落一条事件，漏斗转化率与推进周期只认事件；to_status='' 表示离开管线。
                final_status = str(item.get('pipeline_status') or '')
                if final_status != previous_status:
                    conn.execute('INSERT INTO job_pipeline_events (job_id,from_status,to_status,created_at) VALUES (?,?,?,?)',
                                 (job_id, previous_status, final_status, now()))
                updated += 1
        return updated

    @staticmethod
    def _applied_stamp(applied_at):
        """平台投递时刻的合法性闸：返回 (时刻, 是否平台给的)。

        解析不了、早得离谱、晚于现在（时钟/脏数据）一律按现在记并标为「未知」——未知时刻只用于
        新落的事件，绝不拿「现在」去改写库里已有的「已投递」事件。
        """
        try:
            moment = datetime.fromisoformat(str(applied_at or ''))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            if datetime(2010, 1, 1, tzinfo=timezone.utc) <= moment <= datetime.now(timezone.utc) + timedelta(minutes=5):
                return moment.isoformat(), True
        except (TypeError, ValueError):
            pass
        return now(), False

    def sync_applied(self, records, source='boss'):
        """平台投递记录回填（2026-11-23）：Boss「已投递」同步的唯一落库出口。

        records = [(job_id, applied_at)]，applied_at 是平台记录的投递时刻（ISO，'' = 未知，按现在记）。
        状态只升不降、时间以平台为准：
        - 无状态/意向 → 已投递（自动收藏，与 update_jobs 同语义）。状态变化时间记真实投递时刻——
          跟进提醒该按「投递了几天」算，不是按「哪天导入的」算；
        - 已投递/面试中/Offer/归档 → 状态不动。平台数据只到「发了简历」这一步，用户手工推进的
          面试/Offer 与主动归档是更晚的事实，不能被平台数据拉回已投递；但补一条回溯的「已投递」
          事件，漏斗分母（曾到达已投递）与推进周期才算得到这批岗位；
        - 库里已有「已投递」事件且平台给了时刻 → 首条事件对齐平台时刻（纠正手工标记的时间）。
        不走 save_job：那是整包覆盖；状态回填只改状态位，档案正文、跟进信息与证据快照原样保留。
        """
        changed = kept = archived = events = 0
        changed_ids = []
        # 整批单事务（2026-11-28 审计 P1-5）：同步一批投递记录原子落库，中断不留半批。
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for job_id, applied_at in records:
                stamp, known = self._applied_stamp(applied_at)
                row = conn.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
                if row is None:
                    continue
                item = json.loads(row['payload'])
                previous = str(item.get('pipeline_status') or '')
                item['applied_at'] = stamp
                item['applied_source'] = source
                if previous in ('', 'interested'):
                    item['pipeline_status'] = 'applied'
                    item['pipeline_status_changed_at'] = stamp
                    if not item.get('starred'):
                        item['starred'] = True
                        item['starred_at'] = now()
                    changed += 1
                    changed_ids.append(job_id)
                elif previous == 'archived':
                    archived += 1
                else:
                    kept += 1
                # 首条「已投递」事件：没有就补一条回溯事件；有且平台给了时刻就对齐（未知时刻不动历史）。
                event = conn.execute("SELECT id, created_at FROM job_pipeline_events WHERE job_id=? AND to_status='applied' "
                                     "ORDER BY created_at, id LIMIT 1", (job_id,)).fetchone()
                if event is None:
                    conn.execute('INSERT INTO job_pipeline_events (job_id,from_status,to_status,created_at) VALUES (?,?,?,?)',
                                 (job_id, previous if previous in ('', 'interested') else '', 'applied', stamp))
                    events += 1
                elif known and event['created_at'] != stamp:
                    conn.execute('UPDATE job_pipeline_events SET created_at=? WHERE id=?', (stamp, event['id']))
                    events += 1
                item['updated_at'] = now()
                conn.execute('UPDATE jobs SET payload=?, updated_at=? WHERE id=?',
                             (json.dumps(item, ensure_ascii=False), item['updated_at'], job_id))
        # changed_ids：本次新标成已投递的岗位——「已投递即补齐求职参考」只对这批触发，
        # 状态没动的（已是已投递 / 更后阶段）不重复发起（2026-12-11 批次 4）。
        return {'changed': changed, 'kept': kept, 'archived': archived, 'events': events,
                'changed_ids': changed_ids}

    def delete_jobs(self, ids):
        """连同岗位的专属证据、报告与岗位对话一并删除；多岗位共享的公司证据保留。"""
        ids = list(dict.fromkeys(ids))
        if not ids:
            return 0
        marks = ','.join('?' for _ in ids)
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = [row['id'] for row in conn.execute(f'SELECT id FROM jobs WHERE id IN ({marks})', ids).fetchall()]
            if not existing:
                return 0
            marks = ','.join('?' for _ in existing)
            exclusive = [row['evidence_id'] for row in conn.execute(
                f'SELECT evidence_id FROM job_evidence WHERE job_id IN ({marks}) '
                f'EXCEPT SELECT evidence_id FROM job_evidence WHERE job_id NOT IN ({marks})', existing + existing).fetchall()]
            conn.execute(f'DELETE FROM job_evidence WHERE job_id IN ({marks})', existing)
            conn.execute(f'DELETE FROM reports WHERE job_id IN ({marks})', existing)
            # 外键子表手工级联（2026-11-27）：行级改判、管线事件流、触达话术版本都 REFERENCES
            # jobs(id)，而连接开着 foreign_keys=ON——漏删任何一张，删过管线状态的岗位就整笔
            # 回滚报 FOREIGN KEY constraint failed。
            for table in ('requirement_overrides', 'job_pipeline_events', 'outreach_versions'):
                conn.execute(f'DELETE FROM {table} WHERE job_id IN ({marks})', existing)
            # 研究索引是可重建读模型：岗位删了就摘掉索引行，避免语义检索返回幽灵岗位。
            # 表由研究模块惰性创建（从未同步过的库不存在），先判存在再删。
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_jobs'").fetchone():
                conn.execute(f'DELETE FROM research_job_documents WHERE job_id IN ({marks})', existing)
                conn.execute(f'DELETE FROM research_jobs WHERE job_id IN ({marks})', existing)
            if exclusive:
                marks_e = ','.join('?' for _ in exclusive)
                conn.execute(f'DELETE FROM evidence WHERE id IN ({marks_e})', exclusive)
            for row in conn.execute('SELECT id, scope FROM conversations').fetchall():
                try:
                    scope = json.loads(row['scope'])
                except ValueError:
                    continue
                if isinstance(scope, dict) and scope.get('kind') == 'job' and scope.get('job_id') in existing:
                    conn.execute('DELETE FROM conversations WHERE id=?', (row['id'],))
            # 主记录被删时其重复项自动晋升：清掉指向已删 id 的 duplicate_of，不让标记悬空。
            dup_rows = conn.execute(f"SELECT id, payload FROM jobs WHERE json_extract(payload,'$.duplicate_of') IN ({marks})", existing).fetchall()
            for row in dup_rows:
                item = json.loads(row['payload'])
                item.pop('duplicate_of', None)
                conn.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(item, ensure_ascii=False), row['id']))
            cursor = conn.execute(f'DELETE FROM jobs WHERE id IN ({marks})', existing)
            return cursor.rowcount

    @staticmethod
    def _attach_evidence_ids(conn, items):
        """分页后的岗位批量补 evidence_ids（保持 job_evidence 的 rowid 顺序），替代逐条回读。"""
        ids = [item['id'] for item in items]
        if not ids:
            return items
        marks = ','.join('?' * len(ids))
        linked = {}
        for job_id, evidence_id in conn.execute(f'SELECT job_id, evidence_id FROM job_evidence WHERE job_id IN ({marks}) ORDER BY rowid', ids):
            linked.setdefault(job_id, []).append(evidence_id)
        for item in items:
            item['evidence_ids'] = linked.get(item['id'], [])
        return items

    def _attach_decision_info(self, conn, items):
        """列表卡片决策信息（2026-12-06 批次 2）：适配分取该岗位最新一份报告的 score
        （规则报告 score 为 None，照实带 null——「没出分」不伪装成低分）；可靠度取该公司
        实体最新一份参考分。岗位存的是原始公司名，实体匹配走「名称+别名」的规范化集合，
        与 compare_page / 求职参考同一条归并口径——主体归并后别名名下的岗位立即对上。
        两条按页 IN 查询 + 实体表一次全量（当前体量 <1000 行），不逐条回读。"""
        if not items:
            return
        ids = [item['id'] for item in items]
        marks = ','.join('?' * len(ids))
        analysis = {}
        for row in conn.execute(
                f"SELECT job_id, payload, ROW_NUMBER() OVER (PARTITION BY job_id ORDER BY created_at DESC, rowid DESC) AS rn "
                f"FROM reports WHERE job_id IN ({marks})", ids):
            if row['rn'] == 1:
                analysis[row['job_id']] = json.loads(row['payload']).get('score')
        id_by_key = {}
        for row in conn.execute('SELECT id, name, aliases FROM companies').fetchall():
            try:
                aliases = json.loads(row['aliases'] or '[]')
            except ValueError:
                aliases = []
            for value in [row['name'], *aliases]:
                key = self.normalise_name(value)
                if key and key not in id_by_key:
                    id_by_key[key] = row['id']
        company_ids = {}
        for item in items:
            key = self.normalise_name(item.get('company') or '')
            cid = id_by_key.get(key)
            if cid is not None:
                company_ids[item['id']] = cid
        reliability = {}
        unique_cids = sorted(set(company_ids.values()))
        if unique_cids:
            cmarks = ','.join('?' * len(unique_cids))
            for row in conn.execute(
                    f"SELECT company_id, payload, ROW_NUMBER() OVER (PARTITION BY company_id ORDER BY created_at DESC, rowid DESC) AS rn "
                    f"FROM company_reliability WHERE company_id IN ({cmarks})", unique_cids):
                if row['rn'] == 1:
                    reliability[row['company_id']] = json.loads(row['payload']).get('score')
        for item in items:
            item['analysis_score'] = analysis.get(item['id'])
            cid = company_ids.get(item['id'])
            item['reliability_score'] = reliability.get(cid) if cid is not None else None
        # 规则版词项预览（批次 2 D1 尾项）：无模型分且完整 JD 的岗位附「词项 命中/总数」。
        # 与 analyze() 同口径；简历全局单例整页解析一次；正文取全量——列表 HTTP 载荷已把
        # description 裁到 600 字，词项核对按裁剪稿会漏掉尾部任职要求。
        pending_rule = [item for item in items
                        if item.get('analysis_score') is None
                        and item.get('description_status') == 'complete']
        if pending_rule:
            from .analysis import parse_resume, rule_term_counts
            resume = self.resume()
            if resume['text'].strip():
                facts = parse_resume(resume['text'], resume['format'])
                rule_ids = [item['id'] for item in pending_rule]
                rmarks = ','.join('?' * len(rule_ids))
                full_desc = {row['id']: row['d'] for row in conn.execute(
                    f"SELECT id, json_extract(payload,'$.description') AS d FROM jobs WHERE id IN ({rmarks})",
                    rule_ids)}
                for item in pending_rule:
                    hit, total = rule_term_counts(full_desc.get(item['id'], '') or '', facts)
                    item['rule_terms_hit'] = hit
                    item['rule_terms_total'] = total

    @staticmethod
    def _trim_evidence_text(items, q, trim_text):
        """列表端点不回传全文正文：text 截断并打标，摘要命中窗口（text_hit）在截断前基于全文算出，
        前端 EvidenceCard 用它渲染搜索摘要，展开时再按 id 取全文。"""
        terms = [term.lower() for term in q.split() if term]
        for item in items:
            text = str(item.get('text') or '')
            if terms:
                lowered = text.lower()
                hit_at = min((pos for pos in (lowered.find(term) for term in terms) if pos >= 0), default=-1)
                if hit_at >= 0:
                    start = max(0, hit_at - 60)
                    end = min(len(text), hit_at + 200)
                    item['text_hit'] = re.sub(r'\s+', ' ', f"{'…' if start > 0 else ''}{text[start:end]}{'…' if end < len(text) else ''}")
            if len(text) > trim_text:
                item['text'] = text[:trim_text]
                item['text_truncated'] = True
        return items

    def page(self, resource, page=1, page_size=20, q='', location='', source='', salary_min=None, salary_max=None,
             company=None, job_id=None, linked_job_id=None, include_job_postings=True,
             trim_description=None, trim_text=None, starred=False, pipeline_status='',
             order='', jd_complete=False, has_report=None, kind_group='', decide=''):
        """Bounded SQL queries; filters run before count and pagination.

        trim_description / trim_text 仅供列表 HTTP 端点裁剪大字段（前端列表只渲染摘要，
        全文走详情端点按需读取）；仓储内部调用方默认不裁剪，保持完整负载。
        jobs 的 order（2026-12-06 批次 2）：''=最近更新（默认）、'salary'=月薪上限降、
        'score'=最新一份非空适配分降（子查询取该岗位最新出分报告）。jd_complete /
        has_report 是决策信息筛选；排序与筛选都在计数之前，total 随之变化。
        jobs 的 decide='open'（2026-12-12 批次 7B）：还在待决策队列里——完整 JD、没有报告、
        未收藏、不在管线、没判「不投」、不在「稍后」期内，口径与 /api/jobs/decide 同一处。
        """
        where, params = [], []
        if resource == 'jobs':
            table = 'jobs'
            if order == 'salary':
                order = "json_extract(payload,'$.salary_monthly_max') DESC, updated_at DESC, id DESC"
            elif order == 'score':
                order = ("(SELECT json_extract(r.payload,'$.score') FROM reports r "
                         "WHERE r.job_id=jobs.id AND json_extract(r.payload,'$.score') IS NOT NULL "
                         "ORDER BY created_at DESC, rowid DESC LIMIT 1) DESC, updated_at DESC, id DESC")
            else:
                order = 'updated_at DESC, id DESC'
            where, params = self._job_filters(q, location, source, salary_min, salary_max, starred, pipeline_status)
            if jd_complete:
                where.append("json_extract(payload,'$.description_status')='complete'")
            if has_report is True:
                where.append('id IN (SELECT DISTINCT job_id FROM reports)')
            elif has_report is False:
                where.append('id NOT IN (SELECT DISTINCT job_id FROM reports)')
            if decide == 'open':
                from . import decide_queue
                extra, extra_params = decide_queue.open_conditions(business_today())
                where.extend(extra)
                params.extend(extra_params)
        elif resource == 'evidence':
            table, order = 'evidence', 'rowid DESC'
            if not include_job_postings:
                where.append("kind!='job_posting'")
            # 来源类型分组筛选（2026-12-06 D9 公司优先）：chips 四组 + 其他，分组清单与计数共用
            # EVIDENCE_KIND_GROUPS。「其他」是兜底：不属于四组的 kind 全算（含岗位快照），
            # 这样每个 chip 筛出的条数恒等于它自己的计数、五个 chip 相加等于总数。
            if kind_group:
                if kind_group == 'other':
                    where.append(f'kind NOT IN ({",".join("?" * len(EVIDENCE_KIND_GROUP_OF))})')
                    params.extend(EVIDENCE_KIND_GROUP_OF)
                else:
                    kinds = EVIDENCE_KIND_GROUPS.get(kind_group, ())
                    if kinds:
                        where.append(f'kind IN ({",".join("?" * len(kinds))})')
                        params.extend(kinds)
            if company is not None:
                where.append('company=?')
                params.append(company)
            # 空格分词：每个词都要在标题或正文中出现，缺一词即排除。
            for term in q.split():
                where.append("instr(lower(json_extract(payload,'$.title') || ' ' || json_extract(payload,'$.text')),lower(?)) > 0")
                params.append(term)
            if job_id:
                where.append("company=(SELECT json_extract(payload,'$.company') FROM jobs WHERE id=?)")
                params.append(job_id)
                where.append("(id IN (SELECT evidence_id FROM job_evidence WHERE job_id=?) OR (company=(SELECT json_extract(payload,'$.company') FROM jobs WHERE id=?) AND kind!='job_posting'))")
                params.extend([job_id, job_id])
            if linked_job_id:
                where.append('id IN (SELECT evidence_id FROM job_evidence WHERE job_id=?)')
                params.append(linked_job_id)
        elif resource == 'tasks':
            table, order = 'tasks', 'rowid DESC'
        else:
            raise ValueError('Unknown resource')
        clause = ' WHERE ' + ' AND '.join(where) if where else ''
        with self.connection() as conn:
            total = conn.execute(f'SELECT count(*) FROM {table}' + clause, params).fetchone()[0]
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            rows = conn.execute(f'SELECT payload FROM {table}' + clause + f' ORDER BY {order} LIMIT ? OFFSET ?',
                                [*params, page_size, (page - 1) * page_size]).fetchall()
            items = [json.loads(row[0]) for row in rows]
            if resource == 'jobs':
                items = self._attach_evidence_ids(conn, items)
                self._attach_decision_info(conn, items)
                if trim_description:
                    for item in items:
                        description = str(item.get('description') or '')
                        if len(description) > trim_description:
                            item['description'] = description[:trim_description]
                            item['description_truncated'] = True
            elif resource == 'evidence' and trim_text:
                items = self._trim_evidence_text(items, q, trim_text)
        return {resource: items, 'page': page, 'page_size': page_size, 'total': total, 'pages': pages}

    def company_id_names(self):
        """全量公司的 (id, name) 轻量清单：回填等批处理只点名不翻 payload。"""
        with self.connection() as conn:
            return [(row['id'], row['name']) for row in conn.execute('SELECT id, name FROM companies ORDER BY name')]

    def companies_page(self, q='', page=1, page_size=20, order=''):
        """公司主体列表。order='count'（资料库公司索引用）：按资料数降序、
        同数按名称——浏览时资料最多的公司排前；默认仍按名称（选择器不是榜单）。
        （2026-12-12 批次 7D）每行带 last_evidence_at（该公司最新一条资料的入库时间）与
        score（可靠度参考分，名称+别名解析，未评分为 None）——公司索引主面板的
        「参考分 / 最后采集」两列，不必逐公司再发请求。"""
        with self.connection() as conn:
            # 时间戳在 payload 里（evidence 表没有独立的时间列）：collected_at 是入库时间。
            sql = ("SELECT company, count(*) AS evidence_count, "
                   "max(json_extract(payload,'$.collected_at')) AS last_evidence_at "
                   "FROM evidence WHERE company!='' AND instr(lower(company),lower(?))>0 GROUP BY company")
            total = conn.execute('SELECT count(*) FROM (' + sql + ')', (q,)).fetchone()[0]
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            suffix = ('ORDER BY evidence_count DESC, company LIMIT ? OFFSET ?' if order == 'count'
                      else 'ORDER BY company LIMIT ? OFFSET ?')
            rows = conn.execute(sql + ' ' + suffix, (q, page_size, (page - 1) * page_size)).fetchall()
            scores = self._reliability_score_index(conn)
            companies = [{**dict(row), 'score': scores.get(row['company'])} for row in rows]
        return dict(companies=companies, total=total, pages=pages, page=page, page_size=page_size)

    def locations(self, limit=40):
        """按已保存岗位的地点原样统计，供地点框提示；Remotive 与手动导入存的是原文，不并入城市字典。"""
        with self.connection() as conn:
            rows = conn.execute("""SELECT json_extract(payload,'$.location') AS location, count(*) AS jobs FROM jobs
                                   GROUP BY location
                                   HAVING location NOT NULL AND location != '' AND length(location) <= 40
                                   ORDER BY jobs DESC, location LIMIT ?""", (limit,)).fetchall()
        return [dict(row) for row in rows]

    # ── 今日概览（2026-11-18）：单端点聚合的本地查询，全部只读本库。 ──

    def data_version(self):
        """库级写版本指纹（PRAGMA data_version）：其他连接的写提交会让本值递增。

        语义坑（2026-12-08 实测钉死）：data_version 只在**同一条连接**上 successive
        读取才反映外部写——每读一次新开连接看到的永远是同一基线值，完全测不出变化。
        所以这里常驻一条专用探测连接（只跑 PRAGMA，不进事务，WAL 下不挡写）；
        FastAPI 线程池的请求线程不固定，连接必须 check_same_thread=False 并加锁串行，
        连接异常时重建一次再读。聚合端点（dashboard / 管线回顾 / 处方）拿它做缓存
        失效键：任何一张表的任何写法（含 payload JSON 原位更新）都会换键，不必逐表
        挂失效钩子；读操作不递增，翻页浏览不打穿缓存。"""
        with self._version_lock:
            if self._version_conn is None:
                self._version_conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
            try:
                return self._version_conn.execute('PRAGMA data_version').fetchone()[0]
            except sqlite3.Error:
                self._version_conn.close()
                self._version_conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
                return self._version_conn.execute('PRAGMA data_version').fetchone()[0]

    def overview_counts(self):
        """档案规模一览：岗位/证据/公司主体/收藏/管线中。

        「证据」口径（2026-12-06 与公司资料库统一）：只数外部材料（公告、网页企业信息、
        平台自述、模型判断等），不含岗位快照（job_posting）与本地派生记录
        （local_computation——打开详情即重算，条数随浏览增长，不该计入「证据」）。
        派生记录单列 evidence_derived，供前端悬停说明。"""
        with self.connection() as conn:
            row = conn.execute("""SELECT
                (SELECT count(*) FROM jobs) AS jobs,
                (SELECT count(*) FROM evidence WHERE kind NOT IN ('job_posting','local_computation')) AS evidence,
                (SELECT count(*) FROM evidence WHERE kind='local_computation') AS evidence_derived,
                (SELECT count(*) FROM companies) AS companies,
                (SELECT count(*) FROM jobs WHERE json_extract(payload,'$.starred')=1) AS favorites,
                (SELECT count(*) FROM jobs WHERE json_extract(payload,'$.pipeline_status') IS NOT NULL) AS tracked""").fetchone()
        return dict(row)

    def evidence_kind_counts(self, company='', q=''):
        """资料库来源类型 chips 的计数：与列表同一过滤（公司/关键词），不随 kind 筛选本身。
        分组口径与 /api/evidence 的 kind_group 白名单一致。"""
        where, params = [], []
        if company:
            where.append('company=?')
            params.append(company)
        for term in q.split():
            where.append("instr(lower(json_extract(payload,'$.title') || ' ' || json_extract(payload,'$.text')),lower(?)) > 0")
            params.append(term)
        clause = ' WHERE ' + ' AND '.join(where) if where else ''
        counts = {'disclosure': 0, 'web': 0, 'statement': 0, 'derived': 0, 'other': 0}
        with self.connection() as conn:
            rows = conn.execute(f'SELECT kind, count(*) AS n FROM evidence{clause} GROUP BY kind', params).fetchall()
        # 分组走 EVIDENCE_KIND_GROUPS（与 page 的 kind_group 筛选同一份），未登记的 kind 归「其他」。
        for row in rows:
            counts[evidence_kind_group(row['kind'])] += row['n']
        return counts

    def evidence_group_counts(self, company=''):
        """公司资料库「全部资料」的三组计数：岗位快照 / 公司证据 / 本机派生记录。

        与 overview_counts 的证据口径同一条注释：派生记录是计算副产物，单列展示不并入
        公司证据，但也不隐藏——资料库里照常可检索、可展开。

        company 非空时只数该公司（2026-12-10）：与列表、evidence_kind_counts 同一作用域——
        此前公司筛选下页头仍是全库数字，与下方列表对不上。不传即全库口径，用来跟今日概览的
        「公司证据」对账。"""
        clause, params = (' WHERE company=?', [company]) if company else ('', [])
        with self.connection() as conn:
            rows = conn.execute(f'SELECT kind, count(*) AS n FROM evidence{clause} GROUP BY kind', params).fetchall()
        counts = {'job_posting': 0, 'company': 0, 'derived': 0}
        for row in rows:
            kind = row['kind']
            if kind == 'job_posting':
                counts['job_posting'] += row['n']
            elif kind == 'local_computation':
                counts['derived'] += row['n']
            else:
                counts['company'] += row['n']
        counts['total'] = counts['job_posting'] + counts['company'] + counts['derived']
        return counts

    def recent_first_seen(self, days=7, limit=6):
        """近 N 天首次入库的岗位：首见时间取该岗位关联快照的最早采集时间（重采集会刷新 updated_at，
        但首见锚在第一次落库，不受影响）。"""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self.connection() as conn:
            rows = conn.execute("""SELECT j.payload, min(json_extract(e.payload,'$.collected_at')) AS first_seen
                                   FROM jobs j
                                   JOIN job_evidence je ON je.job_id=j.id
                                   JOIN evidence e ON e.id=je.evidence_id
                                   WHERE e.kind='job_posting' AND json_extract(j.payload,'$.duplicate_of') IS NULL
                                   GROUP BY j.id HAVING first_seen >= ?
                                   ORDER BY first_seen DESC LIMIT ?""", (cutoff, limit)).fetchall()
        items = []
        for row in rows:
            item = json.loads(row['payload'])
            items.append({'id': item.get('id'), 'title': item.get('title', ''), 'company': item.get('company', ''),
                          'source': item.get('source', ''), 'salary': item.get('salary', ''),
                          'location': item.get('location', ''), 'starred': bool(item.get('starred')),
                          'first_seen_at': row['first_seen']})
        return items

    def pipeline_due_items(self, limit=20):
        """设了截止日且仍在活跃状态（意向/已投/面试中）的管线岗位：今日概览的待办主体。

        逾期排最前，其余按截止日升序；offer/归档是终态，不再算待办。"""
        today = datetime.now(timezone.utc).date().isoformat()
        with self.connection() as conn:
            rows = conn.execute("""SELECT payload FROM jobs
                                   WHERE json_extract(payload,'$.pipeline_due') IS NOT NULL
                                   ORDER BY json_extract(payload,'$.pipeline_due') ASC""").fetchall()
        items = []
        for row in rows:
            item = json.loads(row[0])
            if item.get('pipeline_status') not in ('interested', 'applied', 'interviewing'):
                continue
            due = str(item.get('pipeline_due') or '')
            items.append({'id': item.get('id'), 'title': item.get('title', ''), 'company': item.get('company', ''),
                          'status': item.get('pipeline_status'), 'due': due, 'overdue': due < today,
                          'note': item.get('pipeline_note', ''), 'changed_at': item.get('pipeline_status_changed_at', '')})
            if len(items) >= limit:
                break
        return items

    # ── 漏斗转化与归因（2026-11-22）：管线从「状态计数」升级为「转化率 + 归因切片」。 ──
    PIPELINE_STAGES = ('interested', 'applied', 'interviewing', 'offer', 'archived')
    PIPELINE_STEPS = (('interested', 'applied'), ('applied', 'interviewing'), ('interviewing', 'offer'))
    RELIABILITY_BANDS = ((8.0, '8+'), (6.0, '6-7'), (4.0, '4-5'), (0.0, '<4'))

    def _reliability_score_index(self, conn):
        """公司名 → 最新可靠度分。company_reliability 按 (company_id, input_hash) 可有多份，
        取 created_at 最新的一份；公司名经 companies 表本体名+别名解析，未登记或未评分的
        一律落 unassessed 分带，不猜分。"""
        latest: dict[str, tuple[str, float]] = {}
        for row in conn.execute("SELECT company_id, created_at, json_extract(payload,'$.score') AS score FROM company_reliability"):
            if row['score'] is None:
                continue
            known = latest.get(row['company_id'])
            if known is None or (row['created_at'] or '') > known[0]:
                latest[row['company_id']] = (row['created_at'] or '', float(row['score']))
        index: dict[str, float] = {}
        for row in conn.execute('SELECT id, name, aliases FROM companies'):
            for name in [row['name'], *json.loads(row['aliases'] or '[]')]:
                name = str(name).strip()
                if name and name not in index and row['id'] in latest:
                    index[name] = latest[row['id']][1]
        return index

    @staticmethod
    def _reliability_band(score):
        for floor, label in Repository.RELIABILITY_BANDS:
            if score >= floor:
                return label
        return 'unassessed'

    @staticmethod
    def _percentiles(samples):
        """样本的 P25/中位/P75（线性插值）。1 条样本就计算——数字本身无门槛，
        参考价值由调用方随样本量 n 如实标注，不由这里「等数据」。"""
        if not samples:
            return None, None, None, 0
        values = sorted(samples)

        def pct(fraction):
            if len(values) == 1:
                return round(values[0], 1)
            pos = (len(values) - 1) * fraction
            low = int(pos)
            high = min(low + 1, len(values) - 1)
            frac = pos - low
            return round(values[low] * (1 - frac) + values[high] * frac, 1)

        return pct(0.25), pct(0.5), pct(0.75), len(values)

    def pipeline_funnel(self):
        """漏斗转化率、推进周期与归因切片（口径与实现见 pipeline_stats.build）。"""
        from .pipeline_stats import build as build_funnel
        return build_funnel(self)

    # ── 触达版本（2026-11-22）：打招呼/跟进话术的生成记录与 A/B 使用标记。 ──

    def save_outreach_version(self, job_id, kind, text, origin):
        item = {'id': 'O-' + digest(json.dumps([job_id, kind, text, now()], ensure_ascii=False))[:24],
                'job_id': job_id, 'kind': kind, 'text': text, 'origin': origin,
                'created_at': now(), 'used_at': ''}
        with self.connection() as conn:
            # INSERT 一律显式列名（迁移教训：位置式插入在追加列后静默错位）。
            conn.execute('INSERT OR IGNORE INTO outreach_versions (id,job_id,kind,text,origin,created_at,used_at) VALUES (?,?,?,?,?,?,?)',
                         (item['id'], item['job_id'], item['kind'], item['text'], item['origin'], item['created_at'], ''))
        return item

    def outreach_versions(self, job_id):
        # id 是内容摘要不是时间序：排序锚 created_at + rowid，同秒内后生成的排前面。
        with self.connection() as conn:
            rows = conn.execute('SELECT id,job_id,kind,text,origin,created_at,used_at FROM outreach_versions WHERE job_id=? ORDER BY created_at DESC, rowid DESC', (job_id,)).fetchall()
        return [dict(row) for row in rows]

    def mark_outreach_used(self, job_id, version_id):
        with self.connection() as conn:
            cursor = conn.execute("UPDATE outreach_versions SET used_at=? WHERE id=? AND job_id=? AND used_at=''",
                                  (now(), version_id, job_id))
            return cursor.rowcount > 0

    # ── 空窗期叙事版本（2026-11-22）：资料库 gap 条目 → 简历段落/面试应答的生成记录。 ──

    def save_gap_narrative(self, data):
        """每次生成落一条版本；叙事是「当前口径」的打磨物，只留最近 8 版供回看。"""
        item = {**dict(origin='rules', job_id='', job_title='', payload={}), **data,
                'id': 'G-' + uuid.uuid4().hex[:20], 'created_at': now()}
        with self.connection() as conn:
            # INSERT 一律显式列名（迁移教训：位置式插入在追加列后静默错位）。
            conn.execute('INSERT INTO gap_narratives (id,origin,job_id,job_title,payload,created_at) VALUES (?,?,?,?,?,?)',
                         (item['id'], item['origin'], item['job_id'], item['job_title'],
                          json.dumps(item['payload'], ensure_ascii=False), item['created_at']))
            stale = conn.execute('SELECT id FROM gap_narratives ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET 8').fetchall()
            for row in stale:
                conn.execute('DELETE FROM gap_narratives WHERE id=?', (row['id'],))
        return self.gap_narrative(item['id'])

    def gap_narrative(self, narrative_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM gap_narratives WHERE id=?', (narrative_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item['payload'] = json.loads(item.get('payload') or '{}')
        return item

    def gap_narratives(self, limit=8):
        # id 是随机数不是时间序：排序锚 created_at + rowid，同秒内后生成的排前面。
        with self.connection() as conn:
            rows = conn.execute('SELECT id,origin,job_id,job_title,payload,created_at FROM gap_narratives '
                                'ORDER BY created_at DESC, rowid DESC LIMIT ?', (limit,)).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item['payload'] = json.loads(item['payload'] or '{}')
            items.append(item)
        return items

    # ── 反向JD测评（2026-11-22）：全卷作答 + 确定性报告（payload 不限定题型版本），只留最近 5 份供回看。
    # 2026-11-24 起同一张表存两种考卷：payload.kind = bws（JD 取舍卷）/ style（工作风格卷），各留最近 5 份；
    # 改版前的记录没有 kind，按 bws 算。 ──

    _ASSESSMENT_KIND = "COALESCE(json_extract(payload,'$.kind'),'bws')"

    def save_jd_assessment(self, payload):
        """每次完整作答落一份版本；payload = {kind, responses, report}，报告在提交时确定性算好。"""
        kind = 'style' if payload.get('kind') == 'style' else 'bws'
        payload = dict(payload, kind=kind)
        item = {'id': ('WS-' if kind == 'style' else 'JD-') + uuid.uuid4().hex[:20],
                'payload': payload, 'created_at': now()}
        with self.connection() as conn:
            # INSERT 一律显式列名（迁移教训：位置式插入在追加列后静默错位）。
            conn.execute('INSERT INTO jd_assessments (id,payload,created_at) VALUES (?,?,?)',
                         (item['id'], json.dumps(payload, ensure_ascii=False), item['created_at']))
            stale = conn.execute(f'SELECT id FROM jd_assessments WHERE {self._ASSESSMENT_KIND} = ? '
                                 'ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET 5', (kind,)).fetchall()
            for row in stale:
                conn.execute('DELETE FROM jd_assessments WHERE id=?', (row['id'],))
        return item

    def jd_assessments(self, limit=5, kind=None):
        """kind = bws / style 只取该卷；省略则两卷各取最近 limit 份，合并后按时间倒序。"""
        with self.connection() as conn:
            rows = []
            for one in ([kind] if kind else ('bws', 'style')):
                rows += conn.execute(f'SELECT id,payload,created_at,rowid FROM jd_assessments '
                                     f'WHERE {self._ASSESSMENT_KIND} = ? '
                                     'ORDER BY created_at DESC, rowid DESC LIMIT ?', (one, limit)).fetchall()
        rows = sorted(rows, key=lambda row: (row['created_at'], row['rowid']), reverse=True)
        items = []
        for row in rows:
            item = dict(row)
            del item['rowid']
            item['payload'] = json.loads(item['payload'] or '{}')
            items.append(item)
        return items

    # ── 失败博物馆归档（2026-11-23）：一场面试一组结构化归因标注，session_id 唯一可反复改。 ──
    # 关系表而非 payload 快照：跨场模式报告要按标签/来源/结果扫全部场次。

    def save_interview_attribution(self, data):
        """按 session_id upsert（返回修改共用同一行）；company/job_title/outcome 由路由层快照。"""
        item = {**data, 'id': 'FM-' + uuid.uuid4().hex[:20], 'created_at': now(), 'updated_at': now()}
        with self.connection() as conn:
            existing = conn.execute('SELECT id, created_at FROM interview_attributions WHERE session_id=?',
                                    (item['session_id'],)).fetchone()
            if existing:
                item = {**item, 'id': existing['id'], 'created_at': existing['created_at']}
            # INSERT 一律显式列名（迁移教训：位置式插入在追加列后静默错位）。
            conn.execute('INSERT INTO interview_attributions (id,session_id,source,job_id,company,job_title,outcome,tags,note,created_at,updated_at) '
                         'VALUES (?,?,?,?,?,?,?,?,?,?,?) '
                         'ON CONFLICT(session_id) DO UPDATE SET source=excluded.source, job_id=excluded.job_id, '
                         'company=excluded.company, job_title=excluded.job_title, outcome=excluded.outcome, '
                         'tags=excluded.tags, note=excluded.note, updated_at=excluded.updated_at',
                         (item['id'], item['session_id'], item['source'], item.get('job_id', ''),
                          item.get('company', ''), item.get('job_title', ''), item.get('outcome', ''),
                          json.dumps(item.get('tags') or [], ensure_ascii=False), item.get('note', ''),
                          item['created_at'], item['updated_at']))
            stale = conn.execute('SELECT id FROM interview_attributions ORDER BY updated_at DESC, rowid DESC LIMIT -1 OFFSET ?',
                                 (MAX_ATTRIBUTION_ROWS,)).fetchall()
            for row in stale:
                conn.execute('DELETE FROM interview_attributions WHERE id=?', (row['id'],))
        return self.get_interview_attribution(item['session_id'])

    def get_interview_attribution(self, session_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM interview_attributions WHERE session_id=?', (session_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item['tags'] = json.loads(item['tags'] or '[]')
        return item

    def interview_attributions(self):
        """全部归档行（新→旧）：跨场模式报告与博物馆列表共用。"""
        with self.connection() as conn:
            rows = conn.execute('SELECT id,session_id,source,job_id,company,job_title,outcome,tags,note,created_at,updated_at '
                                'FROM interview_attributions ORDER BY updated_at DESC, rowid DESC').fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item['tags'] = json.loads(item['tags'] or '[]')
            items.append(item)
        return items

    def delete_interview_attribution(self, session_id):
        with self.connection() as conn:
            return conn.execute('DELETE FROM interview_attributions WHERE session_id=?', (session_id,)).rowcount > 0

    def pipeline_today_counts(self):
        """当日管线事件计数（按 to_status）：今日行动清单的「已投」进度。

        「当日」是东八区业务日（business_today），事件落库是 UTC 时刻——取近两天逐条
        astimezone 换算再计数，北京 0-8 点的投递不会算进昨天（2026-11-28 审计 P2-10）。"""
        floor = (datetime.now(timezone.utc) - timedelta(days=2)).strftime('%Y-%m-%d')
        today = business_today()
        with self.connection() as conn:
            rows = conn.execute('SELECT to_status, created_at FROM job_pipeline_events '
                                'WHERE substr(created_at,1,10)>=?', (floor,)).fetchall()
        counts: dict = {}
        for row in rows:
            day = datetime.fromisoformat(row['created_at']).astimezone(BUSINESS_TZ).strftime('%Y-%m-%d')
            if day == today:
                counts[row['to_status']] = counts.get(row['to_status'], 0) + 1
        return counts

    def daily_briefing(self):
        """近 24 小时增量（晨间简报，2026-11-23）：新入库/新收藏/管线推进/采集通道异常的全量计数。

        首页各列表（近 7 天新入库 cap 6、本周变化 cap 8）有截断，这里只给数字不给列表，
        保证「打开第一眼」的增量不漏数；口径与 recent_first_seen / 管线事件流一致（UTC 戳）。
        采集通道异常 = failed / needs_login / needs_verification，是唯一要用户动手的信号。"""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self.connection() as conn:
            new_jobs = conn.execute(
                """SELECT count(*) FROM (
                       SELECT j.id, min(json_extract(e.payload,'$.collected_at')) AS fs
                       FROM jobs j
                       JOIN job_evidence je ON je.job_id=j.id
                       JOIN evidence e ON e.id=je.evidence_id
                       WHERE e.kind='job_posting' AND json_extract(j.payload,'$.duplicate_of') IS NULL
                       GROUP BY j.id HAVING fs >= ?)""",
                (cutoff,)).fetchone()[0]
            new_favorites = conn.execute(
                "SELECT count(*) FROM jobs WHERE json_extract(payload,'$.starred')=1 "
                "AND json_extract(payload,'$.starred_at')>=?", (cutoff,)).fetchone()[0]
            moves = {row['to_status']: row['n'] for row in conn.execute(
                "SELECT to_status, COUNT(*) AS n FROM job_pipeline_events "
                "WHERE created_at>=? AND to_status!='' GROUP BY to_status", (cutoff,))}
            task_status = {row[0]: row[1] for row in conn.execute(
                "SELECT json_extract(payload,'$.status'), COUNT(*) FROM tasks "
                "WHERE json_extract(payload,'$.created_at')>=? GROUP BY 1", (cutoff,))}
            last_move = conn.execute(
                "SELECT max(created_at) FROM job_pipeline_events WHERE to_status!=''").fetchone()[0]
            last_star = conn.execute(
                "SELECT max(json_extract(payload,'$.starred_at')) FROM jobs "
                "WHERE json_extract(payload,'$.starred')=1").fetchone()[0]
        attention = sum(task_status.get(key, 0) for key in ('failed', 'needs_login', 'needs_verification'))
        # 静默时长（最低功耗模式，2026-11-23）：距最近一次用户动作（管线推进∪收藏）的天数。
        # 无历史返回 None——前端只在有历史且 ≥ 阈值时切温和重入，空库走入门引导不进这个模式。
        last_move_at = max([v for v in (last_move, last_star) if v], default=None)
        days_since_last_move = None
        if last_move_at:
            try:
                days_since_last_move = (datetime.now(timezone.utc) - datetime.fromisoformat(last_move_at)).days
            except ValueError:
                days_since_last_move = None
        return {'since': cutoff, 'new_jobs': new_jobs, 'new_favorites': new_favorites,
                'moves': moves, 'collect_attention': attention,
                'last_move_at': last_move_at, 'days_since_last_move': days_since_last_move}

    # ── 生存跑道（2026-11-22 P2）：月支出/存款/社保/失业金，单行档案。 ──
    # 隐私硬底线：只存本机这一张表，绝不进 profile_entries / 工坊取材 / 评估事实池
    # 等任何模型素材路径；跨页只出推导值，金额原值不离开本页（见 runway.py 注释）。

    def runway_profile(self):
        with self.connection() as conn:
            row = conn.execute('SELECT payload, updated_at FROM runway_profile WHERE id=1').fetchone()
        if row is None:
            return None
        item = json.loads(row['payload'] or '{}')
        item['updated_at'] = row['updated_at']
        return item

    def save_runway_profile(self, data):
        item = {**data, 'updated_at': now()}
        with self.connection() as conn:
            conn.execute('INSERT INTO runway_profile (id,payload,updated_at) VALUES (1,?,?) '
                         'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at',
                         (json.dumps(item, ensure_ascii=False), item['updated_at']))
        return self.runway_profile()

    # ── 每周节奏与 Offer 对比（2026-11-22，P1）：周报是心态锚点，offer 对比是收口决策。 ──

    def pipeline_weekly(self, weeks=4):
        """按 ISO 周聚合最近 N 周（含当前周）的管线推进与新收藏，旧→新排列。

        投递/约面/Offer/归档 = 对应 to_status 事件数（事件流上线前的历史无数据，如实为 0）；
        新收藏 = starred_at 落在该周。前端取末两周做环比，本机数据不出「目标催办」类结论。"""
        from datetime import timedelta
        starts = [iso_week_start(now()) - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
        buckets = {start: {'week_start': start.date().isoformat(), 'applied': 0, 'interviewing': 0,
                           'offer': 0, 'archived': 0, 'new_favorites': 0} for start in starts}
        with self.connection() as conn:
            for row in conn.execute('SELECT to_status, created_at FROM job_pipeline_events'):
                start = iso_week_start(row['created_at'])
                if start in buckets and row['to_status'] in ('applied', 'interviewing', 'offer', 'archived'):
                    buckets[start][row['to_status']] += 1
            for row in conn.execute("SELECT json_extract(payload,'$.starred_at') AS starred_at FROM jobs "
                                    "WHERE json_extract(payload,'$.starred')=1"):
                start = iso_week_start(row['starred_at'])
                if start in buckets:
                    buckets[start]['new_favorites'] += 1
        return {'weeks': [buckets[start] for start in starts]}

    @staticmethod
    def _match_wage_baseline(baselines, job):
        """岗位 ↔ 薪资基线匹配：城市前缀命中 location 且角色关键词互含才可比。

        只在城市+角色同时命中时给参考值（同城不同岗的基线没有参考意义）；同键多条取
        最新年份、多条教育取均值，note 写明口径。返回 (median, note) 或 (None, '')。"""
        location = str(job.get('location') or '').strip()
        title = str(job.get('title') or '').replace(' ', '').casefold()
        if not location or not title:
            return None, ''
        matched = {}
        for row in baselines:
            city, role = str(row['city']).strip(), str(row['role']).strip()
            if not city or not role:
                continue
            if city not in location and not location.startswith(city):
                continue
            role_key = role.replace(' ', '').casefold()
            if role_key not in title and title not in role_key:
                continue
            key = (city, role_key)
            known = matched.get(key)
            if known is None or str(row['year']) > known[0]['year']:
                matched[key] = [row]
            elif str(row['year']) == known[0]['year']:
                known.append(row)
        if not matched:
            return None, ''
        rows = max(matched.values(), key=lambda group: group[0]['year'])
        year = rows[0]['year']
        median = round(sum(float(r['monthly_median']) for r in rows) / len(rows))
        return median, f'{rows[0]["city"]}·{rows[0]["role"]}·{year}年基线'

    def offer_comparison(self):
        """Offer 状态岗位的并排决策表：薪资数字、可靠度分带、与本地薪资基线的差值。

        全部只读本库；基线差值只对「城市+角色可比」的岗位计算，中位值口径如实标注，
        差值是参考不是该不该去的结论。"""
        items = []
        with self.connection() as conn:
            jobs = [json.loads(row['payload']) for row in conn.execute(
                "SELECT payload FROM jobs WHERE json_extract(payload,'$.pipeline_status')='offer' "
                "AND json_extract(payload,'$.duplicate_of') IS NULL")]
            baselines = [dict(row) for row in conn.execute('SELECT city, role, education, year, monthly_median FROM wage_baselines')]
            reliability = self._reliability_score_index(conn)
        for job in jobs:
            score = reliability.get(str(job.get('company') or '').strip())
            baseline_median, baseline_note = self._match_wage_baseline(baselines, job)
            salary_min, salary_max = job.get('salary_monthly_min'), job.get('salary_monthly_max')
            delta = None
            if baseline_median and salary_min and salary_max:
                mid = (salary_min + salary_max) / 2
                delta = round((mid - baseline_median) / baseline_median, 3)
            items.append({'id': job['id'], 'title': job.get('title', ''), 'company': job.get('company', ''),
                          'location': job.get('location', ''), 'salary': job.get('salary', ''),
                          'salary_monthly_min': salary_min, 'salary_monthly_max': salary_max,
                          'source': job.get('source', ''), 'starred_at': job.get('starred_at', ''),
                          'reliability_score': score,
                          'reliability_band': self._reliability_band(score) if score is not None else None,
                          'baseline_median': baseline_median, 'baseline_note': baseline_note, 'baseline_delta': delta})
        return items

    # ── 岗位去重（2026-11-19）：同一岗位多平台/多次采集各存一条时，标记主次而不是删除。 ──
    # 重复项默认不进列表与统计（_job_filters / jobs()），详情按 id 仍可读；拆开即恢复独立身份。

    @staticmethod
    def _job_title_key(title):
        """标题归一键：NFKC 折全角、去括号装饰与空白、casefold。只做形态归一，不做语义判断。"""
        text = unicodedata.normalize('NFKC', str(title or '')).casefold()
        text = re.sub(r'[\s]*[\u3010\[\(（][^\u3011\]\)）]*[\u3011\]\)）][\s]*', '', text)
        text = re.sub(r'[^\w\u4e00-\u9fff]+', '', text, flags=re.UNICODE)
        return text

    def duplicate_candidates(self, max_pairs=50):
        """规则扫描疑似重复：同公司 + 标题归一相等（同名组）或互相包含（候选对），双方都未标记。

        只返回候选，绝不自动合并——错合并比漏合并糟（删错的统计口径要人工回溯）。

        同名组整组返回、不受 max_pairs 限制（2026-12-11 批次 6）：此前同名与「互相包含」混在
        同一份配对里按 50 对截断——一组 N 条同名要占 C(N,2) 对，而「互相包含」多半是不同岗位
        （「python开发工程师」⇄「资深python开发工程师」），排队在前时把别家公司的同名组挡在
        截断线后面（生产库 134 对截掉 63%，37 个同名组只看得到 14 个）。现在 candidates 只放
        互相包含的对，上限只管它。"""
        with self.connection() as conn:
            rows = conn.execute("""SELECT payload FROM jobs
                                   ORDER BY json_extract(payload,'$.company'), json_extract(payload,'$.title')""").fetchall()
        jobs = [json.loads(row[0]) for row in rows]
        def summary(item):
            return {'id': item.get('id'), 'title': item.get('title', ''), 'company': item.get('company', ''),
                    'location': item.get('location', ''), 'salary': item.get('salary', ''),
                    'source': item.get('source', ''), 'updated_at': item.get('updated_at', ''),
                    'starred': bool(item.get('starred')), 'pipeline_status': item.get('pipeline_status') or ''}
        candidates = []
        exact_groups = []
        truncated = False
        groups: dict[str, list[dict]] = {}
        for item in jobs:
            if item.get('duplicate_of'):
                continue
            groups.setdefault(str(item.get('company') or ''), []).append(item)
        for company, members in groups.items():
            if len(members) < 2 or len(members) > 60:  # 超大组多半是泛化公司名，配对噪声大，不扫
                continue
            keyed = [(self._job_title_key(item.get('title')), item) for item in members]
            same: dict[str, list[dict]] = {}
            for key, item in keyed:
                if key:
                    same.setdefault(key, []).append(item)
            for bucket in same.values():
                if len(bucket) < 2:
                    continue
                counts: dict[str, int] = {}
                for item in bucket:
                    counts[str(item.get('title') or '')] = counts.get(str(item.get('title') or ''), 0) + 1
                # 组名取成员里最常写的那个标题（并列取最短的）；成员新的在前——界面默认保留最新一份。
                label = min(counts, key=lambda title: (-counts[title], len(title), title))
                exact_groups.append({'company': company, 'title': label,
                                     'members': [summary(item) for item in
                                                 sorted(bucket, key=lambda item: str(item.get('updated_at') or ''), reverse=True)]})
            for i in range(len(keyed)):
                for j in range(i + 1, len(keyed)):
                    key_a, item_a = keyed[i]
                    key_b, item_b = keyed[j]
                    if not key_a or not key_b or key_a == key_b:  # 同名对由同名组整组表达
                        continue
                    if key_a in key_b or key_b in key_a:
                        if len(candidates) >= max_pairs:
                            truncated = True  # 只截「互相包含」的对，后面公司的同名组照常收全
                            continue
                        candidates.append({'company': company, 'a': summary(item_a), 'b': summary(item_b), 'match': 'contains'})
        return {'candidates': candidates, 'exact_groups': exact_groups, 'truncated': truncated}

    def mark_duplicates(self, primary_id, duplicate_ids):
        """标记主次：重复项的用户意图字段（收藏/管线/跟进）主记录缺什么就上提什么，
        然后重复项自身清掉这些字段并写 duplicate_of——意图不丢，统计不再双算。"""
        primary = self.job(primary_id)
        if primary is None:
            raise ValueError('主记录岗位不存在')
        duplicate_ids = [job_id for job_id in dict.fromkeys(duplicate_ids) if job_id != primary_id]
        carried: dict[str, bool] = {}
        # 整批单事务（2026-12-12 修）：BEGIN 原先写在循环里，一次标两条以上就报「事务里不能再开
        # 事务」——接口参数一直是列表，只是旧界面每次只传一条，从没走到。同名组一次标多条即 500。
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for job_id in duplicate_ids:
                row = conn.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
                if row is None:
                    continue
                dup = json.loads(row['payload'])
                if dup.get('duplicate_of'):
                    continue  # 已属于其他组：不跨组抢记录，UI 层面由「拆开」先行
                # 意图上提：主记录没有的字段才搬（重复项的收藏/管线不该静默消失）。
                if dup.get('starred') and not primary.get('starred'):
                    primary['starred'] = True
                    primary['starred_at'] = dup.get('starred_at') or primary.get('starred_at') or now()
                    carried['starred'] = True
                if dup.get('pipeline_status') and not primary.get('pipeline_status'):
                    for field in ('pipeline_status', 'pipeline_status_changed_at', 'pipeline_note', 'pipeline_due',
                                  'pipeline_track'):
                        if dup.get(field):
                            primary[field] = dup[field]
                    carried['pipeline'] = True
                # 平台投递溯源是既成事实：主记录没有就上提（与管线状态独立，主记录可能只缺这一项）。
                if dup.get('applied_at') and not primary.get('applied_at'):
                    primary['applied_at'] = dup['applied_at']
                    if dup.get('applied_source'):
                        primary['applied_source'] = dup['applied_source']
                    carried['applied'] = True
                dup['duplicate_of'] = primary_id
                for field in ('starred', 'starred_at', 'pipeline_status', 'pipeline_status_changed_at',
                              'pipeline_note', 'pipeline_due', 'pipeline_track', 'applied_at', 'applied_source'):
                    dup.pop(field, None)
                conn.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(dup, ensure_ascii=False), job_id))
            primary['updated_at'] = now()
            conn.execute('UPDATE jobs SET payload=?, updated_at=? WHERE id=?',
                         (json.dumps(primary, ensure_ascii=False), primary['updated_at'], primary_id))
        return {'primary': primary, 'marked': len(duplicate_ids), 'carried': carried}

    def release_duplicates(self, ids):
        """拆开：清掉 duplicate_of，岗位恢复独立身份（重新进列表与统计）。
        之前上提到主记录的收藏/管线不回迁——那是一次显式合并动作，不能靠猜反向执行。"""
        released = 0
        with self.connection() as conn:  # 整批单事务（2026-11-28 审计 P1-5）
            conn.execute('BEGIN IMMEDIATE')
            for job_id in dict.fromkeys(ids):
                row = conn.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
                if row is None:
                    continue
                item = json.loads(row['payload'])
                if not item.get('duplicate_of'):
                    continue
                item.pop('duplicate_of', None)
                conn.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(item, ensure_ascii=False), job_id))
                released += 1
        return released

    def duplicate_groups(self):
        """现有重复组：主记录 + 其重复项的摘要；主记录已删除的孤儿自动晋升（清标记）。"""
        orphans = []
        with self.connection() as conn:
            rows = conn.execute("SELECT payload FROM jobs WHERE json_extract(payload,'$.duplicate_of') IS NOT NULL").fetchall()
            live_ids = {row['id'] for row in conn.execute('SELECT id FROM jobs').fetchall()} if rows else set()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            item = json.loads(row['payload'])
            target = str(item.get('duplicate_of') or '')
            if target not in live_ids:
                orphans.append(item['id'])
                continue
            grouped.setdefault(target, []).append(item)
        released = self.release_duplicates(orphans) if orphans else 0
        groups = []
        for primary_id, dups in grouped.items():
            primary = self.job(primary_id)
            if primary is None:
                continue
            def summary(item):
                return {'id': item.get('id'), 'title': item.get('title', ''), 'company': item.get('company', ''),
                        'location': item.get('location', ''), 'salary': item.get('salary', ''),
                        'source': item.get('source', ''), 'updated_at': item.get('updated_at', '')}
            groups.append({'primary': summary(primary), 'duplicates': [summary(item) for item in dups]})
        return {'groups': groups, 'promoted': released}

    def conversation(self, conversation_id, scope):
        encoded = json.dumps(scope, sort_keys=True, ensure_ascii=False)
        with self.connection() as conn:
            if conversation_id:
                row = conn.execute('SELECT scope,messages FROM conversations WHERE id=?', (conversation_id,)).fetchone()
                if row is None or row['scope'] != encoded:
                    raise ValueError('会话范围不匹配，请为当前范围新建对话')
                return conversation_id, json.loads(row['messages'])
            conversation_id = 'C-' + uuid.uuid4().hex
            # 显式列名（INSERT 一律不依赖物理列序）：conversations 的后 7 列来自 ALTER 追加，
            # 位置式 INSERT 在未来任何 ALTER 后会静默错位（历史踩过：source 进 created_at）。
            conn.execute('INSERT INTO conversations (id, scope, messages, title, created_at, updated_at, mode, model, llm_channel, permission_mode) VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (conversation_id, encoded, '[]', '', now(), now(), 'research', '', '', 'autonomous'))
        return conversation_id, []

    def create_conversation(self, scope, mode='research', model='', llm_channel='', permission_mode='autonomous', reasoning_level='', origin=''):
        conversation_id = 'C-' + uuid.uuid4().hex
        encoded = json.dumps(scope, sort_keys=True, ensure_ascii=False)
        with self.connection() as conn:
            # 显式列名（INSERT 一律不依赖物理列序）；reasoning_level 由推理档位功能追加（2026-12-05），
            # origin 由会话任务归组追加（2026-12-06）。
            conn.execute('INSERT INTO conversations (id,scope,messages,title,created_at,updated_at,mode,model,llm_channel,permission_mode,reasoning_level,origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                         (conversation_id, encoded, '[]', '', now(), now(), mode, model, llm_channel, permission_mode, reasoning_level, origin))
        return conversation_id

    @staticmethod
    def _stamp(entry):
        item = dict(entry)
        item.setdefault('id', 'M-' + uuid.uuid4().hex[:16])
        item.setdefault('ts', now())
        return item

    def _fill_message_ids(self, messages):
        changed = False
        for item in messages:
            if not item.get('id'):
                item.update(id='M-' + uuid.uuid4().hex[:16], ts=now())
                changed = True
        return changed

    def append_messages(self, conversation_id, entries):
        stamped = [self._stamp(entry) for entry in entries]
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT messages FROM conversations WHERE id=?', (conversation_id,)).fetchone()
            if row is None:
                raise ValueError('会话不存在')
            messages = json.loads(row[0])
            self._fill_message_ids(messages)
            messages = messages + stamped
            conn.execute('UPDATE conversations SET messages=?, updated_at=? WHERE id=?', (json.dumps(messages, ensure_ascii=False), now(), conversation_id))
        return stamped

    def append_conversation(self, conversation_id, message, answer):
        self.append_messages(conversation_id, [dict(role='user', content=message), dict(role='assistant', content=answer)])

    def list_conversations(self, scope, limit=200):
        encoded = json.dumps(scope, sort_keys=True, ensure_ascii=False)
        # 摘要字段（条数、首条用户消息）由 SQLite 的 JSON 函数在库侧计算：
        # 会话 messages 含完整 trace，逐会话 json.loads 只为了数个数在这里是纯开销。
        with self.connection() as conn:
            rows = conn.execute('''
                SELECT id,title,mode,model,llm_channel,permission_mode,reasoning_level,origin,updated_at,
                       json_array_length(messages) AS message_count,
                       (SELECT substr(CAST(json_extract(value,'$.content') AS TEXT),1,80)
                        FROM json_each(conversations.messages)
                        WHERE json_extract(value,'$.role')='user' LIMIT 1) AS preview
                FROM conversations WHERE scope=? ORDER BY updated_at DESC LIMIT ?''', (encoded, limit)).fetchall()
        return [dict(id=row['id'], title=row['title'] or row['preview'] or '新对话', mode=row['mode'] or 'research',
                     model=row['model'], llm_channel=row['llm_channel'] or '',
                     permission_mode=row['permission_mode'] or 'autonomous', reasoning_level=row['reasoning_level'] or '',
                     origin=row['origin'] or '',
                     updated_at=row['updated_at'], message_count=row['message_count'] or 0, preview=row['preview'] or '') for row in rows]

    def get_conversation(self, conversation_id, scope=None):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if row is None or (scope is not None and row['scope'] != json.dumps(scope, sort_keys=True, ensure_ascii=False)):
            raise ValueError('会话不存在或范围不匹配')
        messages = json.loads(row['messages'])
        if self._fill_message_ids(messages):
            with self.connection() as conn:
                conn.execute('UPDATE conversations SET messages=? WHERE id=?', (json.dumps(messages, ensure_ascii=False), conversation_id))
        return dict(id=row['id'], scope=json.loads(row['scope']), title=row['title'] or '新对话', mode=row['mode'] or 'research', model=row['model'], llm_channel=row['llm_channel'] or '', permission_mode=row['permission_mode'] or 'autonomous', reasoning_level=row['reasoning_level'] or '', origin=row['origin'] or '', created_at=row['created_at'], updated_at=row['updated_at'], messages=messages)

    def _conversation_row(self, conn, conversation_id, scope=None):
        row = conn.execute('SELECT scope,title,messages FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if row is None or (scope is not None and row['scope'] != json.dumps(scope, sort_keys=True, ensure_ascii=False)):
            raise ValueError('会话不存在或范围不匹配')
        return row

    def update_conversation(self, conversation_id, scope=None, *, title=None, mode=None, model=None, llm_channel=None, permission_mode=None, reasoning_level=None):
        fields, values = [], []
        if title is not None:
            fields.append('title=?')
            values.append(title[:100])
        if mode is not None:
            fields.append('mode=?')
            values.append(mode)
        if model is not None:
            fields.append('model=?')
            values.append(model[:200])
        if llm_channel is not None:
            fields.append('llm_channel=?')
            values.append(llm_channel[:100])
        if permission_mode is not None:
            fields.append('permission_mode=?')
            values.append(permission_mode)
        if reasoning_level is not None:
            fields.append('reasoning_level=?')
            values.append(reasoning_level)
        if not fields:
            return
        clause = ' AND scope=?' if scope is not None else ''
        with self.connection() as conn:
            cursor = conn.execute(f"UPDATE conversations SET {', '.join(fields)} WHERE id=?{clause}", values + [conversation_id] + ([json.dumps(scope, sort_keys=True, ensure_ascii=False)] if scope is not None else []))
            if cursor.rowcount == 0:
                raise ValueError('会话不存在或范围不匹配')

    def ensure_title(self, conversation_id, scope, title):
        """Set the auto title only when the conversation has no user-facing title yet."""
        with self.connection() as conn:
            row = self._conversation_row(conn, conversation_id, scope)
            if row['title']:
                return
            stored = json.loads(row['messages'])
            self._fill_message_ids(stored)
            conn.execute('UPDATE conversations SET title=?, messages=? WHERE id=?', (title[:100], json.dumps(stored, ensure_ascii=False), conversation_id))

    def delete_conversation(self, conversation_id, scope=None):
        clause = ' AND scope=?' if scope is not None else ''
        values = [conversation_id] + ([json.dumps(scope, sort_keys=True, ensure_ascii=False)] if scope is not None else [])
        with self.connection() as conn:
            cursor = conn.execute('DELETE FROM conversations WHERE id=?' + clause, values)
            if cursor.rowcount == 0:
                raise ValueError('会话不存在或范围不匹配')

    def delete_message(self, conversation_id, scope, message_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = self._conversation_row(conn, conversation_id, scope)
            messages = json.loads(row['messages'])
            index = next((i for i, item in enumerate(messages) if item.get('id') == message_id), None)
            if index is None:
                raise ValueError('消息不存在')
            # Deleting a user message takes its direct assistant reply with it.
            removed = 2 if messages[index].get('role') == 'user' and index + 1 < len(messages) and messages[index + 1].get('role') == 'assistant' else 1
            messages = messages[:index] + messages[index + removed:]
            conn.execute('UPDATE conversations SET messages=?, updated_at=? WHERE id=?', (json.dumps(messages, ensure_ascii=False), now(), conversation_id))

    def branch_for_edit(self, conversation_id, scope, message_id):
        """Create an independent history branch without copying runtime approvals."""
        original = self.get_conversation(conversation_id, scope)
        messages = original['messages']
        index = next((i for i, item in enumerate(messages) if item.get('id') == message_id), None)
        if index is None:
            raise ValueError('消息不存在')
        if messages[index].get('role') != 'user':
            raise ValueError('只能对用户消息执行重新生成')
        branch = self.create_conversation(scope, mode=original['mode'], model=original.get('model', ''), llm_channel=original.get('llm_channel', ''), permission_mode=original.get('permission_mode', 'autonomous'), reasoning_level=original.get('reasoning_level', ''))
        history = messages[:index]
        with self.connection() as conn:
            private_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_private_conversations'").fetchone()
            if private_table:
                conn.execute('INSERT OR IGNORE INTO agent_private_conversations(id) SELECT ? FROM agent_private_conversations WHERE id=?', (branch, conversation_id))
        self.append_messages(branch, history)
        self.ensure_title(branch, scope, (original.get('title') or '对话') + ' · 修订')
        return branch, history

    def supplement_job_description(self, job_id, description, source_note):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
            if row is None:
                raise ValueError('岗位不存在')
            item = json.loads(row['payload'])
            evidence = self._save_evidence(conn, dict(title=item['title'] + '（用户补录完整职责）', company=item['company'], kind='job_posting', text=description, source_note=source_note, original_job_id=job_id, url=''), 'user_import')
            conn.execute('INSERT OR IGNORE INTO job_evidence VALUES (?,?)', (job_id, evidence['id']))
            timestamp = now()
            item.update(description=description, description_status='complete', description_source='user', description_source_note=source_note, manual_description_at=timestamp, manual_description_evidence_id=evidence['id'], evidence_ids=[], updated_at=timestamp)
            conn.execute('UPDATE jobs SET payload=?, updated_at=? WHERE id=?', (json.dumps(item, ensure_ascii=False), timestamp, job_id))
        return self.job(job_id)

    def compress_conversation(self, conversation_id, boundary, summary, expected_ids=None):
        """Fold messages [0, boundary) behind a summary checkpoint inserted at boundary; nothing is deleted.

        Older messages keep a `compacted` flag so history builders can skip them while the
        UI still shows the originals; the checkpoint message itself stays in the model view.
        expected_ids makes the write compare-and-swap: if the conversation changed while the
        summary was being generated (a new message, an edit, a delete), nothing is written.
        """
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = self._conversation_row(conn, conversation_id)
            messages = json.loads(row['messages'])
            if expected_ids is not None and [item.get('id') for item in messages] != list(expected_ids):
                raise ValueError('会话在压缩期间发生了变化，请重试')
            if not 0 < boundary <= len(messages):
                raise ValueError('压缩边界无效')
            folded = 0
            for item in messages[:boundary]:
                if not item.get('compacted'):
                    item['compacted'] = True
                    folded += 1
            stamped = self._stamp(dict(role='assistant', kind='compaction', content=summary, compacted_count=folded))
            messages = messages[:boundary] + [stamped] + messages[boundary:]
            conn.execute('UPDATE conversations SET messages=?, updated_at=? WHERE id=?', (json.dumps(messages, ensure_ascii=False), now(), conversation_id))
        return dict(compacted_count=folded, summary_message_id=stamped['id'], message_count=len(messages))

    def archive_tool_result(self, conversation_id, tool_call_id, content):
        """响应式压缩的存档侧：把被改写为短桩的工具结果正文按 (会话, tool_call_id) 幂等落档。

        同一键重复压缩写同内容是 no-op；会话删除后残留行因 read 侧归属校验而不可达，
        由压缩动作的写入频率决定其体量（只存模型曾看到的截断后正文，≤TOOL_RESULT_CAP 字符/条）。
        """
        with self.connection() as conn:
            conn.execute('INSERT INTO agent_tool_archives VALUES (?,?,?,?,?) '
                         'ON CONFLICT(conversation_id, tool_call_id) DO NOTHING',
                         (conversation_id, tool_call_id, content, len(content), now()))

    def read_tool_archive(self, conversation_id, tool_call_id):
        """按会话归属读一条存档正文；不存在或会话不匹配返回 None（越权与缺失同口径，不区分）。"""
        with self.connection() as conn:
            row = conn.execute('SELECT content FROM agent_tool_archives WHERE conversation_id=? AND tool_call_id=?',
                               (conversation_id, tool_call_id)).fetchone()
        return row['content'] if row else None

    # -- 对话记忆（2026-11-25）：提取/召回/整理的存储侧，供 chat_memory.py 与管理端点使用 --

    def chat_memories(self, enabled_only=False):
        """全部对话记忆，按创建时间与插入顺序稳定排序（整表替换后同批条目保持合并清单顺序）。"""
        where = 'WHERE enabled=1' if enabled_only else ''
        with self.connection() as conn:
            rows = conn.execute(f'SELECT * FROM chat_memories {where} ORDER BY created_at, rowid', ()).fetchall()
        return [dict(row) for row in rows]

    def add_chat_memories(self, entries):
        """批量新增提取出的记忆（id/时间戳服务端生成；调用方已做过守卫与去重）。"""
        stamped = now()
        with self.connection() as conn:
            for item in entries:
                conn.execute('INSERT INTO chat_memories VALUES (?,?,?,?,?,?,?)',
                             ('M-' + uuid.uuid4().hex[:20], item['content'], str(item.get('tag') or '')[:40],
                              str(item.get('source_conversation_id') or '')[:100], 1, stamped, stamped))
        return self.chat_memories()

    def patch_chat_memory(self, memory_id, patch):
        """行级更新（目前只有 enabled 开关）；字段白名单防注入未知键。"""
        allowed = {key: patch[key] for key in ('enabled', 'content', 'tag') if key in patch}
        if not allowed:
            raise ValueError('没有可更新的字段')
        with self.connection() as conn:
            row = conn.execute('SELECT id FROM chat_memories WHERE id=?', (memory_id,)).fetchone()
            if row is None:
                raise ValueError('记忆不存在')
            if 'enabled' in allowed:
                conn.execute('UPDATE chat_memories SET enabled=? WHERE id=?', (1 if allowed['enabled'] else 0, memory_id))
            if 'content' in allowed:
                conn.execute('UPDATE chat_memories SET content=? WHERE id=?', (str(allowed['content'])[:300], memory_id))
            if 'tag' in allowed:
                conn.execute('UPDATE chat_memories SET tag=? WHERE id=?', (str(allowed['tag'])[:40], memory_id))
            conn.execute('UPDATE chat_memories SET updated_at=? WHERE id=?', (now(), memory_id))
        return self.chat_memory(memory_id)

    def chat_memory(self, memory_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM chat_memories WHERE id=?', (memory_id,)).fetchone()
        return dict(row) if row else None

    def delete_chat_memory(self, memory_id):
        with self.connection() as conn:
            cursor = conn.execute('DELETE FROM chat_memories WHERE id=?', (memory_id,))
            if cursor.rowcount == 0:
                raise ValueError('记忆不存在')

    def clear_chat_memories(self):
        """一键清空（管理入口用）；返回删除条数。"""
        with self.connection() as conn:
            cursor = conn.execute('DELETE FROM chat_memories')
        return cursor.rowcount

    def replace_chat_memories(self, entries):
        """整理合并的原子写入：整表替换为合并后的清单。调用方必须先留快照、失败时用旧清单重放本方法恢复。"""
        stamped = now()
        with self.connection() as conn:
            conn.execute('DELETE FROM chat_memories')
            for item in entries:
                conn.execute('INSERT INTO chat_memories VALUES (?,?,?,?,?,?,?)',
                             (item.get('id') or 'M-' + uuid.uuid4().hex[:20], item['content'],
                              str(item.get('tag') or '')[:40], str(item.get('source_conversation_id') or '')[:100],
                              1 if item.get('enabled', True) else 0, item.get('created_at') or stamped, stamped))

    @staticmethod
    def normalise_name(name):
        text = str(name or '').strip().replace('\u3000', ' ')
        text = unicodedata.normalize('NFKC', text)
        # 空白一律删除而非压成空格：'A B' 与 'AB' 是同一家，留下空格就把同一个名字拆成两个实体。
        return re.sub(r'\s+', '', text)

    def find_company(self, name, credit_code=''):
        """Read-only twin of `resolve_company`: same normalisation, same strong key, no row written.

        读路径写实体等于让一次拼错的查询在库里留下永久记录，所以这里只 SELECT：找不到就返回 None。
        身份键的算法必须和 `resolve_company` 保持一致，否则同一个名字在读写两侧会指向两个实体。
        与 resolve 同口径（2026-12-09）：强键没命中且未带码时，按名/别名找已绑码实体——
        岗位侧按短名读报告才能读到确认主体实体名下的计算结果，否则采集落了 A 实体、
        读取还在查裸名实体，报告永远空白。
        """
        cleaned = self.normalise_name(name)
        if not cleaned:
            raise ValueError('公司名称不能为空')
        code = str(credit_code or '').strip().upper()
        if not code:
            # 与 resolve 同序：先按名/别名找已绑码实体，裸名强键行不能抢走确认过的身份。
            with self.connection() as conn:
                bound = self._find_entity_by_name(conn, cleaned)
            if bound and str(bound.get('credit_code') or '').strip():
                return bound
        company_id = 'CO-' + digest(code or cleaned)[:24]
        with self.connection() as conn:
            row = conn.execute('SELECT payload FROM companies WHERE id=?', (company_id,)).fetchone()
        return json.loads(row['payload']) if row else None

    def _bound_entity_by_name(self, conn, cleaned):
        """按规范化名 / 别名找**已绑信用代码**的实体（纯 SQL，落库事务内逐条调用也便宜）。找不到返回 None。"""
        row = conn.execute("""SELECT payload FROM companies WHERE credit_code<>''
                              AND (name=? OR EXISTS (SELECT 1 FROM json_each(companies.aliases) WHERE json_each.value=?))
                              LIMIT 1""", (cleaned, cleaned)).fetchone()
        try:
            return json.loads(row['payload']) if row else None
        except ValueError:
            return None

    def _register_company(self, conn, name):
        """证据 / 岗位落库时登记其公司主体，口径与 resolve_company 一致：名字或别名已经指向一个
        已绑信用代码的实体就原样返回、不写行。

        2026-12-11 批次 6 连带修：此前这里无条件按裸名 upsert——主体确认后每存一条证据（包括每次
        报告重算落的本地信号）就重建一行同名裸名实体，生产库里 3 组「同名双行」由此而来，
        合并多少次都会被下一次存证写回来。没绑码的照旧登记裸名（错合并比漏登记更糟，不做变体合并）。"""
        cleaned = self.normalise_name(name)
        if not cleaned:
            return None
        return self._bound_entity_by_name(conn, cleaned) or self._upsert_company(conn, name)

    def _upsert_company(self, conn, name, credit_code='', aliases=()):
        """resolve_company 的身份与合并逻辑，跑在调用方已打开的连接里（落库事务内登记主体时用）。"""
        cleaned = self.normalise_name(name)
        if not cleaned:
            raise ValueError('公司名称不能为空')
        code = str(credit_code or '').strip().upper()
        identity = code or cleaned
        company_id = 'CO-' + digest(identity)[:24]
        row = conn.execute('SELECT payload FROM companies WHERE id=?', (company_id,)).fetchone()
        known = json.loads(row['payload']) if row else dict(id=company_id, name=cleaned, credit_code=code, aliases=[], created_at=now())
        merged = {self.normalise_name(a) for a in [*known['aliases'], *aliases, cleaned] if str(a).strip()}
        merged.discard(known['name'])
        known['aliases'] = sorted(merged)
        known['updated_at'] = now()
        conn.execute('INSERT INTO companies VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,credit_code=excluded.credit_code,aliases=excluded.aliases,payload=excluded.payload,updated_at=excluded.updated_at',
                     (company_id, known['name'], known['credit_code'], json.dumps(known['aliases'], ensure_ascii=False), json.dumps(known, ensure_ascii=False), known['updated_at']))
        return known

    def resolve_company(self, name, credit_code='', aliases=()):
        """Exact normalised match or credit code only; a wrong merge is worse than a miss.

        未带码时先按名/别名找已绑码实体（2026-12-09 修主体确认断链）：用户在快查页确认过
        主体的搜索词/别名必须解析到同一个实体，否则岗位侧按短名采集会另开一个裸名实体，
        主体确认闸门永远过不去。已绑码实体命中即原样返回（不写行）；没命中才按规范化名
        登记裸名实体（行为同旧）。
        """
        cleaned = self.normalise_name(name)
        if not cleaned:
            raise ValueError('公司名称不能为空')
        code = str(credit_code or '').strip().upper()
        if not code:
            with self.connection() as conn:
                bound = self._find_entity_by_name(conn, cleaned)
            if bound and str(bound.get('credit_code') or '').strip():
                return bound
        with self.connection() as conn:
            return self._upsert_company(conn, name, credit_code, aliases)

    def confirm_identity(self, name, credit_code, search_keyword=''):
        """主体确认（2026-12-04）：把用户从候选中选定的信用代码绑定到该规范化名实体上。

        名字只是搜索词，信用代码才是身份——绑定后实体进入 confirmed 态，后续采集/归并全走强键。
        该名已绑定**不同**码（同名不同主体的另一家）时拒绝并提示核对，绝不覆盖——错绑与错合并
        同样不可逆。绑定按「信用代码身份键」落库，旧裸名实体（若有）的别名并入强键实体，本体
        名下的既有证据/岗位保持原样（存量不追溯，只保证新采集走对实体）。

        search_keyword（2026-12-09）：发起这次检索的原始搜索词（岗位侧公司名常是简称），
        一并登记为别名——否则确认绑在工商全名实体上，岗位侧按短名采集解析不到它，
        闸门依旧报「主体尚未确认」（实测踩过：杭州分公司简称对不上全名实体）。
        """
        cleaned = self.normalise_name(name)
        code = str(credit_code or '').strip().upper()
        if not cleaned:
            raise ValueError('公司名称不能为空')
        if not re.fullmatch(r'[0-9A-Z]{18}', code):
            raise ValueError('统一社会信用代码必须是 18 位数字或大写字母')
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            bound = self._find_entity_by_name(conn, cleaned)
            if bound and str(bound['credit_code'] or '').strip() and bound['credit_code'] != code:
                raise ValueError(f'「{cleaned}」已绑定不同的统一社会信用代码（{bound["credit_code"]}），'
                                 '同名不同主体各自独立；请核对目标公司后再确认')
            # 旧裸名实体（若有）：吸收它的别名进强键实体，本体保持原样不删。
            legacy_id = 'CO-' + digest(cleaned)[:24]
            legacy = conn.execute('SELECT aliases FROM companies WHERE id=?', (legacy_id,)).fetchone()
            aliases = json.loads(legacy['aliases']) if legacy else []
            keyword = self.normalise_name(search_keyword)
            if keyword and keyword != cleaned:
                aliases = [*aliases, keyword]
            entity = self._upsert_company(conn, cleaned, credit_code, aliases)
        return entity

    def set_patent_applicants(self, name, applicants):
        """专利申请人确认（2026-12-10）：分公司专利常登记在母公司等关联主体名下。

        GP assignee 没有信用代码可对，归属没有强键——只对已确认主体（绑定了信用代码）
        开放，且必须用户显式确认（宽匹配发现候选噪音极大，实测同词根能捞出外国大学，
        绝不自动归属）。整表替换：用户每次给出完整清单，清空传空数组。落库后专利采集按
        「登记名 + 这些申请人」OR 并集检索（专利族口径天然去重）。
        """
        cleaned = self.normalise_name(name)
        if not cleaned:
            raise ValueError('公司名称不能为空')
        names = []
        for item in applicants or []:
            text = str(item or '').replace('"', '').strip()[:120]
            if text and text not in names:
                names.append(text)
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            entity = self._find_entity_by_name(conn, cleaned)
            if entity is None or not str(entity.get('credit_code') or '').strip():
                raise ValueError('主体尚未确认（未绑定统一社会信用代码）：专利申请人只对已确认主体登记，'
                                 '请先在公司快查页确认主体后再设置')
            payload = dict(entity)
            payload['patent_applicants'] = names
            payload['updated_at'] = now()
            conn.execute('UPDATE companies SET payload=?, updated_at=? WHERE id=?',
                         (json.dumps(payload, ensure_ascii=False), payload['updated_at'], entity['id']))
        return payload

    def _find_entity_by_name(self, conn, cleaned):
        """按规范化名/别名找已登记实体（连接内复用）；找不到返回 None。

        同一名/别名可能同时命中裸名实体与已绑码实体（确认主体前按搜索词落过裸名行）：
        已绑码实体优先返回——用户确认过的身份强于搜索词裸名，采集与读取才能全链对准一家。
        """
        fallback = None
        for row in conn.execute('SELECT id, payload FROM companies').fetchall():
            try:
                entity = json.loads(row['payload'])
            except ValueError:
                continue
            names = {self.normalise_name(entity.get('name') or ''),
                     *(self.normalise_name(a) for a in entity.get('aliases') or [])}
            if cleaned not in names:
                continue
            if str(entity.get('credit_code') or '').strip():
                return entity
            fallback = fallback or entity
        return fallback

    def identity_state(self, name, credit_code=''):
        """实体当前的身份确认态（只读）：confirmed=已绑信用代码；unconfirmed=只有名字。

        按名/别名在全库匹配（确认后的实体以信用代码为身份键，裸名只出现在 name/alias 上）；
        读路径不落库：名字拼写错误在这里也不会写出 companies 行。找不到实体返回 None。
        """
        cleaned = self.normalise_name(name)
        if not cleaned:
            raise ValueError('公司名称不能为空')
        with self.connection() as conn:
            entity = self._find_entity_by_name(conn, cleaned)
        if entity is None:
            return None
        return dict(entity=entity,
                    state='confirmed' if str(entity.get('credit_code') or '').strip() else 'unconfirmed')

    def save_signal(self, signal):
        item = signal.model_dump()
        identity = digest(json.dumps([item['company_id'], item['rule'], item['evidence_id'],
                                      item['observed_at'], json.dumps(item['value'], sort_keys=True, ensure_ascii=False)], ensure_ascii=False))
        item.update(id='S-' + identity[:24], created_at=now())
        with self.connection() as conn:
            conn.execute('INSERT OR IGNORE INTO company_signals VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (item['id'], item['company_id'], identity, item['rule'], item['dimension'],
                          item['source_class'], item['evidence_id'], item['observed_at'],
                          json.dumps(item, ensure_ascii=False), item['created_at']))
        return item

    def signals(self, company_id, ttl_days=None):
        """Latest collection per rule; TTL marks staleness instead of silently dropping data."""
        with self.connection() as conn:
            # collected_at 只存在 payload 里（建表脚本无此列），照 page() 的做法用 json_extract 排序。
            rows = conn.execute("SELECT payload FROM company_signals WHERE company_id=? ORDER BY json_extract(payload,'$.collected_at') DESC, rowid DESC", (company_id,)).fetchall()
        seen, result = set(), []
        for row in rows:
            item = json.loads(row['payload'])
            if item['rule'] in seen:
                continue
            seen.add(item['rule'])
            limit = (ttl_days or {}).get(item['rule'])
            stale = True
            if limit:
                try:
                    # 计划原文用 .days 取整，400 天 1 秒会被截成 400，边界上恰好漏报过期；改成整段时长比较（也是 timedelta 这个导入的用途）。
                    stale = (datetime.now(timezone.utc) - datetime.fromisoformat(item['collected_at'])) > timedelta(days=limit)
                except ValueError:
                    stale = True
            item['stale'] = stale
            result.append(item)
        return result

    def raw_signals(self, company_id):
        # 排序要全序：同一 rule 可以有多条来自不同出处的信号，只按 rule 排时并列行的先后取决于查询计划，
        # 那会让同一批输入算出不同的 input_hash。
        with self.connection() as conn:
            return [dict(row) for row in conn.execute('SELECT id,payload FROM company_signals WHERE company_id=? ORDER BY rule,id', (company_id,)).fetchall()]

    # ── 工资基线（2026-11-17，人社局工资指导价位的手动导入）──────────────────
    # 身份 = 城市×职类×学历×年份：重复导入同一行是更新而不是新增（官方一年发一版，重导最新版
    # 是日常动作）。基线只作 pay_analysis 的同城对照兜底，出处始终写「官方指导价位导入」，
    # 与招聘报价中位数严格区分口径。

    def save_wage_baselines(self, rows):
        saved = 0
        with self.connection() as conn:
            for row in rows:
                identity = digest(json.dumps([row['city'], row['role'], row['education'], row['year']], ensure_ascii=False))
                conn.execute('INSERT INTO wage_baselines VALUES (?,?,?,?,?,?,?,?) '
                             'ON CONFLICT(id) DO UPDATE SET monthly_median=excluded.monthly_median, note=excluded.note, created_at=excluded.created_at',
                             ('W-' + identity[:24], row['city'], row['role'], row['education'], row['year'],
                              row['monthly_median'], row.get('note', ''), now()))
                saved += 1
        return saved

    def wage_baselines(self):
        """全量基线，同键多年份按年份倒序（取数方拿第一行即最新版）。"""
        with self.connection() as conn:
            rows = conn.execute('SELECT id, city, role, education, year, monthly_median, note, created_at '
                                'FROM wage_baselines ORDER BY city, role, education, year DESC').fetchall()
        return [dict(row) for row in rows]

    def delete_wage_baseline(self, baseline_id):
        with self.connection() as conn:
            return conn.execute('DELETE FROM wage_baselines WHERE id=?', (baseline_id,)).rowcount

    def save_reliability(self, report):
        with self.connection() as conn:
            # 同一输入重算时原位更新而不是 IGNORE：TTL 过期这类判定随时间变化而输入哈希不变，
            # IGNORE 会把新算的报告静默丢掉，重算响应与库里 latest 各说各话（打开详情即自动
            # 重算后这种漂移每次刷新都会发生）。历史仍按输入变化记行：同输入永远只有一行。
            conn.execute('INSERT INTO company_reliability VALUES (?,?,?,?) '
                         'ON CONFLICT(company_id, input_hash) DO UPDATE SET created_at=excluded.created_at, payload=excluded.payload',
                         (report['company_id'], report['input_hash'], report['computed_at'], json.dumps(report, ensure_ascii=False)))

    def latest_reliability(self, company_id):
        with self.connection() as conn:
            row = conn.execute('SELECT payload FROM company_reliability WHERE company_id=? ORDER BY created_at DESC LIMIT 1', (company_id,)).fetchone()
        return json.loads(row['payload']) if row else None

    def reliability_history(self, company_id):
        with self.connection() as conn:
            return [json.loads(row['payload']) for row in conn.execute('SELECT payload FROM company_reliability WHERE company_id=? ORDER BY created_at', (company_id,)).fetchall()]

    @staticmethod
    def _jobs_counts(conn):
        """按规范化公司名统计已存岗位数（一条 GROUP BY 在库侧归并）：compare 候选与主体归并页共用。"""
        counts = {}
        for row in conn.execute("SELECT json_extract(payload,'$.company') AS company, count(*) AS n FROM jobs GROUP BY json_extract(payload,'$.company')"):
            name = Repository.normalise_name(row['company'])
            if name:
                counts[name] = counts.get(name, 0) + row['n']
        return counts

    @staticmethod
    def _entity_jobs_count(counts, name, aliases):
        names = {Repository.normalise_name(value) for value in [name, *aliases] if str(value or '').strip()}
        return sum(counts.get(value, 0) for value in names)

    def compare_page(self, q='', page_size=50):
        """横评选择器的候选列表：实体表全量（含还没算过参考分的），LEFT JOIN 各自最新一份报告概要。

        分数与覆盖度照实带出 null——没算过就是没算过，绝不补 0 伪装成低分。
        排序（2026-12-06）：有岗位或已出分的公司排前、名称前缀命中次之、同档内按名称——
        检索「术也」时已建档的目标公司不该排在同名陌生主体后面。这不是评分榜单：
        排序只看数据完备度，名次语义留给页面上的图表与用户自己。
        jobs_count 是该实体口径（名称+别名规范化归并）下的已存岗位数：横评的主要数据面就是
        岗位，检索时看得见哪家有料、哪家只是登记过主体。
        """
        with self.connection() as conn:
            rows = conn.execute("""
                SELECT c.name AS company, c.credit_code AS credit_code, c.aliases AS aliases,
                       json_extract(r.payload, '$.score') AS score,
                       json_extract(r.payload, '$.confidence') AS confidence,
                       r.created_at AS computed_at
                FROM companies c
                LEFT JOIN (SELECT company_id, payload, created_at, rowid,
                                  ROW_NUMBER() OVER (PARTITION BY company_id ORDER BY created_at DESC, rowid DESC) AS rn
                           FROM company_reliability) r ON r.company_id = c.id AND r.rn = 1
                WHERE instr(lower(c.name), lower(?)) > 0
                ORDER BY c.name LIMIT ?""", (q, page_size)).fetchall()
            # jobs_count 用一条 GROUP BY 在库侧归并，替代全量 jobs() 的逐行遍历。
            counts = self._jobs_counts(conn)
        result = []
        for row in rows:
            item = dict(row)
            try:
                aliases = json.loads(item.pop('aliases') or '[]')
            except ValueError:
                aliases = []
            item['jobs_count'] = self._entity_jobs_count(counts, item['company'], aliases)
            result.append(item)
        needle = q.strip().lower()
        result.sort(key=lambda item: (
            0 if (item['jobs_count'] > 0 or item['score'] is not None) else 1,
            0 if needle and item['company'].lower().startswith(needle) else 1,
            item['company'],
        ))
        return dict(companies=result)

    # ── 主体归并：合并=别名并集+迁移附属行+删被并方实体；拆分=别名独立重建实体。 ──
    # jobs/evidence 只存原始公司名，读路径一律按「实体名+别名」的规范化集合匹配，所以合并不需要
    # 回填任何岗位行；需要搬家的只有按 company_id 外键挂着的 company_signals / company_reliability
    # （外键 PRAGMA 是开着的，直接删实体行会炸）。

    def list_merge_entities(self):
        """主体归并页的实体全量列表：名称、别名、岗位数。按岗位数排序，数据多的主体排前面。"""
        with self.connection() as conn:
            rows = conn.execute("SELECT id, name, credit_code, aliases, payload FROM companies ORDER BY name").fetchall()
            counts = self._jobs_counts(conn)
        entities = []
        for row in rows:
            try:
                aliases = json.loads(row['aliases'] or '[]')
            except ValueError:
                aliases = []
            entities.append(dict(id=row['id'], name=row['name'], credit_code=row['credit_code'],
                                 aliases=aliases, jobs_count=self._entity_jobs_count(counts, row['name'], aliases)))
        entities.sort(key=lambda item: (-item['jobs_count'], item['name']))
        return entities

    def merge_companies(self, primary_id, secondary_id):
        """把 secondary 实体并入 primary：别名并集、附属行迁移、删被并方实体行，单事务完成。

        primary/secondary 存疑时由调用方（LLM 判定或人工选择）决定方向；这里只管原子地搬家。
        信号直接 UPDATE company_id（行 id/identity 不变）；报告撞主名方同 input_hash 时跳过并
        丢弃被并方那份——报告是派生数据，合并后重算即恢复，不值得为此让合并失败。
        """
        if primary_id == secondary_id:
            raise ValueError('不能把公司主体并入它自己')
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = {row['id']: row for row in conn.execute(
                'SELECT id, name, credit_code, aliases, payload FROM companies WHERE id IN (?, ?)',
                (primary_id, secondary_id))}
            if primary_id not in rows or secondary_id not in rows:
                raise ValueError('公司主体不存在或已被合并')
            primary, secondary = rows[primary_id], rows[secondary_id]
            # 信用代码是身份，而合并只留主名这一行（2026-12-11）：两家绑了不同代码 = 两个法人
            # （子公司 / 关联公司），并了就丢掉一个用户确认过的主体；有码方被并进裸名同理。
            # 两种都在这唯一的落库入口拒绝，手动合并 / 对调 / 建议合并都绕不过。
            if primary['credit_code'] and secondary['credit_code'] and primary['credit_code'] != secondary['credit_code']:
                raise ValueError(f'「{primary["name"]}」与「{secondary["name"]}」登记了不同的统一社会信用代码，'
                                 '不是同一主体；子公司 / 关联公司保持隔离，不合并')
            if secondary['credit_code'] and not primary['credit_code']:
                raise ValueError(f'「{secondary["name"]}」已登记统一社会信用代码，必须由它做主名（代码才是身份）')
            entity = json.loads(primary['payload'])
            try:
                absorbed = json.loads(secondary['aliases'] or '[]')
            except ValueError:
                absorbed = []
            merged = {self.normalise_name(value) for value in [*entity['aliases'], *absorbed, secondary['name']]
                      if str(value or '').strip()}
            merged.discard(entity['name'])
            entity['aliases'] = sorted(merged)
            entity['updated_at'] = now()
            conn.execute('UPDATE companies SET aliases=?, payload=?, updated_at=? WHERE id=?',
                         (json.dumps(entity['aliases'], ensure_ascii=False), json.dumps(entity, ensure_ascii=False),
                          entity['updated_at'], primary_id))
            # 附属行搬家用 UPDATE 改 company_id（行 id 与 identity 不变，天然不撞键）；
            # 报告的 PK 含 company_id，主名方已有同 input_hash 的报告时 UPDATE OR IGNORE 跳过，
            # 残留在被并方名下的行随 DELETE 丢弃——报告是派生数据，合并后重算即恢复。
            conn.execute('UPDATE company_signals SET company_id=? WHERE company_id=?', (primary_id, secondary_id))
            conn.execute('UPDATE OR IGNORE company_reliability SET company_id=? WHERE company_id=?',
                         (primary_id, secondary_id))
            conn.execute('DELETE FROM company_reliability WHERE company_id=?', (secondary_id,))
            conn.execute('DELETE FROM companies WHERE id=?', (secondary_id,))
        return entity

    def split_alias(self, company_id, alias):
        """把别名从实体拆出去独立成新实体：只动别名表，signals/报告不回迁（拆分后各自重算）。"""
        cleaned = self.normalise_name(alias)
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT payload FROM companies WHERE id=?', (company_id,)).fetchone()
            if row is None:
                raise ValueError('公司主体不存在')
            entity = json.loads(row['payload'])
            aliases = [value for value in entity.get('aliases', []) if self.normalise_name(value) != cleaned]
            if len(aliases) == len(entity.get('aliases', [])):
                raise ValueError('这个名字不是该主体的别名，无法拆分')
            entity['aliases'] = aliases
            entity['updated_at'] = now()
            conn.execute('UPDATE companies SET aliases=?, payload=?, updated_at=? WHERE id=?',
                         (json.dumps(entity['aliases'], ensure_ascii=False), json.dumps(entity, ensure_ascii=False),
                          entity['updated_at'], company_id))
            reborn = self._upsert_company(conn, cleaned)
        return reborn

    def add_merge_proposal(self, name_a, name_b, reason, allow_same_name=False):
        """登记一对合并候选（pending）。同一对（任一方向）出现过任何状态就跳过：pending/accepted
        不重复提，dismissed 的也不重提——用户明确忽略过的一对，下一轮扫描再弹出来只是打扰。

        allow_same_name（2026-12-11 批次 6）：两边名字相同的一对默认拒收（防自合并）；主体确认会留下
        「裸名行 + 代码行」两行同名实体，把它们并回去的建议是合法的，扫描显式放开这一种。"""
        a, b = self.normalise_name(name_a), self.normalise_name(name_b)
        if not a or not b or (a == b and not allow_same_name):
            return None
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute('''SELECT 1 FROM company_merge_proposals
                WHERE (company_a=? AND company_b=?) OR (company_a=? AND company_b=?)''',
                (a, b, b, a)).fetchone()
            if existing:
                return None
            proposal_id = 'CM-' + uuid.uuid4().hex[:16]
            conn.execute('INSERT INTO company_merge_proposals VALUES (?,?,?,?,?,?,?)',
                         (proposal_id, a, b, str(reason)[:2000], 'pending', now(), ''))
            row = conn.execute('SELECT * FROM company_merge_proposals WHERE id=?', (proposal_id,)).fetchone()
        return dict(row)

    def list_merge_proposals(self, limit=100):
        """pending 在前、resolved 按时间倒序：归并页一次拉全，徽标数取 pending 条数。"""
        with self.connection() as conn:
            rows = conn.execute('''SELECT * FROM company_merge_proposals
                ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at DESC, id LIMIT ?''',
                (limit,)).fetchall()
        return [dict(row) for row in rows]

    def merge_proposal(self, proposal_id):
        """只读一条合并建议（不改状态）：accept 端点先读校验、合并成功才落 accepted，
        避免「先标 accepted 再合并」两段事务在合并失败时把建议白白消耗。"""
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM company_merge_proposals WHERE id=?', (proposal_id,)).fetchone()
        if row is None:
            raise ValueError('合并建议不存在')
        if row['status'] != 'pending':
            raise ValueError('这条合并建议已经处理过了')
        return dict(row)

    def resolve_merge_proposal(self, proposal_id, status):
        """pending → accepted/dismissed 的单向流转；返回该 proposal（含双方规范化名），供调用方执行合并。"""
        if status not in ('accepted', 'dismissed'):
            raise ValueError('合并建议只能被接受或忽略')
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM company_merge_proposals WHERE id=?', (proposal_id,)).fetchone()
            if row is None:
                raise ValueError('合并建议不存在')
            if row['status'] != 'pending':
                raise ValueError('这条合并建议已经处理过了')
            conn.execute('UPDATE company_merge_proposals SET status=?, resolved_at=? WHERE id=?',
                         (status, now(), proposal_id))
            updated = conn.execute('SELECT * FROM company_merge_proposals WHERE id=?', (proposal_id,)).fetchone()
        return dict(updated)
