import { useEffect, useMemo, useRef, useState } from "react";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  TouchEvent as ReactTouchEvent,
  WheelEvent as ReactWheelEvent,
} from "react";
import {
  acceptScopeExpansion,
  getContextUsage,
  getReasoningOptions,
  isAgentJobAction,
  loadModelOptions,
  proposeScopeExpansion,
} from "../api";
import type {
  ChatAction,
  ChatScope,
  ContextUsage,
  ConversationNavigation,
  LlmChannel,
  PermissionMode,
  ReasoningOptions,
  ScopeExpansion,
  StoredMessage,
} from "../api";
import { toast } from "../toast";
import { BasicModeGuide } from "../BasicModeGuide";
import type { BasicModeTarget } from "../AgentQuickEntry";
import { AGENT_QUICK_PROMPTS } from "../AgentQuickEntry";
import {
  updateSystemSettings,
  useSystemSettings,
} from "../systemSettingsStore";
import { ChatComposer } from "./ChatComposer";
import type { ComposerChannel, EditingTarget } from "./ChatComposer";
import { ChatMessageItem, ReasoningBlock } from "./ChatMessageItem";
import { ChatSegments } from "./ChatSegments";
import { SessionList } from "./SessionList";
import { ToolTimeline } from "./ToolTimeline";
import { Markdown } from "./Markdown";
import { useChatRun } from "./useChatRun";
import { contextSlices as buildContextSlices } from "./optics";
import { ScopeExpansionCard } from "./ScopeExpansionCard";
import { JobActionCard } from "./JobActionCard";
import "./chatRecovery.css";

const COMPANY_SUGGESTIONS = [
  "这家公司有哪些岗位要求？",
  "公司经营情况有哪些证据？",
  "薪资还有哪些口径需要核实？",
];
const JOB_SUGGESTIONS = [
  "这份岗位有哪些要求？",
  "公司有哪些可核实的信息？",
  "面试时还应该问清什么？",
];

// 距底部超过该阈值视为用户正在回看，暂停自动吸底；翻回阈值内自动恢复。
const STICK_THRESHOLD = 80;

