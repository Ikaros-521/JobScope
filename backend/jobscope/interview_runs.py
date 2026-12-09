"""模拟面试的运行管理：出题/对话/复盘/参考答案四类后台 run 共用一个注册表，一场次同时一个。

与 analyze_runs 同一套模式：RunHandle 事件日志 + SSE 重放（断线重连从头重建状态），
取消是合作式——流式对话在 chunk 间退出（register_abort 关底层连接即时打断），
复盘的逐题调用在题间边界退出。事件序列 start → delta/reasoning_delta… → done|error|cancelled → end；
done 携带完整场次快照（worker 先落库再推送）。

参考答案（2026-12-09）：面试进行中按题生成、只进场次片段不进对话消息（面试官上下文
看不到）。与对话轮沿用同一互斥：worker 各持 session 快照整包落库，并行跑会互相覆盖。
"""
import json
import logging
import threading
import time
import uuid

from .chat_runs import RunHandle
from . import drill
from .interview import (ADVANCE_TOOL, build_interviewer_system, build_persona, build_question_plan,
                        generate_reference_answer, generate_report)
from .model_transport import output_budget
from .repository import now
from .run_registry import RunRegistry
from .semantic import RunCancelled
from .model_transport import stream_turn
from .settings import ModelSettings, use_config

logger = logging.getLogger(__name__)

INTERVIEW_SCOPE_PREFIX = 'interview'


def interview_scope(session_id):
    """面试对话挂在独立 scope 下，不混入岗位/公司对话列表。"""
    return dict(kind='interview', session_id=session_id)


def new_session(*, persona_id, round_id, intensity, question_count, material,
                company_style='generic', job_title='', company_name=''):
    """建场次：画像编译成三段式快照存进 payload（预设后续升级不影响已开场次）。

    岗位锚点优先级：材料（岗位库/粘贴JD）> 入参 job_title > 画像岗位类型。

    错题强化场次（material.drills 非空）：题量=错题数，每道错题一道变式题；标题后缀
    区分于常规场次。drills 是 drill.prepare 落下的快照，来源记录之后被删也不影响本场。
    """
    persona = build_persona(persona_id, round_id, intensity, company_style=company_style,
                            job_title=job_title or material.get('job_title', ''),
                            company_name=company_name or material.get('company', ''))
    session_id = 'I-' + uuid.uuid4().hex
    label = ' · '.join(part for part in (material.get('company') or persona['company_name'],
                                         material.get('job_title') or persona['job_title']) if part)
    drills = material.get('drills') or []
    # 强化场把类型放在标题最前：侧栏很窄，放在末尾时长岗位名折行会把「错题强化」拆出孤字。
    title = f'错题强化 · {label or persona["name"]}' if drills else f'{label or persona["name"]} 模拟面试'
    return dict(
        id=session_id, title=title,
        job_id=material.get('job_id', ''), company=material.get('company', ''), job_title=material.get('job_title', ''),
        persona=persona, material=material,
        config=dict(question_count=len(drills) if drills else question_count, intensity=intensity,
                    preset_id=persona_id, company_style=company_style),
        question_plan=None, progress=dict(phase='opening', current_index=0, segments=[], rounds=0),
        status='planning', report=None, conversation_id='', created_at=now(),
    )