export function ChatWorkspace({
  scope,
  modelConfigured,
  onManageExtensions,
  onConfigureModel,
  onOpenKnowledge,
  navigation,
  onNavigateConversation,
  onOpened,
  prefill,
  onPrefillConsumed,
  onOpenJob,
  onWorkshop,
  onOpenInterview,
  onBasicNavigate,
  onModelConfigured,
}: {
  scope: ChatScope;
  modelConfigured: boolean;
  onManageExtensions?: () => void;
  onConfigureModel?: () => void;
  onOpenKnowledge?: () => void;
  navigation?: ConversationNavigation | null;
  onNavigateConversation?: (navigation: ConversationNavigation) => void;
  onOpened?: (requestId: string) => void;
  // Agent 内部动作卡的跳转出口：评估卡 → 岗位研究定位岗位；工坊卡 → 简历工坊预填；
  // 面试卡 → 模拟面试预选岗位
  onOpenJob?: (jobId: string) => void;
  onWorkshop?: (prefill: {
    jobId: string;
    company: string;
    jobTitle: string;
    instructions?: string;
  }) => void;
  onOpenInterview?: (jobId: string) => void;
  // 基础模式引导（2026-12-04，仅全局欢迎态）：无模型时直达不依赖模型的工作区与配置刷新
  onBasicNavigate?: (target: BasicModeTarget) => void;
  onModelConfigured?: () => Promise<void>;
  // 外部（如求职参考的「让 Agent 协同补齐」按钮）带来的预填指令：token 变化时写入输入框一次，
  // 不覆盖用户随后手动改动；只在输入框为空时应用，避免打断正在编辑的内容。应用后回调消费，
  // 避免之后每次进入工作区都被同一段指令顶出来；newSession 的入口先落到全新会话再预填——
  // 否则指令会写进用户上次停留的旧会话，看起来像功能失灵。
  prefill?: { text: string; token: string; newSession?: boolean } | null;
  onPrefillConsumed?: () => void;
}) {
  const isGlobal = scope.kind === "global";
  const isJob = scope.kind === "job";
  const company = scope.kind === "company" ? scope.company.trim() : "";
  const jobCompany = scope.kind === "job" ? scope.company : "";
  const {
    sessions,
    sessionsLoading,
    conversation,
    messages,
    scopeActions,
    lineage,
    conditions,
    failedMessage,
    run,
    error,
    opening,
    starting,
    queue,
    openConversation,
    send,
    stop,
    approve,
    removeMessage,
    renameSession,
    removeSession,
    changeModel,
    changePermissionMode,
    changeReasoningLevel,
    compress,
    clearError,
    enqueue,
    removeQueued,
    clearQueue,
    resumeQueue,
  } = useChatRun(scope, navigation, onOpened);
  const [input, setInputState] = useState("");
  const draftScope =
    scope.kind === "job"
      ? `job:${scope.jobId}`
      : scope.kind === "company"
        ? `company:${scope.company}`
        : "global";
  const draftKey = `jobscope-draft:${draftScope}:${conversation.id || "new"}`;
  const draftKeyRef = useRef(draftKey);
  draftKeyRef.current = draftKey;
  function setInput(value: string) {
    setInputState(value);
    if (value) sessionStorage.setItem(draftKeyRef.current, value);
    else sessionStorage.removeItem(draftKeyRef.current);
  }
  useEffect(() => {
    if (!opening) {
      setInputState(sessionStorage.getItem(draftKey) || "");
      setEditing(null);
    }
  }, [draftKey, opening]);
  // 预填指令：同一 token 只应用一次；用户已开始输入（输入框非空）就不打扰。
  const prefillSeen = useRef("");
  // newSession 入口的指令先挂起，等 openConversation(null) 的会话重置与草稿恢复落定后再写入，
  // 否则预填会被空草稿的恢复清掉；应用后即清空（幂等）。
  const [pendingPrompt, setPendingPrompt] = useState("");
  // 会话任务归组（批次 3）：任务入口（协同补齐/资料库导入等）落新会话时，其首轮发送带
  // origin='task'，会话列表据此归组。置位只发生在预填 newSession；三个「非任务」入口
  // （手动＋新对话 / 打开已有会话 / 首轮发送完成）都会清位，防标记串到无关会话。
  const taskOriginRef = useRef(false);
  useEffect(() => {
    if (!prefill || prefill.token === prefillSeen.current) return;
    prefillSeen.current = prefill.token;
    if (prefill.newSession) {
      // 协同补齐等任务入口要落在全新会话：与「＋ 新对话」同一动作，旧会话照常留在会话列表里。
      taskOriginRef.current = true;
      setPendingPrompt(prefill.text);
      void openConversation(null);
    } else {
      setInputState((current) => {
        if (current.trim()) return current;
        sessionStorage.setItem(draftKeyRef.current, prefill.text);
        return prefill.text;
      });
    }
    onPrefillConsumed?.();
  }, [prefill]);
  // 挂起的预填在工作区空闲（不在打开会话）时应用；声明在草稿恢复之后，同一次提交里后跑、覆盖空草稿。
  // 任务 origin 的预填即发（2026-12-09 B4）：今日页 Agent 入口/协同补齐等产品语义是「直接发送」
  // （AgentQuickEntry 头注释早已如此声称）；模型未配置时留在输入框，配好后用户自己发。
  useEffect(() => {
    if (!pendingPrompt || opening) return;
    const text = pendingPrompt;
    setPendingPrompt("");
    setInput(text);
    void (async () => {
      const ok = await sendText(text);
      if (ok) setInput("");
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingPrompt, opening]);
  const [editing, setEditing] = useState<EditingTarget>(null);
  const [sessionsCollapsed, setSessionsCollapsed] = useState(isJob);
  const [globalModels, setGlobalModels] = useState<string[]>([]);
  const [modelChannels, setModelChannels] = useState<ComposerChannel[]>([]);
  const [contextWindow, setContextWindow] = useState(128000);
  // 服务端量出的首轮输入基数（系统提示＋工具声明＋最新摘要＋最近6条），会话/范围/权限档变化或历史更新后重取。
  const [contextUsage, setContextUsage] = useState<ContextUsage | null>(null);
  // 推理滑块选项包（档位表 / 渠道默认 / 本次实际所用的渠道与模型），随会话与渠道选择刷新。
  const [reasoningOptions, setReasoningOptions] =
    useState<ReasoningOptions | null>(null);
  // 思维链显隐与显示模式来自系统设置（服务端持久化），输入框开关只是快捷入口。
  const system = useSystemSettings();
  const showReasoning = system.show_reasoning;
  const sequential = system.chat_display_mode === "sequential";
  const [showJump, setShowJump] = useState(false);
  const [compressing, setCompressing] = useState(false);
  const [showScopeOptions, setShowScopeOptions] = useState(false);
  const [proposing, setProposing] = useState(false);
  const [cloning, setCloning] = useState(false);
  // 升档到「完全访问」前先弹确认：降档与自主档间切换不需要确认。
  const [modeDialog, setModeDialog] = useState(false);
  const cloningRef = useRef(false);
  const proposingRef = useRef(false);
  const conversationIdRef = useRef(conversation.id);
  conversationIdRef.current = conversation.id;
  const [localActions, setLocalActions] = useState<ScopeExpansion[]>([]);
  const [actionOverrides, setActionOverrides] = useState<
    Record<string, ScopeExpansion>
  >({});
  const threadRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);

  useEffect(() => {
    // 模型选项走模块级缓存（2026-12-08 去等待）：换岗重挂、多实例并存不再各发 3 个请求。
    loadModelOptions()
      .then(([channels, settings, saved]) => {
        const channel = channels.channels.find(
          (item) => item.id === settings.llm.channel,
        );
        setGlobalModels(channel?.models ?? []);
        setContextWindow(settings.llm.context_tokens ?? 128000);
        setModelChannels(saved.channels.map((item) => toComposerChannel(item)));
      })
      .catch(() => {
        /* 模型选项获取失败时保持“跟随全局设置” */
      });
  }, []);

  function scrollToBottom() {
    const thread = threadRef.current;
    // 只滚线程自己的容器：scrollIntoView 会连带滚动详情面板等祖先，选中岗位时会把面板滚过标题区。
    // 用即时滚动而非 smooth：内嵌浏览器后台面板会冻结动画，平滑滚动可能完全不动。
    if (thread) thread.scrollTop = thread.scrollHeight;
  }

  // 滚轮/触控/键盘也补算一次：部分内嵌浏览器只更新 scrollTop 而不派发 scroll 事件。
  const measureStick = () => {
    const thread = threadRef.current;
    if (!thread) return;
    const distance =
      thread.scrollHeight - thread.scrollTop - thread.clientHeight;
    const stick = distance <= STICK_THRESHOLD;
    stickRef.current = stick;
    setShowJump(!stick);
  };
  const measureStickDeferred = () => {
    window.setTimeout(measureStick, 60);
  };
  // 向上滚立即解除吸底：不依赖 scroll 事件与定时器（后台面板会节流），保证流式输出时不会被拽回底部。
  const pauseStick = () => {
    stickRef.current = false;
    setShowJump(true);
  };
  const onThreadWheel = (event: ReactWheelEvent<HTMLDivElement>) => {
    if (event.deltaY < 0) pauseStick();
    else measureStickDeferred();
  };
  const touchYRef = useRef<number | null>(null);
  const onThreadTouchStart = (event: ReactTouchEvent<HTMLDivElement>) => {
    touchYRef.current = event.touches[0]?.clientY ?? null;
  };
  const onThreadTouchMove = (event: ReactTouchEvent<HTMLDivElement>) => {
    const current = event.touches[0]?.clientY ?? null;
    if (
      touchYRef.current !== null &&
      current !== null &&
      current > touchYRef.current
    )
      pauseStick();
    touchYRef.current = current;
    measureStickDeferred();
  };
  const onThreadKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (["PageUp", "Home", "ArrowUp"].includes(event.key)) pauseStick();
    else if (["PageDown", "End", "ArrowDown", " "].includes(event.key))
      measureStickDeferred();
  };

  useEffect(() => {
    if (!stickRef.current) return;
    scrollToBottom();
    // 会话恢复时消息与布局可能分两拍到位：补一次延迟滚动，避免停在顶部。
    const timer = window.setTimeout(() => {
      if (stickRef.current) scrollToBottom();
    }, 150);
    return () => window.clearTimeout(timer);
  }, [
    messages.length,
    localActions.length,
    scopeActions.length,
    queue.length,
    run?.answer,
    run?.reasoning,
    run?.steps.length,
    run?.approval,
  ]);

  // 切换会话时恢复吸底并直接落到最新消息。
  useEffect(() => {
    stickRef.current = true;
    setShowJump(false);
    scrollToBottom();
  }, [conversation.id]);

  function jumpToBottom() {
    stickRef.current = true;
    setShowJump(false);
    scrollToBottom();
  }

  function toggleReasoning(value: boolean) {
    void updateSystemSettings({ show_reasoning: value }).catch((err) =>
      toast((err as Error).message || "设置保存失败，请稍后重试", "error"),
    );
  }

  const running = Boolean(run);
  const busy =
    running || opening || starting || compressing || cloning || proposing;
  // 生成中的 run 在服务端继续执行，切走只是断开 SSE、切回经 active_run 重挂；
  // 新建/切换会话只被在途的瞬态请求锁住（发送在途切走会把新 run 的流挂错会话）。
  const switching = opening || starting || compressing || cloning || proposing;
  const canMutate = conversation.id !== null && !busy;
  const selectedChannel = modelChannels.find(
    (item) => item.id === conversation.llm_channel,
  );
  const effectiveConfigured = conversation.llm_channel
    ? Boolean(selectedChannel && (conversation.model || selectedChannel.model))
    : modelConfigured;
  const scopeLabel = isGlobal
    ? "全项目"
    : isJob
      ? `本岗位 · ${scope.title || jobCompany}`
      : `本公司 · ${company || "未选定"}`;

  useEffect(() => {
    setLocalActions([]);
    setActionOverrides({});
    setShowScopeOptions(false);
  }, [conversation.id]);

  function resolveAction<T extends ChatAction>(action: T): T {
    if (isAgentJobAction(action)) return action; // 自包含卡，无服务端解析
    return (actionOverrides[action.id] ||
      scopeActions.find((item) => item.id === action.id) ||
      action) as T;
  }

  async function requestExpansion(target: "company" | "global") {
    if (!conversation.id || busy || proposingRef.current) return;
    const sourceId = conversation.id;
    proposingRef.current = true;
    setProposing(true);
    try {
      const action = await proposeScopeExpansion(sourceId, target);
      if (conversationIdRef.current !== sourceId) return;
      setLocalActions((current) => [
        ...current.filter((item) => item.id !== action.id),
        action,
      ]);
      setShowScopeOptions(false);
      stickRef.current = true;
    } catch (err) {
      toast((err as Error).message || "暂时无法扩大范围，请重试", "error");
    } finally {
      proposingRef.current = false;
      setProposing(false);
    }
  }

  async function acceptExpansion(action: ScopeExpansion) {
    if (!conversation.id || busy) throw new Error("请等待当前会话完成后重试");
    if (!onNavigateConversation)
      throw new Error("此入口暂不支持跳转，请重新打开工作区");
    if (cloningRef.current) return;
    cloningRef.current = true;
    setCloning(true);
    try {
      const result = await acceptScopeExpansion(conversation.id, action.id);
      setActionOverrides((current) => ({
        ...current,
        [action.id]: {
          ...action,
          target_conversation_id: result.conversation_id,
        },
      }));
      onNavigateConversation({
        requestId: `${action.id}:${Date.now()}`,
        conversationId: result.conversation_id,
        scope: result.scope,
      });
    } finally {
      cloningRef.current = false;
      setCloning(false);
    }
  }

  function actionInScope(action: ChatAction) {
    if (isAgentJobAction(action)) return true; // 动作卡自包含岗位信息，不随会话范围过滤
    const source = action.source_scope;
    if (source.kind !== scope.kind) return false;
    if (source.kind === "job" && scope.kind === "job")
      return source.job_id === scope.jobId;
    if (source.kind === "company" && scope.kind === "company")
      return source.company === scope.company;
    return source.kind === "global";
  }

  const visibleMessageActions = new Set(
    messages.flatMap((message) =>
      (message.actions || []).filter(actionInScope).map((action) => action.id),
    ),
  );
  const liveActions = (run?.steps || []).flatMap((step) =>
    step.action ? [step.action] : [],
  );
  const floatingActions = Array.from(
    new Map(
      [...scopeActions, ...localActions]
        .filter((action) => !visibleMessageActions.has(action.id))
        .map((action) => [action.id, action]),
    ).values(),
  );

  // 上下文用量：运行中以模型每轮回传的真实 usage 为准（流式 step 与落库 trace 同构，tool=agent_model）；
  // 空闲时 = 服务端基数（/api/chat/context-usage，按与发起对话同一份组装计量）+ 本轮问题或输入框草稿。
  // 前端不再自估固定开销：旧口径固定记 600 且按 3.2 字符/token，实测发送时刻低估 3~10 倍、运行中最高 35 倍。
  const runSteps = run?.steps;
  const measuredUsage = useMemo(() => {
    for (let index = (runSteps?.length ?? 0) - 1; index >= 0; index -= 1) {
      const step = runSteps?.[index];
      if (step?.tool === "agent_model" && step.usage?.prompt_tokens)
        return step.usage;
    }
    return null;
  }, [runSteps]);
  // 本轮问题的 token 数：运行/启动中取最近一条用户消息（已落历史），空闲时取输入框草稿。
  const questionTokens = useMemo(() => {
    if (!contextUsage) return 0;
    let question = input;
    if (run || starting) {
      // 本轮问题已落进历史，输入框里是下一条的草稿：取最近一条用户消息。
      let latestUser = messages.length - 1;
      while (latestUser >= 0 && messages[latestUser].role !== "user")
        latestUser -= 1;
      if (latestUser >= 0) question = messages[latestUser].content;
    }
    return Math.ceil(question.length / contextUsage.chars_per_token);
  }, [contextUsage, messages, input, run, starting]);
  const contextTokens = useMemo(() => {
    if (measuredUsage) return measuredUsage.prompt_tokens ?? null;
    if (!contextUsage) return null;
    return contextUsage.base_tokens + questionTokens;
  }, [contextUsage, measuredUsage, questionTokens]);
  // 用量浮窗的上下文切片：服务端各段字符数按同一比率折算，当前输入单独一片。
  const contextSlices = useMemo(
    () => (contextUsage ? buildContextSlices(contextUsage, questionTokens) : []),
    [contextUsage, questionTokens],
  );

  const usageScopeKey =
    scope.kind === "global"
      ? "global"
      : scope.kind === "company"
        ? `company:${scope.company}`
        : `job:${scope.jobId}`;
  useEffect(() => {
    // 生成中不重取：历史即将变化，且此时以模型回传的真实用量为准。
    if (run || starting) return;
    let cancelled = false;
    getContextUsage(scope, conversation.id, conversation.permission_mode)
      .then((usage) => {
        if (!cancelled) setContextUsage(usage);
      })
      .catch(() => {
        /* 取不到时保留上次读数；从未取到则用量条显示「—」，不拿 0 冒充 */
      });
    return () => {
      cancelled = true;
    };
    // scope 由父级内联传入、每次渲染都是新对象，依赖用字符串键，避免无限重取。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    usageScopeKey,
    conversation.id,
    conversation.permission_mode,
    conversation.model,
    conversation.llm_channel,
    messages,
    run,
    starting,
  ]);

  // 推理滑块的选项包：按与发起对话同一套解析（会话渠道覆盖 → 全局绑定）给出档位表与当前档，
  // 同时带回本次实际所用的渠道（配额浮窗标「当前渠道」）与模型（星辰 / 切工水晶二选一）。
  useEffect(() => {
    let cancelled = false;
    getReasoningOptions({
      conversationId: conversation.id,
      model: conversation.model,
      llmChannel: conversation.llm_channel,
    })
      .then((options) => {
        if (!cancelled) setReasoningOptions(options);
      })
      .catch(() => {
        // 解析失败（渠道被删等）时置空，滑块整体不渲染，不拦对话。
        if (!cancelled) setReasoningOptions(null);
      });
    return () => {
      cancelled = true;
    };
  }, [conversation.id, conversation.model, conversation.llm_channel]);

  // 窗口分母：优先服务端按发起对话同一口径解析的结果（会话级渠道覆盖 → 渠道登记值 → 全局配置），
  // 未取到时沿用前端自身的推导（会话所选渠道的登记值 → 全局设置）。
  const activeWindow = useMemo(() => {
    const channel = modelChannels.find(
      (item) => item.id === conversation.llm_channel,
    );
    return (
      contextUsage?.context_tokens || channel?.context_tokens || contextWindow
    );
  }, [contextUsage, modelChannels, conversation.llm_channel, contextWindow]);

  // 与后端一致的压缩门槛：保留最近 4 条，至少还要有 2 条可折叠。
  const canCompress =
    messages.filter((item) => !item.compacted).length - 4 >= 2;

  async function compressContext() {
    if (compressing || running) return;
    setCompressing(true);
    const result = await compress();
    setCompressing(false);
    if (result.ok)
      toast(`已压缩 ${result.compacted_count} 条历史消息，上下文已精简`);
    else toast(result.message || "压缩失败，请稍后重试", "error");
  }

  function startEdit(message: StoredMessage) {
    setEditing({ id: message.id, original: message.content });
  }

  function cancelEdit() {
    setEditing(null);
  }

  // 发送共路（2026-12-09 B4 抽出）：手动 submit 与任务预填即发共用；返回 false 表示
  // 未发出（空文本或模型未配置），调用方据此决定是否清空输入框。
  async function sendText(value: string): Promise<boolean> {
    const text = value.trim();
    if (!text || !effectiveConfigured) return false;
    // 生成中（或本轮正在启动）发送 = 排队：不打断当前生成，本轮完成后自动发送。
    if (running || starting) {
      enqueue(text);
      stickRef.current = true;
      setShowJump(false);
      toast("已加入队列，本轮完成后自动发送");
      return true;
    }
    stickRef.current = true;
    setShowJump(false);
    const sendingDraftKey = draftKeyRef.current;
    const origin = taskOriginRef.current ? "task" : undefined;
    taskOriginRef.current = false;
    const ok = await send(text, { origin });
    if (ok) {
      sessionStorage.removeItem(sendingDraftKey);
      setEditing(null);
    }
    return ok;
  }

  async function submit() {
    const text = input.trim();
    if (!text) return;
    const ok = await sendText(text);
    if (ok) setInput("");
  }

  function resend(message: StoredMessage) {
    if (running) return;
    if (message.role === "user") {
      setEditing({ id: message.id, original: message.content });
      return;
    }
    const index = messages.findIndex((item) => item.id === message.id);
    const previous = [...messages.slice(0, index)]
      .reverse()
      .find((item) => item.role === "user");
    if (previous) {
      stickRef.current = true;
      setShowJump(false);
      void send(previous.content, { editMessageId: previous.id });
    }
  }

  function toggleSessions() {
    setSessionsCollapsed((value) => !value);
  }

  // 全局欢迎态的能力快捷卡单独渲染（AGENT_QUICK_PROMPTS 带标签）；这里只供公司/岗位范围。
  const suggestions = isJob ? JOB_SUGGESTIONS : COMPANY_SUGGESTIONS;
  const welcome =
    !isGlobal && !isJob && !company
      ? {
          title: "先确认公司主体，再开始对话",
          text: "在上方输入资料库中的精确公司名称，Agent 将围绕这一主体检索。",
        }
      : isGlobal
        ? {
            title: "全局对话",
            text: "可检索项目岗位、公司资料、知识库与简历；回答保留来源。",
          }
        : isJob
          ? {
              title: "围绕这份岗位展开",
              text: "Agent 可检索本岗位与同公司的公共资料。",
            }
          : {
              title: `围绕 ${company} 展开`,
              text: "Agent 可检索该公司的岗位与资料。",
            };

  function pickPermissionMode(mode: PermissionMode) {
    if (mode === conversation.permission_mode) return;
    if (mode === "full") {
      setModeDialog(true);
      return;
    }
    void changePermissionMode(mode);
  }

  return (
    <div
      className={`chat-page chat-${scope.kind} ${sessionsCollapsed ? "sessions-collapsed" : ""}`}
    >
      <aside className="chat-sidebar">
        <div className="chat-sidebar-top">
          <button
            type="button"
            className="button primary small chat-new-button"
            onClick={() => {
              taskOriginRef.current = false; // 手动新对话不是任务会话
              void openConversation(null);
              cancelEdit();
            }}
            disabled={switching || (scope.kind === "company" && !company)}
          >
            {sessionsCollapsed ? "＋" : "＋ 新对话"}
          </button>
          <button
            type="button"
            className="icon-button"
            aria-label={sessionsCollapsed ? "展开会话列表" : "收起会话列表"}
            onClick={toggleSessions}
          >
            {sessionsCollapsed ? "»" : "«"}
          </button>
        </div>
        <SessionList
          sessions={sessions}
          loading={sessionsLoading}
          activeId={conversation.id}
          collapsed={sessionsCollapsed}
          onOpen={(id) => {
            if (!switching) {
              taskOriginRef.current = false; // 打开已有会话不是任务会话
              cancelEdit();
              void openConversation(id);
            }
          }}
          onRename={(id, title) => void renameSession(id, title)}
          onDelete={(id) => void removeSession(id)}
        />
      </aside>

      <section className="chat-main">
        <header className="chat-main-head">
          <div className="chat-main-title">
            <h2>
              {isGlobal
                ? conversation.title
                : scope.kind === "job"
                  ? scope.title || scope.company
                  : `${company || "未选定公司"} · 对话`}
            </h2>
          </div>
          <span className={`chat-state ${run ? "busy" : ""}`}>
            {opening
              ? "正在打开会话…"
              : run
                ? run.approval
                  ? "等待工具确认"
                  : "生成中…"
                : "空闲"}
          </span>
        </header>

        {lineage && (
          <div className="chat-clone-notice" role="status">
            范围已扩大至{scopeLabel}
            ；已复制的历史回答仍按原范围生成，可继续提问。
          </div>
        )}

        {conditions &&
          (conditions.location ||
            conditions.threshold !== null ||
            conditions.exclude_outsourcing ||
            conditions.clarification) && (
            <div className="chat-conditions" aria-label="当前会话条件">
              <strong>本会话条件</strong>
              {conditions.location && (
                <span>
                  {conditions.location}
                  <button disabled={busy} onClick={() => setInput("不限地点")}>
                    取消地点
                  </button>
                </span>
              )}
              {conditions.threshold !== null && (
                <span>
                  薪资{" "}
                  {conditions.operator === "ge" ? "至少" : conditions.operator}{" "}
                  {conditions.threshold / 1000}K（
                  {conditions.threshold_basis === "monthly_min"
                    ? "月薪下限"
                    : conditions.threshold_basis}
                  ）
                  <button
                    disabled={busy}
                    onClick={() => setInput("取消薪资限制")}
                  >
                    取消薪资
                  </button>
                </span>
              )}
              {conditions.exclude_outsourcing && (
                <span>
                  不考虑外包
                  <button
                    disabled={busy}
                    onClick={() => setInput("取消外包限制")}
                  >
                    取消
                  </button>
                </span>
              )}
              {conditions.clarification && (
                <span>{conditions.clarification}</span>
              )}
              <button disabled={busy} onClick={() => setInput("修改条件：")}>
                修改条件
              </button>
              <small>在输入框确认并发送；也可直接用自然语言更改。</small>
            </div>
          )}
        <div className="chat-thread-wrap">
          <div
            className="chat-thread"
            ref={threadRef}
            aria-live="polite"
            onScroll={measureStick}
            onWheel={onThreadWheel}
            onTouchStart={onThreadTouchStart}
            onTouchMove={onThreadTouchMove}
            onKeyDown={onThreadKeyDown}
            tabIndex={-1}
          >
            {messages.length === 0 && !run && (
              <div className="chat-welcome">
                <h3>{welcome.title}</h3>
                <p>{welcome.text}</p>
                {(isGlobal || isJob || company) &&
                  (isGlobal ? (
                    // 能力快捷卡（2026-12-04）：六类任务模板，带标签点选填入输入框
                    <div className="chat-suggestions">
                      {AGENT_QUICK_PROMPTS.map((item) => (
                        <button
                          key={item.label}
                          type="button"
                          title={item.prompt}
                          onClick={() => {
                            setInput(item.prompt);
                          }}
                        >
                          {item.label}
                        </button>
                      ))}
                    </div>
                  ) : (
                    <div className="chat-suggestions">
                      {suggestions.map((text) => (
                        <button
                          key={text}
                          type="button"
                          onClick={() => {
                            setInput(text);
                          }}
                        >
                          {text}
                        </button>
                      ))}
                    </div>
                  ))}
                {isGlobal && !effectiveConfigured && onBasicNavigate && (
                  <BasicModeGuide
                    onNavigate={onBasicNavigate}
                    onOpenFullSettings={onConfigureModel ?? (() => {})}
                    onConfigured={onModelConfigured ?? (async () => {})}
                  />
                )}
              </div>
            )}

            {messages.map((message) => (
              <ChatMessageItem
                key={message.id}
                message={{
                  ...message,
                  actions: message.actions
                    ?.filter(actionInScope)
                    .map(resolveAction),
                }}
                actionsDisabled={busy}
                onAcceptScope={acceptExpansion}
                onOpenJob={onOpenJob}
                onWorkshop={onWorkshop}
                onOpenInterview={onOpenInterview}
                showReasoning={showReasoning}
                editing={editing?.id === message.id}
                canMutate={canMutate}
                onStartEdit={startEdit}
                onEditSubmit={(target, content) => {
                  if (!effectiveConfigured) {
                    toast("请先配置模型；编辑内容仍在当前消息中", "error");
                    return;
                  }
                  stickRef.current = true;
                  setShowJump(false);
                  void send(content, { editMessageId: target.id }).then(
                    (ok) => {
                      if (ok) setEditing(null);
                    },
                  );
                }}
                onEditCancel={cancelEdit}
                onResend={resend}
                onDelete={(target) => void removeMessage(target.id)}
              />
            ))}

            {run && (
              <article className="chat-bubble assistant live-bubble">
                <div className="chat-bubble-head">
                  <span className="chat-avatar" aria-hidden="true">
                    知
                  </span>
                  <span className="message-author">
                    {run.approval
                      ? "知根 Agent · 等待确认"
                      : "知根 Agent · 正在工作"}
                  </span>
                </div>
                {sequential && run.segments.length ? (
                  <ChatSegments
                    segments={run.segments}
                    live={!run.approval}
                    showReasoning={showReasoning}
                  />
                ) : (
                  <>
                    {showReasoning && run.reasoning && (
                      <ReasoningBlock
                        text={run.reasoning}
                        live={!run.approval}
                      />
                    )}
                    <ToolTimeline steps={run.steps} running />
                    {run.answer && (
                      <div className="message-content">
                        <Markdown content={run.answer} />
                      </div>
                    )}
                  </>
                )}
                {run.error && <div className="run-error">{run.error}</div>}
                {Array.from(
                  new Map(
                    liveActions.map((action) => [action.id, action]),
                  ).values(),
                ).map((action) =>
                  isAgentJobAction(action) ? (
                    <JobActionCard
                      key={action.id}
                      action={action}
                      disabled
                      onOpenJob={onOpenJob}
                      onWorkshop={onWorkshop}
                      onOpenInterview={onOpenInterview}
                    />
                  ) : (
                    <ScopeExpansionCard
                      key={action.id}
                      action={resolveAction(action)}
                      disabled
                      onAccept={acceptExpansion}
                    />
                  ),
                )}
              </article>
            )}
            {floatingActions.map((action) => (
              <ScopeExpansionCard
                key={action.id}
                action={resolveAction(action)}
                disabled={busy}
                onAccept={acceptExpansion}
              />
            ))}

            {queue.map((item, index) => (
              <div
                className="queued-message"
                key={item.id}
                title={item.content}
              >
                <span className="queued-index">
                  {running ? `第 ${index + 1} 位待发送` : "待发送"}
                </span>
                <span className="queued-text">{item.content}</span>
                <button
                  type="button"
                  className="queued-remove"
                  aria-label="移除这条排队消息"
                  onClick={() => removeQueued(item.id)}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
          {showJump && (
            <button
              type="button"
              className="jump-bottom"
              onClick={jumpToBottom}
            >
              ↓ 回到底部
            </button>
          )}
        </div>

        {run?.approval && (
          <section className="agent-approval" aria-label="待确认工具调用">
            <div className="agent-approval-head">
              <h3>确认工具调用</h3>
              <span className="agent-approval-tool">{run.approval.tool}</span>
            </div>
            {/* 单行紧凑 JSON：完整保留待确认内容（可滚动查看），但不逐字段换行撑高卡片。 */}
            <pre>{JSON.stringify(run.approval.arguments ?? {})}</pre>
            <p>
              {run.approval.reason}
              。确认后仅执行这一次调用；选择「本会话始终允许」后，本会话内该工具的后续调用不再确认。
            </p>
            <div>
              <button
                type="button"
                className="button secondary"
                onClick={() => void approve(false)}
              >
                拒绝并继续
              </button>
              <button
                type="button"
                className="button secondary"
                onClick={() => void approve(true, true)}
              >
                本会话始终允许
              </button>
              <button
                type="button"
                className="button primary"
                onClick={() => void approve(true)}
              >
                确认执行
              </button>
            </div>
          </section>
        )}

        {error && (
          <div className="alert error chat-alert" role="alert">
            <span>{error}</span>
            {failedMessage && (
              <button
                type="button"
                disabled={busy || !effectiveConfigured}
                onClick={() =>
                  void send(failedMessage.content, {
                    editMessageId: failedMessage.id,
                  })
                }
              >
                重试本轮问题
              </button>
            )}
            {navigation && (
              <button
                type="button"
                onClick={() => {
                  void openConversation(navigation.conversationId).then(
                    (ok) => {
                      if (ok) onOpened?.(navigation.requestId);
                    },
                  );
                }}
              >
                重新打开目标对话
              </button>
            )}
            <button aria-label="关闭错误提示" onClick={clearError}>
              ×
            </button>
          </div>
        )}

        {showScopeOptions && !isGlobal && (
          <div
            className="scope-expansion-options"
            aria-label="选择扩大后的范围"
          >
            <span>将当前对话复制到：</span>
            {isJob && (
              <button
                type="button"
                className="button secondary small"
                disabled={busy || proposing}
                onClick={() => void requestExpansion("company")}
              >
                所属公司
              </button>
            )}
            <button
              type="button"
              className="button secondary small"
              disabled={busy || proposing}
              onClick={() => void requestExpansion("global")}
            >
              全项目
            </button>
            <button
              type="button"
              className="text-button"
              onClick={() => setShowScopeOptions(false)}
            >
              取消
            </button>
          </div>
        )}

        {/* 空闲但队列还有剩（停止/出错/刷新恢复后）：手动续发或清空，不自动发。 */}
        {queue.length > 0 && !busy && (
          <div className="queue-actions" role="status">
            <span>队列中还有 {queue.length} 条消息</span>
            <button
              type="button"
              className="button secondary small"
              onClick={() => void resumeQueue()}
            >
              发送队首消息
            </button>
            <button type="button" className="text-button" onClick={clearQueue}>
              清空队列
            </button>
          </div>
        )}

        <ChatComposer
          input={input}
          onInputChange={setInput}
          onQueue={() => void submit()}
          queueCount={queue.length}
          model={conversation.model}
          llmChannel={conversation.llm_channel}
          modelChannels={modelChannels}
          globalModels={globalModels}
          onModelChange={(model, channelId) =>
            void changeModel(model, channelId)
          }
          permissionMode={conversation.permission_mode}
          onPermissionModeChange={pickPermissionMode}
          running={running}
          awaiting={Boolean(run?.approval)}
          onStop={() => void stop()}
          onSend={() => void submit()}
          modelConfigured={effectiveConfigured}
          showReasoning={showReasoning}
          onToggleReasoning={toggleReasoning}
          editing={editing}
          onCancelEdit={cancelEdit}
          onManageExtensions={onManageExtensions}
          onConfigureModel={onConfigureModel}
          onOpenKnowledge={onOpenKnowledge}
          scopeLabel={scopeLabel}
          onExpandScope={
            !isGlobal && onNavigateConversation
              ? () => setShowScopeOptions((value) => !value)
              : undefined
          }
          locked={
            opening
              ? "正在打开会话…"
              : starting
                ? "正在开始本轮对话…"
                : cloning
                  ? "正在复制并打开对话…"
                  : proposing
                    ? "正在生成范围扩展卡片…"
                    : isGlobal || isJob || company
                      ? ""
                      : "请先在上方确认公司主体"
          }
          scopeName={
            isGlobal
              ? "全项目资料"
              : isJob
                ? `${jobCompany}的岗位资料`
                : company || "未选定公司"
          }
          contextTokens={contextTokens}
          contextWindow={activeWindow}
          contextMeasured={Boolean(measuredUsage)}
          compressing={compressing}
          hasConversation={conversation.id !== null}
          canCompress={canCompress}
          onCompress={() => void compressContext()}
          contextSlices={contextSlices}
          usageChannelId={reasoningOptions?.channel_id ?? ""}
          reasoningLevel={conversation.reasoning_level}
          reasoningOptions={reasoningOptions}
          onReasoningLevelChange={(level) =>
            void changeReasoningLevel(level)
          }
        />
      </section>

      {modeDialog && (
        <div
          className="modal-backdrop"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) setModeDialog(false);
          }}
        >
          <section
            className="modal paper-panel mode-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="mode-dialog-title"
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.stopPropagation();
                setModeDialog(false);
              }
            }}
          >
            <div className="section-heading">
              <div>
                <h2 id="mode-dialog-title">切换到「完全访问」？</h2>
              </div>
            </div>
            <p className="muted body-small">
              此后本会话的外部工具（MCP）调用将不再逐次确认，直接自动执行；调用参数仍会发送到已启用的外部服务。读取简历后的外发调用仍会要求确认。
            </p>
            <div className="modal-actions">
              <button
                type="button"
                className="button secondary"
                onClick={() => setModeDialog(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="button primary"
                autoFocus
                onClick={() => {
                  setModeDialog(false);
                  void changePermissionMode("full");
                }}
              >
                确认切换
              </button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}

function toComposerChannel(item: LlmChannel): ComposerChannel {
  const models = item.models.filter(Boolean);
  if (item.model && !models.includes(item.model)) models.unshift(item.model);
  return {
    id: item.id,
    name: item.name,
    model: item.model,
    models,
    context_tokens: item.context_tokens ?? null,
  };
}