class InterviewManager:
    """In-process registry of interview runs; one active run per session."""

    def __init__(self, repo):
        self.repo = repo
        self._registry = RunRegistry()
        self._sweep_stale()

    def _sweep_stale(self):
        """启动清扫（2026-11-27）：上一进程遗留的 planning/reporting 场次没有活 run 兜着
        （run 只在进程内，服务重启即消失），不回滚就永久 409——出题中不能对话，复盘中不能
        出复盘。口径同复盘 worker 的失败回滚：出题中断回 failed（场次可见可删，UI 已有
        「删除本场后重新开一场」的文案）；复盘中断有旧报告回 done（面试已结束不重开），
        否则回 live 可再次发起复盘。"""
        for summary in self.repo.interview_sessions(limit=200):
            if summary['status'] not in ('planning', 'reporting'):
                continue
            session = self.repo.get_interview_session(summary['id'])
            if session is None:
                continue
            session['status'] = 'failed' if summary['status'] == 'planning' else \
                ('done' if session.get('report') else 'live')
            self.repo.save_interview_session(session)

    def get(self, run_id):
        return self._registry.get(run_id)

    def active_for_session(self, session_id):
        return self._registry.find(lambda handle: getattr(handle, 'session_id', '') == session_id and not handle.done)

    # ---- 三类入口：出题（建场后自动）/ 对话轮 / 复盘 ----

    def _start(self, session, *, kind, target, args=(), after_register=None):
        """查重+登记走 run_registry 基座（同一把锁，并发双击不再起两份）；同场次已有活动
        run 时返回 reused=True，由调用方按各自语义抛忙碌错。"""
        return self._registry.start(
            build=lambda: self._new_handle(session, kind),
            conflict=lambda handle: getattr(handle, 'session_id', '') == session['id'] and not handle.done,
            start_payload=lambda handle: dict(run_id=handle.id, session_id=session['id'], kind=kind),
            after_register=after_register, target=target, args=args)

    def start_plan(self, session):
        handle, reused = self._start(session, kind='plan', target=self._plan_execute, args=(session,))
        if reused:
            raise ValueError('当前场次正在生成，请等待完成或先停止')
        return handle

    def start_turn(self, session, answer=''):
        """追加一轮对话。answer 为空表示开场（面试官自我介绍+第一题）。"""
        conversation_id = session['conversation_id']
        if answer.strip():
            self.repo.append_messages(conversation_id, [dict(role='user', content=answer.strip())])
            self._record_answer(session, answer.strip())
        handle, reused = self._start(session, kind='turn', target=self._turn_execute, args=(session,))
        if reused:
            raise ValueError('当前场次正在生成，请等待完成或先停止')
        return handle

    def start_report(self, session):
        # 翻状态落库放在查重之后（after_register 在锁内、worker 起来前执行）：
        # 并发双击复盘曾被先落 'reporting' 再抛忙碌，把状态毒留在场子上。
        def persist_reporting(handle):
            session['status'] = 'reporting'
            self.repo.save_interview_session(session)

        handle, reused = self._start(session, kind='report', target=self._report_execute,
                                     args=(session,), after_register=persist_reporting)
        if reused:
            raise ValueError('当前场次正在生成，请等待完成或先停止')
        return handle

    def start_reference(self, session, question_index=None):
        """过程中生成参考答案：question_index=None 为一键全部（考前题单页批量备课）。
        与对话轮/复盘同一互斥：worker 各持 session 快照整包落库，并行跑会互相
        覆盖（慢写覆盖快写），不做并发放行。"""
        handle, reused = self._start(session, kind='reference', target=self._reference_execute,
                                     args=(session, question_index))
        if reused:
            raise ValueError('当前场次正在生成，请等待完成或先停止')
        return handle

    def _new_handle(self, session, kind):
        handle = RunHandle(uuid.uuid4().hex, '', None)
        handle.session_id = session['id']
        handle.kind = kind  # 快照端点据此区分 run 类别（前端刷新续接分流用）
        handle.error = None
        return handle

    # ---- worker：出题 ----

    def _plan_execute(self, handle, session):
        started = time.time()
        try:
            persona, material, config = session['persona'], session['material'], session['config']
            # worker 线程收不到请求中间件挂的线程级模型配置（contextvar 不跨线程）：
            # 必须显式组装生效配置（含「分析」绑定与对话模型回落），否则回落环境变量 → 地址为空。
            with use_config(ModelSettings(self.repo).effective()):
                plan = build_question_plan(persona, material, question_count=config.get('question_count', 8))
            session['question_plan'] = plan
            session['status'] = 'ready'
            conversation_id = self.repo.create_conversation(interview_scope(session['id']), mode='interview')
            session['conversation_id'] = conversation_id
            session = self.repo.save_interview_session(session)
            logger.info('模拟面试出题完成 session=%s 题数=%s 用时=%.0fs', session['id'], len(plan['questions']), time.time() - started)
            handle.push('done', dict(kind='plan', session=session))
        except RunCancelled:
            session['status'] = 'ready' if session.get('question_plan') else 'failed'
            self.repo.save_interview_session(session)
            handle.push('cancelled', dict(run_id=handle.id))
        except ValueError as exc:
            logger.warning('模拟面试出题失败 session=%s：%s', session['id'], exc)
            session['status'] = 'failed'
            self.repo.save_interview_session(session)
            handle.error = str(exc)
            handle.push('error', dict(message=str(exc)))
        except Exception:
            logger.exception('模拟面试出题异常 session=%s', session['id'])
            session['status'] = 'failed'
            self.repo.save_interview_session(session)
            handle.error = '出题失败，请稍后重试'
            handle.push('error', dict(message=handle.error))
        finally:
            handle.finish()

    # ---- worker：对话轮 ----

    def _turn_execute(self, handle, session):
        started = time.time()
        try:
            conversation_id = session['conversation_id']
            history = self.repo.get_conversation(conversation_id)['messages']
            phase = session['progress'].get('phase', 'opening')
            system = build_interviewer_system(session['persona'], session['material'], session['question_plan'],
                                              phase=phase, progress=session['progress'])
            messages = [dict(role='system', content=system)]
            messages += [dict(role=item['role'], content=item['content']) for item in history if item.get('role') in ('user', 'assistant')]
            if not messages[-1]['role'] == 'user':
                # 开场轮：对话历史为空，给一句只有本轮可见的触发语，不落库。
                messages.append(dict(role='user', content='（候选人已就座，请开始面试）'))
            from .interview import TURN_MAX_TOKENS, get_config
            # 同出题：线程级配置必须显式挂到当前 worker（含「分析」绑定与对话模型回落）。
            with use_config(ModelSettings(self.repo).effective()):
                config = get_config()
                assistant, _usage, reasoning = stream_turn(
                    config, messages, [ADVANCE_TOOL],
                    on_delta=lambda piece: handle.push('delta', dict(text=piece)),
                    on_reasoning=lambda piece: handle.push('reasoning_delta', dict(text=piece)),
                    should_stop=handle.cancel.is_set, register_abort=handle.add_abort, timeout=120,
                    max_tokens=output_budget(config, TURN_MAX_TOKENS))
            verdict = self._apply_verdict(session, assistant)
            entry = dict(role='assistant', content=assistant.get('content') or '')
            if reasoning:
                entry['reasoning'] = reasoning
            stored = self.repo.append_messages(conversation_id, [entry])[0]
            session['status'] = 'live'
            if session['progress'].get('phase') == 'opening' and verdict != 'wrapup':
                session['progress']['phase'] = 'questioning'
            if verdict == 'wrapup':
                session['progress']['phase'] = 'wrapup'
            session = self.repo.save_interview_session(session)
            logger.info('模拟面试对话轮完成 session=%s verdict=%s 用时=%.0fs', session['id'], verdict, time.time() - started)
            handle.push('done', dict(kind='turn', verdict=verdict, message_id=stored['id'], session=session))
        except RunCancelled:
            handle.push('cancelled', dict(run_id=handle.id))
        except ValueError as exc:
            if handle.cancel.is_set():
                return
            logger.warning('模拟面试对话轮失败 session=%s：%s', session['id'], exc)
            handle.error = str(exc)
            handle.push('error', dict(message=str(exc)))
        except Exception:
            if handle.cancel.is_set():
                return
            logger.exception('模拟面试对话轮异常 session=%s', session['id'])
            handle.error = '面试官掉线了，请重试本轮'
            handle.push('error', dict(message=handle.error))
        finally:
            handle.finish()

    @staticmethod
    def _verdict_of(assistant):
        for call in assistant.get('tool_calls') or []:
            if (call.get('function') or {}).get('name') != 'advance':
                continue
            try:
                payload = json.loads(call['function'].get('arguments') or '{}')
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get('verdict'):
                return payload
        return None

    def _apply_verdict(self, session, assistant):
        """把 advance 调度决策写进场次进度：题号推进、弱点信号与内心评价按题归档。"""
        progress = session['progress']
        payload = self._verdict_of(assistant)
        if payload is None:
            return 'followup'  # 模型没上报按继续追问处理，不阻断对话
        segments = progress.setdefault('segments', [])
        note = str(payload.get('note') or '')[:300]
        weakness = [str(item)[:40] for item in (payload.get('weakness') or []) if str(item).strip()]
        if segments:
            current = segments[-1]
            if note:
                current.setdefault('notes', []).append(note)
            current.setdefault('signals', []).extend(weakness)
        verdict = payload.get('verdict', 'followup')
        index = payload.get('question_index')
        questions = (session.get('question_plan') or {}).get('questions') or []
        if verdict == 'next':
            # 不设上限截断：越过最后一题即视为进入反问收尾（phase=wrapup）。
            progress['current_index'] = max(int(index or 0) + 1, 0)
            progress['rounds'] = progress.get('rounds', 0) + 1
            if progress['current_index'] < len(questions):
                segments.append(self._new_segment(progress['current_index'], questions))
            else:
                progress['phase'] = 'wrapup'
        elif verdict == 'wrapup':
            progress['phase'] = 'wrapup'
            # 反问环节的回答不参与逐题点评：单开一个不可点评的 wrap 片段承接。
            if segments and segments[-1].get('reviewable', False):
                segments.append(dict(index=-1, question={}, answers=[], notes=[], signals=[], reviewable=False))
        return verdict

    @staticmethod
    def _new_segment(index, questions):
        item = questions[index] if 0 <= index < len(questions) else {}
        segment = dict(index=index, question=dict(topic=item.get('topic', ''), question=item.get('question', ''),
                                               focus=item.get('focus', ''), followups=item.get('followups', [])),
                       answers=[], notes=[], signals=[], reviewable=bool(item))
        if item.get('drill') is not None:
            segment['drill'] = item['drill']  # 错题强化：对应 material.drills 的下标，复盘据此挂上次失分档案
        return segment

    def _record_answer(self, session, answer):
        """候选人的回答归档到当前题片段（复盘逐题对账的依据）；反问环节的落 wrap 片段。"""
        progress = session['progress']
        segments = progress.setdefault('segments', [])
        questions = (session.get('question_plan') or {}).get('questions') or []
        if not segments:
            segments.append(self._new_segment(progress.get('current_index', 0), questions))
        segments[-1].setdefault('answers', []).append(answer[:4000])

    # ---- worker：参考答案（单题 / 一键全部） ----

    def _reference_execute(self, handle, session, question_index=None):
        """question_index=None 表示一键全部：逐题顺序生成，progress 事件按题推进，
        取消在题间边界生效（流中的取消丢弃半截文本，不落档）。

        参考答案写进题单题目（question_plan.questions[i].reference），不碰复盘片段——
        片段由对话轮按 verdict 逐个创建，_record_answer 固定归档到 segments[-1]，
        预建片段会把开考后的回答全部串到最后一题的片段上。逐题完成即落库：中途取消/失败
        保留已生成部分，重跑时已存档的题直接跳过（端点快路径同样按题跳过）。
        """
        started = time.time()
        try:
            questions = (session.get('question_plan') or {}).get('questions') or []
            indices = list(range(len(questions))) if question_index is None else [question_index]
            total = len(indices)
            done = 0
            for index in indices:
                if handle.cancel.is_set():
                    raise RunCancelled()
                if (questions[index].get('reference') or '').strip():
                    done += 1  # 重跑跳过已存档（端点快路径没拦住的并发窗口兜底）
                    continue
                question = questions[index]
                handle.push('progress', dict(stage='reference', phase='generating', index=index,
                                             done=done, total=total))
                segment = self._segment_of(session, index)
                # 同出题：线程级配置必须显式挂到当前 worker（含「分析」绑定与对话模型回落）。
                with use_config(ModelSettings(self.repo).effective()):
                    text = generate_reference_answer(
                        session['persona'], session['material'], question,
                        answers=(segment or {}).get('answers'),
                        previous_advice=self._drill_advice(session, question),
                        on_delta=lambda piece: handle.push('delta', dict(index=index, text=piece)),
                        should_stop=handle.cancel.is_set, register_abort=handle.add_abort)
                if handle.cancel.is_set():
                    raise RunCancelled()  # 流中取消：半截文本不落档
                if not text.strip():
                    raise ValueError('参考答案生成结果为空')
                question['reference'] = text[:6000]
                done += 1
                session = self.repo.save_interview_session(session)  # 逐题落库：已完成部分不因后续失败丢失
                handle.push('progress', dict(stage='reference', phase='done', index=index,
                                             done=done, total=total))
            session = self.repo.save_interview_session(session)
            logger.info('模拟面试参考答案完成 session=%s 范围=%s 题数=%s 用时=%.0fs',
                        session['id'], '全部' if question_index is None else f'第{question_index}题',
                        total, time.time() - started)
            # 先落库再推送：done 带完整场次快照，断线/刷新重连即得最终态。
            handle.push('done', dict(kind='reference', question_index=question_index, session=session))
        except RunCancelled:
            handle.push('cancelled', dict(run_id=handle.id))
        except ValueError as exc:
            if handle.cancel.is_set():
                return
            logger.warning('模拟面试参考答案失败 session=%s：%s', session['id'], exc)
            handle.error = str(exc)
            handle.push('error', dict(message=str(exc)))
        except Exception:
            if handle.cancel.is_set():
                return
            logger.exception('模拟面试参考答案异常 session=%s', session['id'])
            handle.error = '参考答案生成失败，请稍后重试'
            handle.push('error', dict(message=handle.error))
        finally:
            handle.finish()

    def _segment_of(self, session, index):
        """该题已有的复盘片段（只读，不创建）：已答过的题带 answers 让参考答案补强而非重复。"""
        for item in reversed(session['progress'].get('segments', [])):
            if item.get('index') == index and item.get('reviewable', False):
                return item
        return None

    @staticmethod
    def _drill_advice(session, question):
        """错题强化场：该题对应的上次失分档案建议（题单题目带 drill → material.drills 下标）。"""
        index = question.get('drill')
        if index is None:
            return ''
        drills = (session.get('material') or {}).get('drills') or []
        if not isinstance(index, int) or not (0 <= index < len(drills)):
            return ''
        return str(drills[index].get('advice') or '')

    # ---- worker：复盘 ----

    def _report_execute(self, handle, session):
        started = time.time()
        # 失败回滚目标：带旧报告的重生成回 done（面试已结束不重开），首生成分回 live。
        restore = 'done' if session.get('report') else 'live'
        try:
            segments = [seg for seg in session['progress'].get('segments', []) if seg.get('reviewable') and seg.get('answers')]
            if not segments:
                raise ValueError('本场还没有可复盘的问答')
            # 错题强化：片段挂上上次失分档案（新列表，不写回 progress），复盘逐题对照上次。
            segments = drill.attach_previous(segments, (session.get('material') or {}).get('drills') or [])
            # 同出题：线程级配置必须显式挂到当前 worker（含「分析」绑定与对话模型回落）。
            with use_config(ModelSettings(self.repo).effective()):
                report = generate_report(session['persona'], segments, session['material'],
                                         should_stop=handle.cancel.is_set,
                                         on_progress=lambda data: handle.push('progress', data))
            stats = drill.compare_stats(report)  # 错题强化的纯计数对照；常规场次为 None 不落键
            # 过程中参考答案留档：按题干文本回填进报告题目（报告题目与题单题目同源同文，
            # 回填后前端复盘页直接读 item.reference，不依赖片段/题号对位）。
            plan_refs = {(item.get('question') or ''): item.get('reference')
                         for item in (session.get('question_plan') or {}).get('questions') or []}
            for entry in report.get('questions') or []:
                ref = plan_refs.get(entry.get('question', ''))
                if ref:
                    entry['reference'] = ref
            session['report'] = dict(report, reviewed=len(segments), generated_at=now(),
                                     **(dict(drill_stats=stats) if stats else {}))
            session['status'] = 'done'
            session = self.repo.save_interview_session(session)
            logger.info('模拟面试复盘完成 session=%s 题数=%s 用时=%.0fs', session['id'], len(segments), time.time() - started)
            # 备战计划自动打卡：今天从计划页开练的模拟面试，复盘完成即勾掉当日 mock 任务。
            # 打卡失败不能反过来让面试复盘报错，因此单独吞掉异常并留日志。
            try:
                from .prep_plan import auto_complete_mock
                auto_complete_mock(self.repo, session['id'])
            except Exception:
                logger.exception('备战计划自动打卡失败 session=%s', session['id'])
            handle.push('done', dict(kind='report', session=session))
        except RunCancelled:
            session['status'] = restore
            self.repo.save_interview_session(session)
            handle.push('cancelled', dict(run_id=handle.id))
        except ValueError as exc:
            session['status'] = restore
            self.repo.save_interview_session(session)
            logger.warning('模拟面试复盘失败 session=%s：%s', session['id'], exc)
            handle.error = str(exc)
            handle.push('error', dict(message=str(exc)))
        except Exception:
            logger.exception('模拟面试复盘异常 session=%s', session['id'])
            session['status'] = restore
            self.repo.save_interview_session(session)
            handle.error = '复盘生成失败，请稍后重试'
            handle.push('error', dict(message=handle.error))
        finally:
            handle.finish()

    # ---- SSE / 取消：重放生成器单一来源在 run_registry ----

    def stream(self, run_id):
        return self._registry.stream(run_id)

    def cancel(self, run_id):
        handle = self._registry.get(run_id)
        if handle is None:
            raise ValueError('运行不存在或已结束')
        handle.cancel.set()
        aborters = handle.aborters
        if aborters:
            threading.Thread(target=lambda: [fn() for fn in aborters], daemon=True).start()
        return handle.snapshot()

