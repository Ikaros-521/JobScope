export type Job = {
  id: string;
  title: string;
  company: string;
  location: string;
  salary: string;
  url: string;
  source: string;
  updated_at: string;
  description: string;
  evidence_ids: string[];
  tags: string[];
  platform_tags?: string[];
  personal_tags?: string[];
  description_source?: string;
  description_source_note?: string;
  description_status?: string;
  detail_collected_at?: string;
  detail_source_url?: string;
  description_truncated?: boolean; // 列表端点裁剪过正文；全文走 /jobs/{id}
  starred?: boolean;
  starred_at?: string; // 收藏标记：重采集幸存，见 repository.save_job
  // 列表决策信息（2026-12-06 批次 2，repository._attach_decision_info 批量附带）：
  // 适配分=最新一份报告 score（规则报告 None 照实 null）；可靠度=公司实体最新参考分。
  analysis_score?: number | null;
  reliability_score?: number | null;
  // 规则版词项预览（批次 2 D1 尾项）：无模型分且完整 JD 时附带，与 analyze() 同口径。
  rule_terms_hit?: number;
  rule_terms_total?: number;
  pipeline_status?:
    "interested" | "applied" | "interviewing" | "offer" | "archived"; // 机会管线：与收藏同篮，重采集幸存
  pipeline_status_changed_at?: string;
  pipeline_note?: string; // 跟进备注（2026-11-18）：下一步行动；'' 清空
  pipeline_due?: string; // 截止日 YYYY-MM-DD：今日概览据此生成待办
  pipeline_track?: "main" | "shift"; // 求职线（2026-11-22 P1）：主线=现有经验保底，转型线=新叙事；漏斗按线分母
  // 大概无回音（2026-12-11 批次 6）：已投递超过 14 天没变化且没设截止日。后端读路径现算、不落库，
  // 只有确有此事的岗位才带这个键（值 = 已多少天没变化）。
  quiet_days?: number;
  // 待决策结论（2026-12-12 批次 7B）：'不投' / '稍后'（decide_until 之前不回队列）。用户意图，重采集幸存；
  // 标星或给管线状态（去投）时连带清掉。
  decide?: "no" | "later";
  decide_until?: string; // YYYY-MM-DD
  decided_at?: string;
};
// 漏斗转化与归因（2026-11-22）：曾到达口径（事件流∪当前状态），分母不足时 rate 为 null。
// 推进天数给中位+四分位；1 条样本就算，n<10 时前端标注「参考有限」。
export type PipelineFunnelStep = {
  from: string;
  to: string;
  rate: number | null;
  cycle_days: number | null;
  cycle_n: number;
  median_days: number | null;
  p25_days: number | null;
  p75_days: number | null;
};
export type PipelineFunnelBucket = {
  key: string;
  label: string;
  applied: number;
  interviewing: number;
  offer: number;
  interview_rate: number | null;
};
// 投递批次 cohort（P2）：同一 ISO 周首次投递的岗位为一批，累计追踪其走向。
export type PipelineFunnelCohort = {
  week_start: string;
  applied: number;
  interviewing: number;
  offer: number;
  active: number;
};
// 周几投递（P2）：weekday 取 1=周一 … 7=周日（UTC 事件戳口径）。
export type PipelineFunnelWeekday = {
  weekday: number;
  applied: number;
  interviewing: number;
  rate: number | null;
};
// 求职线分组（2026-11-22 P1）：主线/转型线各自的曾到达与三步转化，未设线的岗位只进总口径。
export type PipelineFunnelTrack = {
  track: "main" | "shift";
  label: string;
  stages: { status: string; count: number }[];
  steps: PipelineFunnelStep[];
};
export type PipelineFunnel = {
  stages: { status: string; count: number }[];
  steps: PipelineFunnelStep[];
  attribution: {
    by_source: PipelineFunnelBucket[];
    by_resume: PipelineFunnelBucket[];
    by_reliability: PipelineFunnelBucket[];
  };
  archived_untracked: number;
  tracks?: PipelineFunnelTrack[];
  cohorts?: PipelineFunnelCohort[];
  by_weekday?: PipelineFunnelWeekday[];
};
// 机会管线回顾（收藏夹顶部）：纯本地统计，各列表截前 8 条。
export type PipelineReviewItem = {
  id: string;
  title: string;
  company: string;
  status: string;
  changed_at: string;
  starred_at: string;
};
// 大概无回音（2026-12-11 批次 6）：已投递超过 days 天没变化、且没设截止日的岗位，从每日提醒里收起。
// count 是全量；items 最多 30 条（没变化最久的排前）；remind_days 是「继续跟进」默认给的截止日（天后）。
export type PipelineQuiet = {
  days: number;
  remind_days: number;
  count: number;
  items: (PipelineReviewItem & { quiet_days: number })[];
};
export type PipelineReview = {
  totals: Record<string, number>;
  stale_days: number;
  new_favorites: PipelineReviewItem[];
  recent_changes: PipelineReviewItem[];
  follow_ups: PipelineReviewItem[];
  quiet?: PipelineQuiet;
  funnel?: PipelineFunnel;
  offers?: OfferComparison[];
  prescriptions?: Prescriptions;
};
export function getPipelineReview() {
  return api<PipelineReview>("/jobs/pipeline/review");
}
// 行动处方（2026-11-22）：漏斗数据 → 可执行动作。规则版确定性结论；target 是建议前往的视图。
export type PipelinePrescription = {
  id: string;
  level: "info" | "warn";
  title: string;
  evidence: string;
  action: string;
  target: "favorites" | "workshop" | "interview" | "profile" | "jobs";
  cta: string;
};
export type TodayPlan = {
  date: string;
  targets: { apply: number; apply_basis: string };
  done: { apply: number };
  follow_ups: number;
};
export type Prescriptions = {
  prescriptions: PipelinePrescription[];
  today_plan: TodayPlan;
  generated_at: string;
};
export function getPrescriptions() {
  return api<Prescriptions>("/jobs/pipeline/prescriptions");
}
// 空窗期叙事（2026-11-22）：资料库 gap 条目 → 简历段落/面试应答/电梯陈述，生成即落版本。
export type GapNarrative = {
  id: string;
  origin: string;
  job_id: string;
  job_title: string;
  created_at: string;
  payload: {
    pitch: string;
    resume_block: string;
    interview_block: string;
    entry_ids: string[];
    entry_titles: string[];
  };
};
export function startGapNarrativeRun(payload: {
  job_id?: string;
  jd_text?: string;
  job_title?: string;
}) {
  return post<{ run_id: string; reused: boolean }>(
    "/profile/gap-narrative/runs",
    payload,
  );
}
const GAP_STREAM_EVENTS = ["start", "done", "error", "end"] as const;
export function openGapNarrativeStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/profile/gap-narrative/runs/${encodeURIComponent(runId)}/stream`,
    GAP_STREAM_EVENTS,
    onEvent,
  );
}
export function listGapNarratives() {
  return api<{ narratives: GapNarrative[] }>("/profile/gap-narratives");
}
// 生存跑道（2026-11-22 P2）：月支出/存款/社保/失业金，只存本机、绝不进模型素材池。
// 跨页只展示推导值（跑道月数/断缴月数），金额原值只在本页可见。
export type RunwayClaim = "" | "not_claimed" | "claimed" | "ineligible";
export type RunwayProfile = {
  monthly_expense: number | null;
  savings: number | null;
  social_security_last_month: string;
  unemployment_claim: RunwayClaim;
  notes: string;
  updated_at: string;
};
export type RunwayDerived = {
  runway_months: number | null;
  paused_months: number | null;
  claim_hint: string;
  medical_hint: string;
};
export type RunwayPayload = {
  profile: RunwayProfile | null;
  derived: RunwayDerived | null;
};
export function getRunway() {
  return api<RunwayPayload>("/runway");
}
export function saveRunway(body: {
  monthly_expense?: number | null;
  savings?: number | null;
  social_security_last_month?: string;
  unemployment_claim?: RunwayClaim;
  notes?: string;
}) {
  return api<RunwayPayload>("/runway", {
    method: "PUT",
    body: JSON.stringify(body),
  });
}
// 测评（2026-11-22 首版；2026-11-24 取舍卷题型改 best-worst 选题，并新增第二种考卷「工作风格卷」）。
// 两卷同页分页签、同一存储各留最近 5 份，payload.kind 区分：bws = JD 取舍卷，style = 工作风格卷
//（改版前的记录没有 kind，按 bws 算）。两卷都走服务端纯规则计分，无 LLM。
// JD 取舍卷：每题 4 段真实 JD 片段，点出「最想投」「最不想投」各一条 → 隐性筛选条件报告。
// verdict: strong_like/like/neutral/avoid/strong_avoid/uncertain；score = 最想投率 − 最不想投率（-1–1）。
export type JdTrial = { id: string; items: string[] };
export type JdAnswer = {
  trial_id: string;
  best: number;
  worst: number;
  rt_ms: number;
};
export type JdAssessmentFeature = {
  key: string;
  dim: string;
  dim_label: string;
  phrase: string;
  screen: string;
  n_present: number;
  best: number;
  worst: number;
  best_rate: number;
  worst_rate: number;
  score: number;
  se: number;
  verdict:
    "strong_like" | "like" | "neutral" | "avoid" | "strong_avoid" | "uncertain";
  low_confidence: boolean;
};
export type JdAssessmentQuality = {
  attention_pass: boolean;
  anchor_agreement: number;
  anchors: number;
  rt_excluded: number;
  valid_trials: number;
  total_trials: number;
  flags: string[];
  grade: "ok" | "weak";
};
export type JdAssessmentReport = {
  quality: JdAssessmentQuality;
  features: JdAssessmentFeature[];
  dimensions: {
    key: string;
    label: string;
    onet: string;
    score: number;
    verdict: string;
  }[];
  actions: {
    prefer: string[];
    avoid: string[];
    prefer_line: string;
    avoid_line: string;
  };
  note: string;
};
export type JdAssessmentItem = {
  id: string;
  created_at: string;
  payload: {
    kind?: "bws" | "style";
    responses: JdAnswer[];
    report: JdAssessmentReport;
  };
};
// 工作风格卷（2026-11-24）：陈述句 + 五级同意度（value 0–4）→ 四轴剖面 + 逐轴三档 + 原型速记。
// band：clear = 明显（重测稳定）/ slight = 略偏（方向大概率正确，重测可能归为不明显）/ even = 不明显。
// d 是轴分 [-2, 2]，单位是量表上的「格」：正 = 偏 b 极，负 = 偏 a 极。
export type WorkStyleBand = "clear" | "slight" | "even";
export type WorkStylePoleKey =
  | "solo"
  | "team"
  | "grounded"
  | "vision"
  | "logic"
  | "empathy"
  | "order"
  | "agile";
export type StyleItem = { id: string; text: string };
export type StyleAnswer = { item_id: string; value: number; rt_ms: number };
export type WorkStyleTrial = {
  items: StyleItem[];
  scale: { value: number; label: string }[];
  model: string;
};
export type WorkStyleAxisReport = {
  key: string;
  label: string;
  question: string;
  pole_a: WorkStylePoleKey;
  pole_a_name: string;
  pole_b: WorkStylePoleKey;
  pole_b_name: string;
  d: number;
  se: number;
  band: WorkStyleBand;
  band_label: string;
  pole: WorkStylePoleKey | null;
  pole_name: string | null;
  n_items: number;
};
export type WorkStylePole = {
  key: WorkStylePoleKey;
  name: string;
  band: WorkStyleBand;
  band_label: string;
  d: number;
  tagline: string;
  strengths: string[];
  watch_outs: string[];
  seek: string[];
  caution: string[];
};
export type WorkStyleReport = {
  kind: "style";
  model: string;
  quality: {
    attention_pass: boolean;
    straight: boolean;
    fast_items: number;
    items: number;
    agree_bias: number;
    flags: string[];
    grade: "ok" | "weak";
  };
  axes: WorkStyleAxisReport[];
  // poles 是判型极（≥ 略偏）的完整画像，按强度排序；type.name 只是前两极的原型速记，以 axes 为准。
  type: {
    poles: WorkStylePoleKey[];
    names: string[];
    headline: string;
    name: string;
    essence: string;
    fits: string;
    drains: string;
    rank: {
      pole: WorkStylePoleKey;
      name: string;
      band: WorkStyleBand;
      band_label: string;
    }[];
  };
  poles: WorkStylePole[];
  note: string;
};
export type StyleAssessmentItem = {
  id: string;
  created_at: string;
  payload: { kind: "style"; responses: StyleAnswer[]; report: WorkStyleReport };
};
// 列表接口不筛卷别时两卷混排，用联合类型；窄化用 payload.kind。
export type AssessmentRecord = {
  id: string;
  created_at: string;
  payload: {
    kind?: "bws" | "style";
    responses: (JdAnswer | StyleAnswer)[];
    report: JdAssessmentReport | WorkStyleReport;
  };
};
// 两卷互证（读时计算，谁后做都能立刻互证）：风格极 × 取舍卷构念判定 → 印证（match）或取舍（tradeoff）。
// missing = 还没做过的卷；legacy = 仍是旧版题型报告的卷；cross 为 null 时看这两个字段说明原因。
export type JdAssessmentCrossNote = {
  kind: "match" | "tradeoff";
  kind_label: string;
  text: string;
  style_pole: WorkStylePoleKey;
  style_name: string;
  style_band: WorkStyleBand;
  bws_key: string;
  bws_label: string;
  bws_phrase: string;
  bws_best: number;
  bws_worst: number;
  bws_n: number;
};
export type JdAssessmentCross = {
  notes: JdAssessmentCrossNote[];
  matches: number;
  tradeoffs: number;
  summary: string;
};
export type JdAssessmentCrossState = {
  cross: JdAssessmentCross | null;
  missing: ("bws" | "style")[];
  legacy: ("bws" | "style")[];
};
export function getJdAssessmentTrials(seed?: number) {
  return api<{ trials: JdTrial[] }>(
    `/jd-assessment/trials${seed != null ? `?seed=${seed}` : ""}`,
  );
}
export function getJdAssessments(kind?: "bws" | "style") {
  return api<{ assessments: AssessmentRecord[] }>(
    `/jd-assessment${kind ? `?kind=${kind}` : ""}`,
  );
}
export function submitJdAssessment(responses: JdAnswer[], seed?: number) {
  return post<JdAssessmentItem>("/jd-assessment", { responses, seed });
}
export function getWorkStyleTrials(seed?: number) {
  return api<WorkStyleTrial>(
    `/jd-assessment/style/trials${seed != null ? `?seed=${seed}` : ""}`,
  );
}
export function submitWorkStyle(responses: StyleAnswer[], seed?: number) {
  return post<StyleAssessmentItem>("/jd-assessment/style", { responses, seed });
}
export function getJdAssessmentCross() {
  return api<JdAssessmentCrossState>("/jd-assessment/cross");
}
// 触达话术（2026-11-22）：生成即落版本，A/B 靠 used_at 使用标记；平台发送由用户在招聘站手动完成。
export type OutreachVersion = {
  id: string;
  job_id: string;
  kind: "greeting" | "followup";
  text: string;
  origin: string;
  created_at: string;
  used_at: string;
};
export function getOutreachVersions(jobId: string) {
  return api<{ versions: OutreachVersion[] }>(
    `/jobs/${encodeURIComponent(jobId)}/outreach`,
  );
}
export function startOutreachRun(jobId: string, kind: "greeting" | "followup") {
  return post<{ run_id: string; reused: boolean }>(
    `/jobs/${encodeURIComponent(jobId)}/outreach/runs`,
    { kind },
  );
}
const OUTREACH_STREAM_EVENTS = ["start", "done", "error", "end"] as const;
export function openOutreachStream(
  jobId: string,
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/jobs/${encodeURIComponent(jobId)}/outreach/runs/${encodeURIComponent(runId)}/stream`,
    OUTREACH_STREAM_EVENTS,
    onEvent,
  );
}
export function markOutreachUsed(jobId: string, versionId: string) {
  return post<{ marked: boolean }>(
    `/jobs/${encodeURIComponent(jobId)}/outreach/${encodeURIComponent(versionId)}/used`,
  );
}
// 列表端点的 text 可能被裁剪（text_truncated），text_hit 是搜索命中处的全文摘要窗口。
export type Evidence = {
  id: string;
  title: string;
  url: string;
  source: string;
  kind: string;
  company: string;
  text: string;
  collected_at: string;
  published_at: string | null;
  content_hash: string;
  text_truncated?: boolean;
  text_hit?: string;
};
export type Source = {
  id: string;
  name: string;
  kind: string;
  transport_mode: string;
  status: string;
  description: string;
  login?: string;
  cities: string[];
  hot: string[];
  browser_collectable?: boolean;
};
export type Task = {
  id: string;
  source: string;
  query: string;
  status: string;
  message: string;
  created_at: string;
  count: number;
  kind?: string;
  total?: number;
  processed?: number;
  failed?: number;
  // 面经搜索任务（2026-11-29）：候选随任务返回，result_status 保留 douyin 细粒度状态
  candidates?: ExperienceCandidate[];
  result_status?: string;
  log?: string;
  // 自动预消化标记（2026-12-11 批次 4）：由「标星 / 已投递即补齐参考」在后台发起的任务（采集记录里
  // 据此标出「自动补齐」，与用户手动发起的区分）。
  auto?: boolean;
  // 排队位（2026-12-11 易用性批次 2）：浏览器忙时作业先排队，running 期间带位次、轮到执行即清掉；
  // updated_at 每次落盘都盖（后端 2026-12-11 起补齐），终态任务的 updated_at − created_at 即耗时。
  queue_position?: number;
  updated_at?: string;
};
export type PageInfo = {
  page: number;
  page_size: number;
  total: number;
  pages: number;
};
export type ResearchRun = {
  id: string;
  status: string;
  strategy: string;
  duration_ms: number;
  context_characters: number;
  limits?: { context_characters: number };
  scope: { kind: string; company?: string };
  plan?: {
    query: string;
    planner: string;
    concepts: string[];
    companies: string[];
  };
  degraded: string[];
  events: ToolStep[];
};
export type SalaryMetrics = {
  matched_jobs: number;
  known_monthly_jobs: number;
  unknown_monthly_jobs: number;
  threshold: number | null;
  threshold_basis: string;
  location: string;
  skills?: string[];
};
export type ChatResult = {
  answer: string;
  mode: string;
  citations: Citation[];
  conversation_id: string;
  trace?: ResearchRun;
  metrics?: SalaryMetrics | null;
  pending_approval?: {
    approval_id: string;
    tool: string;
    arguments: Record<string, unknown>;
    reason: string;
  } | null;
};
export type Citation = {
  id: string;
  title: string;
  url: string;
  excerpt: string;
  company?: string;
  source?: string;
  locators?: { start: number; end: number; page: string }[];
};
export type ChatMessage = {
  role: "user" | "assistant";
  content: string;
  mode?: string;
  citations?: Citation[];
  trace?: ResearchRun;
  metrics?: SalaryMetrics | null;
};
export type Analysis = {
  job_id: string;
  resume_revision: number;
  score: number | null;
  coverage: number;
  method: string;
  requirements: {
    requirement: string;
    status: string;
    evidence: unknown;
    dimension: string;
    rationale?: string;
    jd_quote?: string;
    hard?: boolean;
    overridden?: boolean;
  }[];
  strengths: string[];
  gaps: string[];
  questions: string[];
  salary: unknown;
  company_summary: unknown;
  evidence_ids: string[];
  limitations?: string | string[];
  resume_label?: string;
  hard_conditions?: unknown[];
  dimensions?: Record<string, unknown>;
};
export type BrowserStatus = {
  installed: boolean;
  running: boolean;
  message: string;
};
export type Transport = "http" | "sse" | "stdio";
export type Tool = {
  name: string;
  description: string;
  annotations?: { readOnlyHint?: boolean };
};
export type Server = {
  id: string;
  name: string;
  transport: Transport;
  url: string;
  command: string;
  args: string[];
  enabled: boolean;
  tested: boolean;
  token_set: boolean;
  env_keys: string[];
  headers_set: string[];
  tools: Tool[];
  allowed_tools: string[];
  auto_tools: string[];
};
export type SkillResource = { path: string; characters: number };
export type Skill = {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  category?: string;
  author?: string;
  keywords?: string[];
  icon?: string;
  resources: SkillResource[];
  scripts: string[];
};
export type Extensions = { servers: Server[]; skills: Skill[] };
export type MarketMcp = {
  id: string;
  name: string;
  icon: string;
  category: string;
  desc: string;
  official?: boolean;
  transport: Transport;
  url?: string;
  command?: string;
  args?: string[];
  repo?: string;
  needs_key?: string;
  needs_config?: boolean;
  installed?: boolean;
};
export type MarketSkill = {
  id: string;
  name: string;
  title?: string;
  icon: string;
  category: string;
  desc?: string;
  content?: string;
  installed?: boolean;
  repo?: string;
  path?: string;
  official?: boolean;
  stars?: number;
};
export type MarketPayload = {
  curated_mcp: MarketMcp[];
  curated_skills: MarketSkill[];
  online: {
    skills: MarketSkill[];
    mcp: MarketMcp[];
    fetched_at?: number;
  } | null;
  fetched_at: number | null;
};

// 全局对话：run-based 流式会话
export type ChatMode = "research" | "general";
// 会话级工具权限档位：confirm=外部工具逐次确认；autonomous=只读/自动执行白名单直跑；full=全部自动执行
export type PermissionMode = "confirm" | "autonomous" | "full";
export type StoredMessage = {
  id: string;
  ts: string;
  role: "user" | "assistant";
  content: string;
  reasoning?: string;
  mode?: string;
  interrupted?: boolean;
  // failed/failure：生成失败的回复也落库保留（执行过程可复查），failure 是对外失败原因
  failed?: boolean;
  failure?: string;
  // kind='compaction' 是压缩检查点；compacted 表示该消息已被压缩折叠（仅 UI 呈现，不进模型上下文）
  kind?: string;
  compacted_count?: number;
  compacted?: boolean;
  citations?: Citation[];
  trace?: ResearchRun;
  metrics?: SalaryMetrics | null;
  actions?: ChatAction[];
  // 顺序显示模式的分段日志：思维链/正文/工具步骤按发生顺序穿插（旧消息没有，回落合并显示）
  timeline?: ChatSegment[];
};
export type ConversationScope =
  | { kind: "global" }
  | { kind: "company"; company: string }
  | { kind: "job"; company: string; job_id: string };
export type ScopeExpansion = {
  id: string;
  type: "scope_expansion";
  source_scope: ConversationScope;
  target_scope: ConversationScope;
  reason: string;
  target_conversation_id: string | null;
};
// Agent 内部动作卡（2026-11-23）：评估/工坊跳转卡随消息落库、自包含可直接导航，无需服务端 accept
export type AgentJobAction = {
  id: string;
  type: "assess_job" | "optimize_resume" | "interview_job";
  job_id: string;
  title: string;
  company: string;
  reason?: string;
  instructions?: string;
};
export type ChatAction = ScopeExpansion | AgentJobAction;
export function isAgentJobAction(action: ChatAction): action is AgentJobAction {
  return (
    action.type === "assess_job" ||
    action.type === "optimize_resume" ||
    action.type === "interview_job"
  );
}
export type ConversationNavigation = {
  requestId: string;
  conversationId: string;
  scope: ConversationScope;
};
export type ScopeExpansionResult = {
  conversation_id: string;
  scope: ConversationScope;
  source_conversation_id: string;
  action_id: string;
};
export type ModelUsage = {
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
};
export type ToolStep = {
  step: number;
  tool: string;
  duration_ms: number;
  label?: string;
  status?: string;
  arguments?: Record<string, unknown>;
  result_preview?: string;
  selected?: number;
  matched_jobs?: number;
  calls?: number;
  action?: ChatAction;
  // 模型轮次（tool=agent_model）回传的真实用量；渠道未提供 usage 时缺省。
  usage?: ModelUsage;
};
// 顺序显示模式的分段：思维链/正文按段追加，工具步骤穿插其间，与发生顺序一致。
// step 段有两种来源：流式增量（step 键）与落库回放（event 键，general_agent._event），渲染层两个键都兼容。
export type ChatSegment =
  | { kind: "reasoning" | "text"; text: string }
  | { kind: "step"; step?: ToolStep; event?: ToolStep };
// 系统设置：存服务端（跨浏览器一致），含聊天显示模式、思维链显隐、Agent 执行限额与市场检索源。
export type AgentLimits = {
  max_model_calls: number;
  max_tool_calls: number;
  context_characters: number;
  max_seconds: number;
};
export type SystemSettings = {
  chat_display_mode: "merged" | "sequential";
  show_reasoning: boolean;
  agent_limits: AgentLimits;
  market_source: "official" | "china";
  agent_fallback_channel: string;
  chat_memory_enabled: boolean;
  // 上下文自动压缩（2026-12-05）：可折叠历史超阈值后自动后台压缩。
  chat_auto_compress: boolean;
  // 每日自动备份（2026-12-05）：应用运行期间当天没备份过就自动落一份。
  backup_auto_daily: boolean;
  // 数据裁剪（2026-12-05）：启动时删除超过 90 天的终态任务记录，失败与待处理全保留。
  auto_prune_enabled: boolean;
  // 标星即评估（2026-12-06 批次 2 D2）：新收藏岗位自动后台起评估 run（默认开）。
  auto_analyze_on_star: boolean;
  // 标星即补齐求职参考（2026-12-11 批次 4 D）：新收藏 / 新标记已投递的岗位，后台自动为这家公司
  // 跑一遍一键完备（本地层先算、浏览器步骤排队；每小时 6 家、每天 30 家，7 天内不重复）。
  auto_research_on_star: boolean;
  // 面经 ASR（2026-11-29）：faster-whisper 档位（可选依赖，设置中心安装）与媒体保留。
  asr_model: "tiny" | "base" | "small" | "medium";
  experience_keep_media: boolean;
  // 模拟面试 TTS（2026-12-01）：语音合成引擎、音色与语速。
  tts_engine: "edge-tts";
  tts_voice: string;
  tts_rate: string;
};
export type ApprovalRequest = {
  approval_id: string;
  tool: string;
  arguments: Record<string, unknown>;
  reason: string;
  run_id?: string;
};
export type ChatRunStatus = {
  run_id: string;
  conversation_id: string;
  done: boolean;
  cancelled: boolean;
  awaiting_approval: boolean;
  pending_approval: ApprovalRequest | null;
};
export type ChatScope =
  | { kind: "global" }
  | { kind: "company"; company: string }
  | { kind: "job"; jobId: string; company: string; title?: string };
export type ConversationSummary = {
  id: string;
  title: string;
  mode: ChatMode;
  model: string;
  llm_channel: string;
  permission_mode: PermissionMode;
  // ''=跟随渠道默认档；非空=本会话显式选定的推理档位键。
  reasoning_level: string;
  // 会话来源（批次 3 会话任务归组）：'task'=资料库导入、「问 Agent」等任务入口创建；''=普通对话。
  origin: string;
  updated_at: string;
  message_count: number;
  preview: string;
};
export type ConversationConditions = {
  location: string;
  threshold: number | null;
  operator: string;
  threshold_basis: string;
  exclude_outsourcing: boolean;
  clarification: string;
};
export type ConversationDetail = {
  conditions?: ConversationConditions;
  id: string;
  scope: { kind: string; company?: string; job_id?: string };
  title: string;
  mode: ChatMode;
  model: string;
  llm_channel: string;
  permission_mode: PermissionMode;
  reasoning_level: string;
  // 会话来源（批次 3 会话任务归组）：'task'=任务入口创建；''=普通对话。
  origin?: string;
  created_at: string;
  updated_at: string;
  messages: StoredMessage[];
  active_run: ChatRunStatus | null;
  scope_expansions?: ScopeExpansion[];
  lineage?: { source_conversation_id: string; action_id: string } | null;
};
export type ChatRunStart = {
  run_id: string;
  conversation_id: string;
  user_message_id: string;
  title: string | null;
};
export type AnalyzeRunStart = {
  run_id: string;
  reused: boolean;
  report?: Analysis;
};
export type ReportSummary = {
  id: string;
  created_at: string;
  method: string;
  score: number | null;
};
export type JobReports = { reports: ReportSummary[]; latest: Analysis | null };
export type ModelProvider = {
  mode: string;
  channel: string;
  protocol: "openai" | "anthropic";
  url: string;
  model: string;
  local_model: string;
  key_set: boolean;
  source: string;
  context_tokens?: number | null;
  max_output_tokens?: number | null;
  saved_channel_id?: string;
};
export type Channel = {
  id: string;
  name: string;
  url: string;
  protocol: "openai" | "anthropic";
  models: string[];
  embeddings: string[] | null;
  note?: string;
};
export type ModelMetadata = {
  context_tokens: number;
  source: string;
  checked_at: string;
};
// 已保存的对话渠道：每条自带地址/密钥/默认模型/模型列表，可激活为全局默认
export type ChannelTestRecord = {
  target: "llm" | "embedding";
  model: string;
  ok: boolean;
  duration_ms: number;
  at: string;
};
export type LlmChannel = {
  id: string;
  name: string;
  channel: string;
  protocol: "openai" | "anthropic";
  url: string;
  model: string;
  models: string[];
  embeddings?: string[];
  context_tokens: number | null;
  max_output_tokens?: number | null;
  key_set: boolean;
  // 推理档位：档位键 → 并入请求体的参数片段（见后端 reasoning.py）；缺省=该渠道不提供档位。
  reasoning?: Record<string, Record<string, unknown>> | null;
  reasoning_default?: string;
  // 用户自填的配额上限；缺省=不统计。用量来自本实例的调用台账（usage_ledger.py）。
  quota?: ChannelQuota | null;
  last_test?: ChannelTestRecord | null;
};
export type LlmChannelDraft = {
  id?: string;
  name: string;
  channel: string;
  protocol: "openai" | "anthropic";
  url: string;
  model: string;
  models?: string[];
  embeddings?: string[];
  key?: string;
  clear_key?: boolean;
  context_tokens?: number | null;
  max_output_tokens?: number | null;
  reasoning?: Record<string, Record<string, unknown>> | null;
  reasoning_default?: string;
  quota?: ChannelQuota | null;
};
// 已保存渠道的测试/拉列表：带上 channel_id，后端才能用该渠道已保存的密钥而不是全局配置。
export type ModelConnectionInput = {
  target: "llm" | "embedding";
  channel_id?: string;
  config: {
    mode: "disabled" | "remote" | "local";
    channel: string;
    protocol: "openai" | "anthropic";
    url: string;
    model: string;
    local_model?: string;
    key?: string;
    clear_key?: boolean;
    context_tokens?: number | null;
  };
};
export type RunEvent = { event: string; data: Record<string, unknown> };

// 求职参考分析：字段口径以后端 reliability/models.py 与 main.py 的端点返回为准。
export type ReliabilityFinding = {
  text: string;
  rule: string;
  kind: "assessment" | "material";
  // material 类的 score 恒为 null：那个数字量的是本项目存了几条材料，不是对公司的评价。
  score: number | null;
  source_class: string;
  evidence_id: string;
  // 信号本身的采集时刻；过期判定发生在重算时，过期依据会落进 missing 不进 findings。
  collected_at?: string;
  // 句子里那组原始数字（旧报告没有这个字段）：事实小图只画这里声明过的数字，不从文字反解析。
  data?: Record<string, number>;
};
export type ReliabilityDimension = {
  dimension: string;
  label: string;
  score: number | null;
  confidence: number;
  findings: ReliabilityFinding[];
  evidence_ids: string[];
  missing: string[];
};
export type ReliabilityReport = {
  company_id: string;
  company: string;
  nature: "subjective_reference";
  score: number | null;
  // 顶层 confidence 是「按权重算出的维度覆盖度」，不是单维度的依据充分度，别和维度里那个混称。
  confidence: number;
  summary: string;
  disclaimer: string;
  dimensions: ReliabilityDimension[];
  rubric_version: string;
  wording_version: string;
  disclaimer_version: string;
  computed_at: string;
  input_hash: string;
  evidence_ids: string[];
  limitations: string[];
  // 重新计算时自动刷新的本地统计（不联网）；来源被用户关闭时为 null。
  collection?: {
    source: string;
    status: string;
    message: string;
    count: number;
  } | null;
};
// 单公司历史趋势：只对比这家公司自己的相邻两次快照，没有任何跨公司对照。
export type ReliabilitySnapshot = {
  computed_at: string;
  input_hash: string;
  score: number | null;
  confidence: number;
  dimensions: Record<string, number | null>;
  rules: Record<string, number | null>;
};
export type ReliabilityDiff = {
  before: string;
  after: string;
  score_before: number | null;
  score: number | null;
  rules: { rule: string; before: number | null; after: number | null }[];
  // material 的 score 恒为 null，它的「变化」只能体现为登记出现/消失，不带任何数字。
  materials: { rule: string; appeared: boolean }[];
};
export type ReliabilityHistory = {
  company: string;
  company_id: string;
  items: ReliabilitySnapshot[];
  diffs: ReliabilityDiff[];
};
// 采集类端点的 status 词表（collectors/local）；抽取端点另有 skipped、degraded，所以这里不收成闭集。
export type SignalActionResult = { status: string; message: string };
// 单来源采集 / 抽取默认后台执行（2026-12-11 D3）：端点只做入参校验，随后立即返回排队中的任务，
// 结果经 settleTask 轮询任务记录拿到（status、message、count 都在任务上）。
export type QueuedSignalAction = { task: Task; queued: true };
export type SignalFieldMapping = Record<string, Record<string, string[]>[]>;
export type SignalSourceDraft = {
  mode: "disabled" | "enabled";
  key?: string;
  url?: string;
  auth_header?: string;
  auth_prefix?: string;
  company_param?: string;
  fields?: SignalFieldMapping;
};
export type SignalSource = {
  name: string;
  tier: "free" | "paid";
  transport: string;
  status: string;
  rules: string[];
  description: string;
  mode: "disabled" | "enabled";
  implemented: boolean;
  ready: boolean;
  unavailable_reason: string;
  manual_only?: boolean;
  url?: string;
  updated_at?: string;
  key_set?: boolean;
  auth_header?: string;
  auth_prefix?: string;
  company_param?: string;
  fields?: SignalFieldMapping;
  last_run?: Task | null;
};

export function getReliability(company: string) {
  return api<{ report: ReliabilityReport | null }>(
    `/companies/${encodeURIComponent(company)}/reliability`,
  );
}
// 横评候选：实体表全量（含未算过的公司），分数照实 null——没算过就是没算过；按名称排序，不带名次语义。
// jobs_count 是实体口径（名称+别名归并）下的已存岗位数，检索时判断哪家有数据用。
export type CompareCompany = {
  company: string;
  credit_code: string;
  score: number | null;
  confidence: number | null;
  computed_at: string | null;
  jobs_count: number;
};
export function getCompareCompanies(q = "") {
  return api<{ companies: CompareCompany[] }>(
    `/reliability/compare?q=${encodeURIComponent(q)}`,
  );
}
// 岗位分层概要（compare 端点 companies 模式）：职类构成 + 职类×经验×学历逐层报价对照。
// 中位数只在过闸层给出（本公司 ≥2 条、同城同层 ≥5 条），与报告 pay_vs_city_median 同源同闸门。
export type CompareLayer = {
  role: string;
  experience: string;
  education: string;
  company_jobs: number;
  city_jobs: number;
  company_median?: number;
  city_median?: number;
  ratio?: number;
  gate: "pass" | "few_company" | "few_city";
};
export type CompareLayers = {
  city: string;
  total_jobs: number;
  parseable: number;
  mix: { role: string; jobs: number }[];
  layers: CompareLayer[];
};
export function getCompanyLayers(
  companies: string[],
  gate?: { own_min: number; city_min: number },
) {
  const suffix = gate
    ? `&own_min=${gate.own_min}&city_min=${gate.city_min}`
    : "";
  return api<{ companies: (CompareLayers & { company: string })[] }>(
    `/reliability/compare?companies=${encodeURIComponent(companies.join("|"))}${suffix}`,
  );
}
// 岗位收藏与反查：PATCH 支持部分字段（starred 显式 false = 取消收藏）；批量反查 ids 与完整JD补采共用一条任务管道。
// 跟进信息（2026-11-18）：pipeline_note '' 清空、pipeline_due 'YYYY-MM-DD' 或 '' 清空，均不影响管线状态。
export type PatchJobsResult = {
  updated: number;
  // auto_analysis_started（批次 2 D2）：本次标星触发后台评估 run 的数量（开关关闭时恒 0）。
  auto_analysis_started?: number;
  // 标星即补齐求职参考（批次 4 D）：auto_research_started = 本次在后台起跑的公司数；
  // research_tasks = 这些补齐任务的清单（随响应返回，参考面板据此跟进度，不用再去采集记录里翻）。
  auto_research_started?: number;
  research_tasks?: Task[];
};
export function patchJobs(
  ids: string[],
  patch: {
    starred?: boolean;
    location?: string;
    salary?: string;
    tags?: string[];
    pipeline_status?:
      "interested" | "applied" | "interviewing" | "offer" | "archived" | "";
    pipeline_note?: string;
    pipeline_due?: string;
    pipeline_track?: "main" | "shift" | "";
    // 待决策结论（2026-12-12 批次 7B）：'不投' / '稍后'（decide_days 天后回队列，缺省 7 天）；'' 撤销。
    decide?: "no" | "later" | "";
    decide_days?: number;
  },
) {
  return api<PatchJobsResult>("/jobs", {
    method: "PATCH",
    body: JSON.stringify({ ids, ...patch }),
  });
}
// 待决策队列（2026-12-12 批次 7B）：今日概览里独立加载的一块，不并进 /dashboard——粗排要逐条过
// 几百个岗位的正文，不该拖慢今日页其余部分的首屏。口径、排序与三理由都在后端 decide_queue 一处。
// brief 的每一句只陈述核对过的事实；匹配点可以为空（「没命中」不等于「不合适」，照样列出）。
export type DecideBrief = {
  score: number;
  matches: string[];
  blockers: string[]; // 与偏好的硬冲突：只用来沉底，不用来滤掉
  cautions: string[];
};
export type DecideItem = Pick<
  Job,
  | "id"
  | "title"
  | "company"
  | "location"
  | "salary"
  | "url"
  | "source"
  | "updated_at"
  | "reliability_score"
  | "rule_terms_hit"
  | "rule_terms_total"
> & { brief: DecideBrief };
export type DecideQueue = {
  items: DecideItem[];
  total: number; // 当前来源口径下的待决策总数
  counts: Record<string, number>; // 各来源的待决策数（不受来源筛选影响，来源切换按钮显示用）
  sources: string[];
  snooze_days: number;
  preference_count: number;
  resume_saved: boolean;
  ranked_with_hits: number; // 粗排分大于 0 的条数：偏好/简历没配时为 0，界面据此说实话
};
export function getDecideQueue(
  params: { sources?: string; limit?: number; offset?: number } = {},
) {
  const query = new URLSearchParams();
  if (params.sources) query.set("sources", params.sources);
  if (params.limit) query.set("limit", String(params.limit));
  if (params.offset) query.set("offset", String(params.offset));
  const text = query.toString();
  return api<DecideQueue>(`/jobs/decide${text ? `?${text}` : ""}`);
}
export function startDetailBatch(ids?: string[]) {
  return post<{ task: Task }>("/browser/details", ids ? { ids } : {});
}
// ---- 岗位去重（2026-11-19）：同公司+标题归一匹配置信候选，人工确认标记主次，统计不再双算 ----
export type DedupJobSummary = {
  id: string;
  title: string;
  company: string;
  location: string;
  salary: string;
  source: string;
  updated_at: string;
  starred?: boolean;
  pipeline_status?: string;
};
export type DedupCandidate = {
  company: string;
  match: "exact" | "contains";
  a: DedupJobSummary;
  b: DedupJobSummary;
};
// 同名组（2026-12-11 批次 6）：同公司 + 标题归一相等（去空格、去括号装饰）的岗位整组返回，
// 新的在前。后端不再受「互相包含」候选对的 50 对上限挤占；旧后端没有这个字段时前端按候选对本地成组。
export type DedupExactGroup = {
  company: string;
  title: string;
  members: DedupJobSummary[];
};
export type DedupGroup = {
  primary: DedupJobSummary;
  duplicates: DedupJobSummary[];
};
export type DedupScan = {
  candidates: DedupCandidate[];
  exact_groups?: DedupExactGroup[];
  truncated: boolean;
  groups: DedupGroup[];
  promoted?: number;
};
export function getDuplicateScan() {
  return api<DedupScan>("/jobs/duplicates/scan");
}
export function markDuplicates(primaryId: string, duplicateIds: string[]) {
  return post<{
    primary: { id: string; title: string };
    marked: number;
    carried: Record<string, boolean>;
  }>("/jobs/duplicates/mark", {
    primary_id: primaryId,
    duplicate_ids: duplicateIds,
  });
}
export function releaseDuplicates(ids: string[]) {
  return post<{ released: number }>("/jobs/duplicates/release", { ids });
}
// ---- 回收站（2026-12-06 批次 3 G3）：四类内容资产软删 30 天后悔期 ----
export type RecycleItem = {
  kind:
    | "interview_session"
    | "interview_transcript"
    | "interview_experience"
    | "profile_entry";
  id: string;
  title: string;
  deleted_at: string;
};
export function listRecycleBin() {
  return api<{
    items: RecycleItem[];
    kinds: RecycleItem["kind"][];
    retention_days: number;
  }>("/recycle-bin");
}
export function restoreRecycleItem(kind: RecycleItem["kind"], id: string) {
  return post<{ ok: boolean }>(
    `/recycle-bin/${encodeURIComponent(kind)}/${encodeURIComponent(id)}/restore`,
  );
}
export function purgeRecycleItem(kind: RecycleItem["kind"], id: string) {
  return post<{ ok: boolean }>(
    `/recycle-bin/${encodeURIComponent(kind)}/${encodeURIComponent(id)}/purge`,
  );
}
export function purgeExpiredRecycle() {
  return post<{ purged: number }>("/recycle-bin/purge-expired");
}

// ---- 数据备份（2026-11-18）：SQLite 在线快照 zip 存 .data/backups；恢复先自动落「恢复前」安全备份 ----
export type BackupInfo = {
  id: string;
  name: string;
  size: number;
  created_at: string;
  pre_restore: boolean;
};
export type BackupStatus = {
  backups: BackupInfo[];
  last_backup_at: string | null;
  days_since: number | null;
  retention: number;
};
export function getBackupStatus() {
  return api<BackupStatus>("/backup");
}
export function createBackup() {
  return post<{ backup: BackupInfo }>("/backup", {});
}
export function deleteBackup(id: string) {
  return api<{ ok: boolean }>(`/backup/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
export function downloadBackup(info: BackupInfo) {
  return download(`/backup/${encodeURIComponent(info.id)}/download`, info.name);
}
export function restoreBackup(file: File) {
  return upload<{
    restored: boolean;
    safety_backup: string;
    jobs: number;
    evidence: number;
  }>("/backup/restore", file);
}
// ---- 今日概览（2026-11-18）：打开工作区的第一屏，全部只读本库 ----
export type DashboardDue = {
  id: string;
  title: string;
  company: string;
  status: string;
  due: string;
  overdue: boolean;
  note: string;
  changed_at: string;
};
export type DashboardNewJob = {
  id: string;
  title: string;
  company: string;
  source: string;
  salary: string;
  location: string;
  starred: boolean;
  first_seen_at: string;
};
// 本周节奏（2026-11-22 P1）：按 ISO 周聚合事件流与新收藏，末两周环比在前端算。
export type PipelineWeeklyWeek = {
  week_start: string;
  applied: number;
  interviewing: number;
  offer: number;
  archived: number;
  new_favorites: number;
};
export type PipelineWeekly = { weeks: PipelineWeeklyWeek[] };
// Offer 对比（2026-11-22 P1）：Offer 状态岗位并排；基线差值只对城市+角色可比的岗位有值。
export type OfferComparison = {
  id: string;
  title: string;
  company: string;
  location: string;
  salary: string;
  source: string;
  starred_at: string;
  salary_monthly_min: number | null;
  salary_monthly_max: number | null;
  reliability_score: number | null;
  reliability_band: string | null;
  baseline_median: number | null;
  baseline_note: string;
  baseline_delta: number | null;
};
// 晨间简报（2026-11-23）：近 24 小时增量计数（UTC 戳口径），全量不截断；moves 为 to_status → 条数。
export type DashboardBriefing = {
  since: string;
  new_jobs: number;
  new_favorites: number;
  moves: Record<string, number>;
  collect_attention: number;
  last_move_at: string | null;
  days_since_last_move: number | null;
};
export type Dashboard = {
  date: string;
  counts: {
    jobs: number;
    // 公司证据（2026-12-06 口径）：只数外部材料，不含岗位快照与本机派生记录。
    evidence: number;
    // 本机派生记录（local_computation）条数，供悬停说明「为什么这个数比资料库小」。
    evidence_derived: number;
    companies: number;
    favorites: number;
    tracked: number;
  };
  pipeline: PipelineReview;
  due: DashboardDue[];
  weekly?: PipelineWeekly;
  briefing?: DashboardBriefing;
  prescriptions?: Prescriptions;
  prep_plan?: PrepBrief | null;
  new_jobs: DashboardNewJob[];
  backup: BackupStatus;
  recent_tasks: Task[];
  model_configured: boolean;
};
export function getDashboard() {
  return api<Dashboard>("/dashboard");
}
// ---- Boss 捕获篮导入（docs/design/boss-import.md）：当前页捕获 + 链接粘贴 → 篮子 → 确认入库 ----
export type BossTab = { id: string; url: string; title: string };
// 篮子条目：in_library 表示库里已有同一条岗位（source=boss + encryptJobId 幂等归并）。
export type BasketItem = {
  external_id: string;
  title: string;
  company: string;
  location: string;
  salary: string;
  url: string;
  tags: string[];
  imported_via:
    "link" | "current_page" | "favorite" | "browse" | "script" | "applied";
  captured_at: string;
  in_library: boolean;
  // 投递记录通道专用：Boss 记录的投递时刻（ISO；DOM 兜底没取到时为空串）。入库时据此回填「已投递」。
  applied_at?: string;
};
export function listBossImportTabs() {
  return api<{ status: string; tabs: BossTab[]; message: string }>(
    "/import/boss/tabs",
  );
}
export function captureBossPage(tabId: string) {
  return post<{
    status: string;
    added: number;
    updated?: number;
    message: string;
  }>("/import/boss/page", { tab_id: tabId });
}
export function parseImportLinks(text: string) {
  return post<{ added: number; updated: number; message: string }>(
    "/import/links",
    { text },
  );
}
export function getImportBasket() {
  return api<{ items: BasketItem[]; total: number }>("/import/basket");
}
export function clearImportBasket() {
  return post<{ cleared: number }>("/import/basket/clear", {});
}
export function confirmImport(ids: string[] | null, autoStar: boolean) {
  return post<{
    status: string;
    imported: number;
    message: string;
    jobs: Job[];
  }>("/import/confirm", { ...(ids ? { ids } : {}), auto_star: autoStar });
}
// P1：一键收藏导入（后台任务，轮询 /tasks/{id}）；逛即采集开关；公司快查联动「在 Boss 打开」。
export function getTask(id: string) {
  return api<{ task: Task }>(`/tasks/${encodeURIComponent(id)}`);
}
// 任务轮询预算（2026-12-11 易用性批次 2）：浏览器作业现在先排队再执行（批量时最多排两小时），
// 「按次数封顶」的轮询不能把排队时间算进去——任务只是正常排队，界面却报「等待超时」是误报。
// 每轮把最近拿到的任务交给 budget.tick(task)：排队中（running 且带 queue_position）的那一轮
// 不计次，只受总上限约束（后端挂掉、任务永远停在排队态时的兜底）。全站轮询任务的循环一律
// 用它，不要再手写次数上限（tests/test_frontend_style.py 有守卫）。
export const TASK_POLL_HARD_CAP_MS = 3 * 60 * 60 * 1000;
const QUEUED_POLL_MS = 5000;
export function isQueuedTask(
  task: Pick<Task, "status"> & Partial<Task> | null | undefined,
): boolean {
  return !!task && task.status === "running" && typeof task.queue_position === "number";
}
export function taskPollBudget(rounds: number) {
  let used = 0;
  const startedAt = Date.now();
  return {
    // 还要不要再轮询一轮；task 传最近一次拿到的任务（还没有就传 null）。
    tick(task: Task | null | undefined): boolean {
      if (Date.now() - startedAt >= TASK_POLL_HARD_CAP_MS) return false;
      if (!isQueuedTask(task)) used += 1;
      return used <= rounds;
    },
    // 下一轮等多久：排队中位次变化慢，放慢到 5 秒一次（批量时几百个轮询器同时放慢）。
    delay(task: Task | null | undefined, baseMs: number): number {
      return isQueuedTask(task) ? Math.max(baseMs, QUEUED_POLL_MS) : baseMs;
    },
  };
}
// 项目浏览器队列（2026-12-11 易用性批次 2）：浏览器是串行共享资源，作业先排队再执行。
// 顶栏芯片轮询它让排队可见、可取消（后端访问日志已滤掉这个自身轮询）。
export type BrowserQueueItem = {
  label: string;
  // 没有任务记录的作业（启动浏览器、逛即采集的监听回合）task_id 为空串，界面不提供取消。
  task_id: string;
  priority: boolean;
  position: number;
  seconds: number;
};
export type BrowserQueueSnapshot = {
  active: { label: string; task_id: string; seconds: number } | null;
  waiting: BrowserQueueItem[];
  // 持有者超过阈值未结束（疑似卡死）：只提示，不抢占。
  stuck: boolean;
};
export function getBrowserQueue() {
  return api<BrowserQueueSnapshot>("/browser/queue");
}
export function cancelBrowserQueue(taskId: string) {
  return post<{ task_id: string; cancelled: boolean }>(
    `/browser/queue/${encodeURIComponent(taskId)}/cancel`,
    {},
  );
}
export function startFavoritesImport() {
  return post<{ task: Task }>("/import/boss/favorites", {});
}
// 投递记录同步（2026-11-23）：读 Boss「已投递」列表——库里已有的岗位回填「已投递」（Boss 记录的投递时刻），
// 不在库的进捕获篮；同样是后台任务，轮询 /tasks/{id}。
export function startAppliedImport() {
  return post<{ task: Task }>("/import/boss/applied", {});
}
// 投递记录定时同步（2026-11-24）：设置中心的开关 + 周期 + 时间点；下次 / 上次同步由后端按本机时间算好。
export type AppliedSyncPeriod = {
  value: string;
  label: string;
  hourly: boolean;
};
export type AppliedSyncSchedule = {
  enabled: boolean;
  period: string;
  time: string;
  periods: AppliedSyncPeriod[];
  next_run_at: string | null;
  overdue: boolean;
  running: boolean;
  last: { at: string; status: string; message: string } | null;
};
export function getAppliedSyncSchedule() {
  return api<AppliedSyncSchedule>("/settings/applied-sync");
}
export function saveAppliedSyncSchedule(settings: {
  enabled: boolean;
  period: string;
  time: string;
}) {
  return api<AppliedSyncSchedule>("/settings/applied-sync", {
    method: "PUT",
    body: JSON.stringify(settings),
  });
}
export type BrowseCaptureStatus = {
  status: string;
  running: boolean;
  captured: number;
  message: string;
};
export function getBrowseStatus() {
  return api<BrowseCaptureStatus>("/import/boss/browse");
}
export function startBrowseCapture() {
  return post<BrowseCaptureStatus>("/import/boss/browse/start", {});
}
export function stopBrowseCapture() {
  return post<BrowseCaptureStatus>("/import/boss/browse/stop", {});
}
export function openBossSearch(company: string) {
  return post<{ status: string; message: string }>("/import/boss/open", {
    company,
  });
}
// 主体归并：规则分层只出建议（自动合并数为 0，2026-12-11 批次 6）；一键全收 / 逐对确认 / 手动合并 /
// 拆分是最终事实源。合并即别名并集，jobs/evidence 的原始名不动，读路径按「名称+别名」集合聚数据。
export type MergeEntity = {
  id: string;
  name: string;
  credit_code: string;
  aliases: string[];
  jobs_count: number;
};
export type MergeProposal = {
  id: string;
  company_a: string;
  company_b: string;
  reason: string;
  status: "pending" | "accepted" | "dismissed";
  created_at: string;
  resolved_at: string;
  // 当前档位（后端按现状现判，2026-12-11 批次 6）：confident=规则确信（可一键全收）；
  // review=需要你判断；""=判不出来（一方已不在等），面板归到「需要你判断」兜底。
  tier?: "confident" | "review" | "";
  rule?: string; // same-name / alias / code / suffix / bracket / city-form / prefix / contain
  note?: string; // 一句话依据（界面直接显示）
  primary?: "a" | "b"; // auto 方向下谁做主名：已绑信用代码的一方优先，否则岗位多者
};
export type MergeOverview = {
  entities: MergeEntity[];
  proposals: MergeProposal[];
};
export function getMergeOverview() {
  return api<MergeOverview>("/companies/merge/overview");
}
export function startMergeScan() {
  return post<{ task: Task }>("/companies/merge/scan", {});
}
export function mergeCompanies(company_a: string, company_b: string) {
  return post<{ company: MergeEntity } & MergeOverview>("/companies/merge", {
    company_a,
    company_b,
    primary: "a",
  });
}
export function acceptMergeProposal(id: string, primary: "a" | "b" | "auto") {
  return post<{ company: MergeEntity } & MergeOverview>(
    `/companies/merge/proposals/${encodeURIComponent(id)}/accept`,
    { primary },
  );
}
export function dismissMergeProposal(id: string) {
  return post<{ proposals: MergeProposal[] }>(
    `/companies/merge/proposals/${encodeURIComponent(id)}/dismiss`,
    {},
  );
}
// 一键全收（2026-12-11 批次 6）：只合并当前「规则确信」层的待审建议。单对失败不中断其余。
export function acceptConfidentProposals() {
  return post<
    MergeOverview & {
      merged: { primary: string; a: string; b: string }[];
      failed: { a: string; b: string; error: string }[];
    }
  >("/companies/merge/accept-confident", {});
}
export function splitCompanyAlias(companyId: string, alias: string) {
  return post<{ company: MergeEntity } & MergeOverview>(
    `/companies/${encodeURIComponent(companyId)}/split`,
    { alias },
  );
}
export function getReliabilityHistory(company: string) {
  return api<{ history: ReliabilityHistory | null }>(
    `/companies/${encodeURIComponent(company)}/reliability/history`,
  );
}
export function computeReliability(company: string) {
  return post<ReliabilityReport>(
    `/companies/${encodeURIComponent(company)}/reliability`,
    { credit_code: "" },
  );
}
// 多平台公司检索：公告+企查查/天眼查+岗位渠道逐渠道后台串行跑，返回各渠道任务由调用方轮询；
// limit 控制岗位渠道的采集上限，横评补数据传更大值（默认 10 与岗位详情页「多平台检索」一致）。
// channels（2026-12-10）：不传 = 默认全渠道（一键完备/横评不变）；传列表 = 只跑所选
// （资料库把巨潮/快查/岗位渠道做成勾选，空列表 = 纯信号模式）。
export function startCompanyResearch(
  company: string,
  limit = 10,
  signalSources?: string[],
  channels?: string[],
) {
  return post<{ tasks: Task[] }>("/company-research", {
    company,
    limit,
    ...(signalSources ? { signal_sources: signalSources } : {}),
    ...(channels ? { channels } : {}),
  });
}
export function collectCompanySignals(
  company: string,
  source: string,
): Promise<QueuedSignalAction> {
  return post<QueuedSignalAction>(
    `/companies/${encodeURIComponent(company)}/signals/collect`,
    { source },
  );
}
// 主体确认（2026-12-04）：把用户从候选中选定的统一社会信用代码绑定到规范化名实体。
// 绑定后实体进入 confirmed 态，信号采集按码选卡、归并扫描按码互斥，同名不同城的公司从此分家。
export type CompanyIdentity = {
  entity: { id: string; name: string; credit_code: string; aliases: string[] };
  state: "confirmed" | "unconfirmed";
  message: string;
};
export function confirmCompanyIdentity(
  company: string,
  creditCode: string,
  searchKeyword = "",
) {
  return post<CompanyIdentity>(
    `/companies/${encodeURIComponent(company)}/identity`,
    { credit_code: creditCode, search_keyword: searchKeyword },
  );
}
export function readCompanyIdentity(company: string) {
  return api<CompanyIdentity | null>(
    `/companies/${encodeURIComponent(company)}/identity`,
  );
}
export function extractCompanySignals(
  company: string,
  limit = 12,
): Promise<QueuedSignalAction> {
  return post<QueuedSignalAction>(
    `/companies/${encodeURIComponent(company)}/signals/extract`,
    { limit },
  );
}
// 等后台任务到终态（2026-12-11 D3）：单来源采集 / 抽取改成了「立即返回任务、后台执行」，
// 界面轮询任务记录即可拿到真实的 status 与 message。500ms 起步、封顶 2s；约 10 分钟（300 轮）
// 按最后一次拿到的任务原样返回（浏览器 / 模型来源有自己的超时，任务一定会被后端收尾，这里
// 只是兜底）。排队等浏览器的轮次不计入这 300 轮（taskPollBudget）。
export async function settleTask(taskId: string): Promise<Task> {
  let current: Task | null = null;
  const budget = taskPollBudget(300);
  for (let delay = 500; budget.tick(current); delay = Math.min(delay * 1.5, 2000)) {
    try {
      current = (await getTask(taskId)).task;
    } catch {
      // 任务记录瞬间读不到（库正忙）：按未就绪处理，继续等到期限。
    }
    if (current && current.status !== "running") return current;
    await new Promise((resolve) =>
      setTimeout(resolve, budget.delay(current, delay)),
    );
  }
  return (
    current ?? {
      id: taskId,
      source: "",
      query: "",
      status: "failed",
      message: "任务记录暂时读取不到，请到任务列表查看结果",
      created_at: new Date().toISOString(),
      count: 0,
    }
  );
}
export function listSignalSources() {
  return api<{ sources: Record<string, SignalSource> }>("/reliability/sources");
}
export function saveSignalSource(id: string, body: SignalSourceDraft) {
  return api<SignalSource>(`/reliability/sources/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}
// 来源健康度（数据与采集 → 来源健康）：后端按最近 100 次任务聚合，不产出诊断结论。
export type SourceHealth = {
  source: string;
  total: number;
  ok: number;
  attention: number;
  failed: number;
  last_run_at: string;
  last_ok_at: string;
  last_status: string;
  last_message: string;
};
export function getSourceHealth() {
  return api<{ window: string; sources: SourceHealth[] }>("/sources/health");
}
// 运行日志页：后端进程内环形缓冲（最多 2000 条），服务重启清空、不落盘；对 /api/logs 自身的轮询访问行已被后端滤掉。
// source：'app'=业务日志（默认，滤掉请求噪声），'access'=请求日志（uvicorn 访问行 + httpx 出站请求行），''=全部。
export type LogEntry = {
  seq: number;
  ts: string;
  level: string;
  logger: string;
  source: string;
  message: string;
};
export type LogPage = { entries: LogEntry[]; latest: number };
export function getLogs(after = 0, limit = 1000, source = "app") {
  return api<LogPage>(
    `/logs?after=${after}&limit=${limit}${source ? `&source=${source}` : ""}`,
  );
}
// 工资基线（数据与采集 → 数据源）：人社局指导价位手动导入，pay 维度同城对照的兜底。
export type WageBaseline = {
  id: string;
  city: string;
  role: string;
  education: string;
  year: string;
  monthly_median: number;
  note: string;
  created_at: string;
};
export function listWageBaselines() {
  return api<{ baselines: WageBaseline[] }>("/wage-baselines");
}
export function importWageBaselines(csv: string) {
  return post<{ saved: number; errors: string[] }>("/wage-baselines/import", {
    csv,
  });
}
export function deleteWageBaseline(id: string) {
  return api<{ deleted: string }>(`/wage-baselines/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

export function listConversations(scope: ChatScope = { kind: "global" }) {
  const params = new URLSearchParams({ scope: scope.kind });
  if (scope.kind === "company") params.set("company", scope.company);
  if (scope.kind === "job") params.set("job_id", scope.jobId);
  return api<{ conversations: ConversationSummary[] }>(
    `/conversations?${params}`,
  );
}
export function getConversation(id: string) {
  return api<ConversationDetail>(`/conversations/${encodeURIComponent(id)}`);
}
// 下一轮首轮输入的上下文用量：服务端按与发起对话同一份组装计量（系统提示＋工具声明＋最新摘要＋最近6条），
// 不含正在输入的问题；chars_per_token 是校准过的字符折算比率，前端只负责把输入框草稿折算后加上。
export type ContextUsage = {
  system_characters: number;
  tools: number;
  tools_characters: number;
  checkpoint_characters: number;
  history_messages: number;
  history_characters: number;
  fixed_tokens: number;
  base_tokens: number;
  chars_per_token: number;
  budget_characters: number;
  context_tokens: number | null;
};
export function getContextUsage(
  scope: ChatScope,
  conversationId?: string | null,
  permissionMode?: string,
) {
  const params = new URLSearchParams({ scope: scope.kind });
  if (scope.kind === "company") params.set("company", scope.company);
  if (scope.kind === "job") params.set("job_id", scope.jobId);
  if (conversationId) params.set("conversation_id", conversationId);
  if (permissionMode) params.set("permission_mode", permissionMode);
  return api<ContextUsage>(`/chat/context-usage?${params}`);
}
// ── 光学组件的线格式（上下文试管 / 推理滑块）────────────────────────────────────
// 配额口径见后端 usage_ledger.py：窗口自各渠道首条调用起算、到期整窗重置，
// 只统计本实例发出的调用（不接上游配额接口）。
export type QuotaUnit = "requests" | "tokens";
// 渠道上用户自填的配额上限；null = 该窗口不设上限。
export type ChannelQuota = {
  unit: QuotaUnit;
  five_hour: number | null;
  weekly: number | null;
};
export type QuotaWindow = {
  limit: number;
  unit: QuotaUnit;
  used: number;
  remaining: number;
  // 剩余占比 0~1。
  fraction: number;
  requests: number;
  // 没回传 token 用量的请求数（流式异常中断等），不计入 token 口径。
  unmeasured: number;
  status: "idle" | "ok" | "tight" | "exhausted";
  start: string | null;
  reset_at: string | null;
  reset_in: number | null;
  // 照当前节奏外推的耗尽时刻，仅 tight 给出。
  exhaust_at: string | null;
  // 实际速率与匀速用完的比值。
  pace: number | null;
};
export type QuotaChannel = {
  channel_id: string;
  name: string;
  unit: QuotaUnit;
  five_hour: QuotaWindow | null;
  weekly: QuotaWindow | null;
};
export type QuotaSnapshot = {
  server_time: string;
  windows: { five_hour: number; weekly: number };
  channels: QuotaChannel[];
};
export type ReasoningLevel = { key: string; label: string };
export type ReasoningOptions = {
  // 本次实际所用渠道（会话覆盖 → 全局绑定），配额浮窗据此标出「当前渠道」。
  channel_id: string;
  // 本次实际所用模型：滑块据名字决定画星辰轨道还是 Orchestrator 切工水晶。
  model: string;
  levels: ReasoningLevel[];
  default_level: string;
  level: string;
};
export function getUsageQuota() {
  return api<QuotaSnapshot>("/usage/quota");
}
// ── 模型响应观测（设置 → 模型设置 → 响应速度，2026-12-11 批次 5）──────────────────
// 口径见后端 usage_ledger.py 的 latency_snapshot：只统计本实例发出的调用。
// 正文首字 = 请求发出到第一段可见正文；整轮耗时与出字速度只取正常收尾的调用（停止 / 断流的
// 时长是半截）；被上游拒收的尝试不计配额，但计入调用数与失败原因——用户照样等了。
export type LatencyStats = {
  calls: number;
  ok: number;
  stopped: number;
  failed: number;
  rejected: number;
  // 有正文首字样本的调用数（流式才有）。
  first_text_n: number;
  first_text_p50: number | null;
  first_text_p90: number | null;
  // 首 token（含推理）的中位：与正文首字之差就是「推理先行」的等待。
  first_token_p50: number | null;
  duration_p50: number | null;
  duration_p90: number | null;
  // 出字速度（token/秒）只对输出够长的正常调用有意义；p10 是慢滴那头的尾巴，熔断阈值看它。
  speed_n: number;
  speed_p50: number | null;
  speed_p10: number | null;
  // 推理在输出里的占比；basis 说明是按渠道回传的推理 token 算的还是按流式字数估的。
  reasoning_share: number | null;
  reasoning_basis: "tokens" | "chars" | null;
};
export type LatencyLevel = LatencyStats & { level: string; label: string };
export type LatencyFeature = LatencyStats & {
  purpose: string;
  // 「模块.函数」：直接调用传输层的那一帧。
  feature: string;
  label: string;
  models: string[];
  levels: LatencyLevel[];
};
export type LatencySlowCall = {
  at: string;
  feature: string;
  label: string;
  model: string;
  level: string;
  status: string;
  error: string;
  // 等了多久才见到东西：流式是正文首字，非流式是整轮。
  wait_ms: number;
  first_token_ms: number | null;
  first_text_ms: number | null;
  duration_ms: number | null;
  completion_tokens: number | null;
  reasoning_tokens: number | null;
  output_chars: number | null;
};
export type LatencySnapshot = LatencyStats & {
  hours: number;
  since: string;
  server_time: string;
  // 上游受理过的调用数（不含拒收）。
  counted: number;
  statuses: { status: string; label: string; count: number }[];
  failure_reasons: { status: string; error: string; count: number }[];
  features: LatencyFeature[];
  slowest: LatencySlowCall[];
};
export function getUsageLatency(hours: number) {
  return api<LatencySnapshot>(`/usage/latency?hours=${hours}`);
}
// 会话推理滑块的选项包：按与发起对话同一套解析（会话渠道覆盖 → 全局绑定）给出档位表。
// 渠道表单的推理档位预设：单一来源在后端 reasoning.py，前端不硬拷贝。
export type ReasoningPreset = {
  name: string;
  hint: string;
  levels: Record<string, Record<string, unknown>>;
};
export function getReasoningPresets() {
  return api<Record<string, ReasoningPreset>>("/chat/reasoning-presets");
}
export function getReasoningOptions(params: {
  conversationId?: string | null;
  model?: string | null;
  llmChannel?: string | null;
}) {
  const query = new URLSearchParams();
  if (params.conversationId) query.set("conversation_id", params.conversationId);
  if (params.model) query.set("model", params.model);
  if (params.llmChannel) query.set("llm_channel", params.llmChannel);
  const text = query.toString();
  return api<ReasoningOptions>(`/chat/reasoning-options${text ? `?${text}` : ""}`);
}
export function proposeScopeExpansion(
  id: string,
  target: "company" | "global",
) {
  return post<ScopeExpansion>(
    `/conversations/${encodeURIComponent(id)}/scope-expansions`,
    { target },
  );
}
export function acceptScopeExpansion(id: string, actionId: string) {
  return post<ScopeExpansionResult>(
    `/conversations/${encodeURIComponent(id)}/scope-expansions/${encodeURIComponent(actionId)}/accept`,
  );
}
export function patchConversation(
  id: string,
  body: {
    title?: string;
    mode?: ChatMode;
    model?: string;
    llm_channel?: string;
    permission_mode?: PermissionMode;
    reasoning_level?: string;
  },
) {
  return api<ConversationSummary>(`/conversations/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}
export function deleteConversation(id: string) {
  return api<{ ok: boolean }>(`/conversations/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
export function deleteConversationMessage(
  conversationId: string,
  messageId: string,
) {
  return api<{ ok: boolean }>(
    `/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}`,
    { method: "DELETE" },
  );
}
export function startChatRun(body: {
  message: string;
  conversation_id?: string;
  agent_mode?: ChatMode;
  model?: string;
  llm_channel?: string;
  permission_mode?: PermissionMode;
  reasoning_level?: string;
  edit_message_id?: string;
  // 会话来源（批次 3 会话任务归组）：'task'=任务入口创建；仅首轮创建会话时后端落库。
  origin?: string;
  company?: string;
  job_id?: string;
}) {
  return post<ChatRunStart>("/chat/runs", body);
}
export function cancelChatRun(runId: string) {
  return post<ChatRunStatus>(`/chat/runs/${encodeURIComponent(runId)}/cancel`);
}
export function approveChatRun(
  runId: string,
  approved: boolean,
  approvalId: string,
  grant = false,
) {
  return post<ChatRunStatus>(
    `/chat/runs/${encodeURIComponent(runId)}/approval`,
    { approved, approval_id: approvalId, grant },
  );
}
export function getModelSettings() {
  return api<Record<"llm" | "embedding", ModelProvider>>("/settings/models");
}
export function getSystemSettings() {
  return api<SystemSettings>("/settings/system");
}
export function saveSystemSettings(settings: SystemSettings) {
  return api<SystemSettings>("/settings/system", {
    method: "PUT",
    body: JSON.stringify(settings),
  });
}
export function getChannels() {
  return api<{
    channels: Channel[];
    model_metadata: Record<string, ModelMetadata>;
  }>("/settings/channels");
}
export function listLlmChannels() {
  return api<{ channels: LlmChannel[] }>("/settings/llm-channels");
}

// 模型选项模块级缓存（2026-12-08 去等待）：每个 ChatWorkspace 挂载都发这 3 个请求，
// 换岗、切页、开关设置页都会反复重拉。Promise 级缓存 + 写路径失效——下面所有改
// 渠道/绑定的封装成功后调 invalidateModelOptions()；读取失败不缓存，下次挂载重试。
let modelOptionsCache: Promise<
  [
    Awaited<ReturnType<typeof getChannels>>,
    Awaited<ReturnType<typeof getModelSettings>>,
    Awaited<ReturnType<typeof listLlmChannels>>,
  ]
> | null = null;

export function loadModelOptions() {
  modelOptionsCache ??= Promise.all([
    getChannels(),
    getModelSettings(),
    listLlmChannels(),
  ]).catch((err) => {
    modelOptionsCache = null;
    throw err;
  });
  return modelOptionsCache;
}

function invalidateModelOptions() {
  modelOptionsCache = null;
}

export function saveLlmChannel(draft: LlmChannelDraft) {
  return post<{ channel: LlmChannel; channels: LlmChannel[] }>(
    "/settings/llm-channels",
    draft,
  ).then((value) => {
    invalidateModelOptions();
    return value;
  });
}
export function deleteLlmChannel(id: string) {
  return api<{
    ok: boolean;
    channels: LlmChannel[];
    bindings: BindingsPayload;
  }>(`/settings/llm-channels/${encodeURIComponent(id)}`, {
    method: "DELETE",
  }).then((value) => {
    invalidateModelOptions();
    return value;
  });
}
export function activateLlmChannel(id: string) {
  return post<{
    settings: Record<"llm" | "embedding", ModelProvider>;
    bindings: BindingsPayload;
  }>(`/settings/llm-channels/${encodeURIComponent(id)}/activate`).then(
    (value) => {
      invalidateModelOptions();
      return value;
    },
  );
}
// 按功能当前生效配置实测：服务端从绑定取渠道/模型/密钥，密钥不下发前端。
export function testModelPurpose(purpose: ModelPurpose) {
  return post<{
    ok: boolean;
    dimensions: number | null;
    duration_ms: number;
    message: string;
    adjusted_max_output?: number | null;
  }>(`/settings/models/test-purpose/${purpose}`).then((value) => {
    // 实测可能回写渠道的输出上限（adjusted_max_output），成功后让缓存的渠道列表失效。
    invalidateModelOptions();
    return value;
  });
}
export type CompressResult = {
  compacted_count: number;
  summary_message_id: string;
  message_count: number;
};
export function startCompressRun(id: string) {
  return post<{ run_id: string; reused: boolean }>(
    `/conversations/${encodeURIComponent(id)}/compress/runs`,
  );
}
const COMPRESS_STREAM_EVENTS = ["start", "done", "error", "end"] as const;
export function openCompressStream(
  id: string,
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/conversations/${encodeURIComponent(id)}/compress/runs/${encodeURIComponent(runId)}/stream`,
    COMPRESS_STREAM_EVENTS,
    onEvent,
  );
}
// 功能级模型绑定：渠道是唯一事实源，绑定是指向渠道+模型的指针。
export type ModelPurpose = "agent" | "embedding" | "extraction" | "analysis";
export type ModelBinding = {
  kind: "channel" | "local" | "disabled" | "inherit";
  channel_id?: string;
  model?: string;
  local_model?: string;
};
export type BindingEntry = {
  binding: ModelBinding | null;
  inherited: boolean;
  channel_name?: string;
  channel_missing?: boolean;
  resolved: {
    configured: boolean;
    mode: string;
    model: string;
    context_tokens: number | null;
  };
};
export type BindingsPayload = Record<ModelPurpose, BindingEntry>;
export function getBindings() {
  return api<BindingsPayload>("/settings/bindings");
}
export function saveBinding(
  purpose: ModelPurpose,
  binding: ModelBinding | { kind: "inherit" },
) {
  return api<BindingsPayload>("/settings/bindings", {
    method: "PUT",
    body: JSON.stringify({ purpose, ...binding }),
  }).then((value) => {
    invalidateModelOptions();
    return value;
  });
}

// 全库回填（2026-12-09 决策队列 B2）：可靠度免费层 + 评估 LLM 慢层，进度走任务表。
export type BackfillKind = "reliability" | "analyze";
export function startReliabilityBackfill() {
  return post<{ task_id: string; kind: BackfillKind }>("/backfill/reliability");
}
export function startAnalyzeBackfill(limit = 0) {
  return post<{ task_id: string; kind: BackfillKind }>("/backfill/analyze", {
    limit,
  });
}
export function getBackfillStatus() {
  return api<{ kinds: BackfillKind[] }>("/backfill");
}
export function cancelBackfill(kind: BackfillKind) {
  return post<{ ok: boolean }>(`/backfill/${kind}/cancel`);
}

// SSE 订阅：URL + 事件名集合 → 每帧回调 (事件名, JSON 数据)；无法解析的帧静默跳过。
export function openStream(
  url: string,
  events: readonly string[],
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  const source = new EventSource(url);
  for (const name of events) {
    source.addEventListener(name, (event) => {
      try {
        onEvent(name, JSON.parse((event as MessageEvent).data));
      } catch {
        /* 跳过无法解析的帧 */
      }
    });
  }
  return source;
}

const STREAM_EVENTS = [
  "start",
  "resumed",
  "step",
  "delta",
  "reasoning_delta",
  "approval_required",
  "done",
  "error",
  "cancelled",
  "end",
] as const;
export function openRunStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/chat/runs/${encodeURIComponent(runId)}/stream`,
    STREAM_EVENTS,
    onEvent,
  );
}

// 评估适配流式运行：stage 阶段进展、group 已校验的映射条目、done 携带完整报告。
const ANALYZE_STREAM_EVENTS = [
  "start",
  "stage",
  "group",
  "done",
  "error",
  "cancelled",
  "end",
] as const;
export function openAnalyzeStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/analyze/runs/${encodeURIComponent(runId)}/stream`,
    ANALYZE_STREAM_EVENTS,
    onEvent,
  );
}
export function startAnalyzeRun(jobId: string) {
  return post<AnalyzeRunStart>("/analyze/runs", { job_id: jobId });
}
// 批量评估（批次 2 D2）：逐岗后台起 run，返回启动数与分项跳过计数（后端闸门）。
export function startAnalyzeBatch(jobIds: string[]) {
  return post<{
    started: number;
    skipped_has_report: number;
    skipped_no_jd: number;
    skipped_no_resume: number;
    skipped_cap: number;
  }>("/analyze/batch", { job_ids: jobIds });
}
export function cancelAnalyzeRun(runId: string) {
  return post<ChatRunStatus>(
    `/analyze/runs/${encodeURIComponent(runId)}/cancel`,
  );
}
export function getAnalyzeRun(runId: string) {
  return api<ChatRunStatus>(`/analyze/runs/${encodeURIComponent(runId)}`);
}
// 评估报告回读：历史摘要（新→旧）+ 最近一份完整报告；详情按 id 取任意一份。
export function listJobReports(jobId: string) {
  return api<JobReports>(`/jobs/${encodeURIComponent(jobId)}/reports`);
}
export function getJobReport(jobId: string, reportId: string) {
  return api<Analysis>(
    `/jobs/${encodeURIComponent(jobId)}/reports/${encodeURIComponent(reportId)}`,
  );
}

// ---- 请求层错误口径（2026-12-11 易用性批次 3）----
// 此前网络层失败原样抛 fetch 的英文（"Failed to fetch"），全站约 150 处
// `toast(err.message)` / `setError(err.message)` 把它直接端给用户；视图又多数
// `.catch(() => setX([]))`，后端没起来时页面显示成「还没有收藏」「知识库还是空的」。
// 这里在源头把错误归一成结构化 ApiError：message 一律是可读中文，kind 供视图区分
// 「后端连不上」与「业务报错」；可达性变化经 subscribeBackend 通知横幅与各视图。
export type ApiErrorKind = "network" | "timeout" | "http" | "protocol";
export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number;
  constructor(kind: ApiErrorKind, message: string, status = 0) {
    super(message);
    this.name = "ApiError";
    this.kind = kind;
    this.status = status;
  }
}
export const BACKEND_DOWN_MESSAGE =
  "连不上本地服务，请确认 JobScope 后端已启动后重试。";
/** 请求挂死时的兜底超时：只防「永不返回」，不参与正常的慢快判断。取值高于服务端
 *  自己的全部上限（模型非流式传输 600 秒、同步采集实测约 190 秒），正常的慢请求
 *  不会被它截断；个别接口可用 api() 第三个参数放宽，传 0 关闭。 */
export const API_TIMEOUT_MS = 10 * 60 * 1000;
// 浏览器原生异常的英文原样报错（请求层之外的来源：剪贴板 / 麦克风等设备权限、
// 定时器超时）。只按「XxxError: …」的固定形状整句翻译，不做子串猜测——后端透传的
// 上游报错里也可能有 permission denied 之类字样，不能被误译成权限问题。
const BROWSER_ERROR_MESSAGES: Record<string, string> = {
  NotAllowedError: "浏览器没有授予所需权限，请在地址栏的权限设置里允许后重试。",
  PermissionDeniedError:
    "浏览器没有授予所需权限，请在地址栏的权限设置里允许后重试。",
  NotFoundError: "没有找到可用的设备或文件，请检查是否已连接、是否还在后重试。",
  NotReadableError: "设备被其他程序占用或不可用，请关闭占用它的程序后重试。",
  SecurityError: "浏览器出于安全限制拒绝了这次操作。",
  TimeoutError: "操作超时，请稍后重试。",
  AbortError: "操作已取消。",
};
export function readableMessage(message: string): string {
  const text = message.trim();
  // 绕过请求层漏出来的网络原话（直接 fetch / 第三方代码抛的）
  if (/^(TypeError: )?(Failed to fetch|Load failed|Network request failed)$/.test(text))
    return BACKEND_DOWN_MESSAGE;
  const name = /^([A-Za-z]+Error)(?::|$)/.exec(text)?.[1];
  return (name && BROWSER_ERROR_MESSAGES[name]) || message;
}
/** 任意抛出值 → 给用户看的一行中文；非 Error 的抛出值用兜底文案，浏览器原生英文报错按固定形状翻译。 */
export function errorMessage(
  error: unknown,
  fallback = "操作没有完成，请稍后重试。",
): string {
  if (!(error instanceof Error) || !error.message.trim()) return fallback;
  return error instanceof ApiError ? error.message : readableMessage(error.message);
}
/** 后端连不上（网络断 / 超时 / 网关替答的非 JSON 响应）：视图据此显示错误态而不是空列表。
 *
 * 不按状态码判（2026-12-12 修，批次 3 引入的误报）：本应用由 uvicorn 直接提供、前面没有网关，
 * 502 / 503 都是后端自己抛的——上游模型失败、数据源暂不可用——带 JSON detail 的响应恰恰说明
 * 进程活着。此前把它们也算断连，任何一次上游失败都会弹「连不上本地服务」并改侧栏状态，
 * 最长挂到下一次探活（5 秒）。网关替答的 5xx 不是 JSON，readResponse 会归一成 network。 */
export function isBackendDownError(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    (error.kind === "network" || error.kind === "timeout")
  );
}

let backendDown = false;
const reachabilityListeners = new Set<(down: boolean) => void>();
export function backendReachable(): boolean {
  return !backendDown;
}
function markBackend(down: boolean) {
  if (down === backendDown) return;
  backendDown = down;
  reachabilityListeners.forEach((listener) => listener(down));
}
/** 订阅后端可达性变化；返回取消订阅函数。恢复（down=false）时视图据此自动重拉。 */
export function subscribeBackend(
  listener: (down: boolean) => void,
): () => void {
  reachabilityListeners.add(listener);
  return () => {
    reachabilityListeners.delete(listener);
  };
}
/** 主动探活（全局横幅的重试 / 自动恢复用）：绕开 api() 以免递归记状态。 */
export async function checkBackend(): Promise<boolean> {
  const budget = timeoutBudget(5000);
  let response: Response;
  try {
    response = await fetch("/api/health", {
      cache: "no-store",
      signal: budget.signal(),
    });
  } catch {
    markBackend(true);
    return false;
  }
  markBackend(!response.ok);
  return response.ok;
}

function timeoutBudget(ms: number) {
  const signal =
    ms > 0 &&
    typeof AbortSignal !== "undefined" &&
    "timeout" in AbortSignal
      ? AbortSignal.timeout(ms)
      : undefined;
  return {
    timedOut: () => signal?.aborted === true,
    // 调用方自带 signal 时合并；内核不支持合并则只保留调用方的（行为同改造前）。
    signal(caller?: AbortSignal | null): AbortSignal | undefined {
      if (!signal) return caller ?? undefined;
      if (!caller) return signal;
      return "any" in AbortSignal ? AbortSignal.any([caller, signal]) : caller;
    },
  };
}
// 成功读到后端给的响应 = 进程在这个端口上正常应答，记一笔「已恢复」。失败响应不在这里判：
// 可达性由 toApiError 按「响应是不是后端自己给的」定（见 isBackendDownError）——带 JSON 的
// 502 / 503 是后端自己抛的，不算断连；网关替答的非 JSON 响应在 readResponse 里归一成 network。
function noteResponded() {
  markBackend(false);
}
// 把 fetch / 读响应阶段的任意抛出值归一成 ApiError，并同步可达性。
// 调用方自己取消的（其 signal 已中止且不是超时）原样抛出，不冒充「后端连不上」。
function toApiError(
  error: unknown,
  budget: ReturnType<typeof timeoutBudget>,
  callerSignal?: AbortSignal | null,
): unknown {
  if (error instanceof ApiError) {
    markBackend(isBackendDownError(error));
    return error;
  }
  if (budget.timedOut()) {
    markBackend(true);
    return new ApiError(
      "timeout",
      "请求超时：后端长时间没有返回，可能正忙或已无响应，请稍后重试。",
    );
  }
  if (callerSignal?.aborted) return error;
  if (error instanceof Error && error.name === "AbortError") return error;
  markBackend(true);
  return new ApiError("network", BACKEND_DOWN_MESSAGE);
}
async function readResponse<T>(
  response: Response,
  budget: ReturnType<typeof timeoutBudget>,
): Promise<T> {
  let text: string;
  let data: Record<string, unknown>;
  try {
    text = await response.text();
    data = JSON.parse(text);
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw toApiError(error, budget);
    throw new ApiError(
      response.ok ? "protocol" : "network",
      response.ok
        ? "服务返回了无法读取的数据。"
        : "无法连接后端服务，请检查服务是否已启动。",
      response.status,
    );
  }
  if (!response.ok) {
    const detail = data.detail;
    const message =
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((item: { msg?: string }) => item.msg).join("；")
          : `请求失败（${response.status}）`;
    throw new ApiError("http", message, response.status);
  }
  return data as T;
}
export async function api<T>(
  path: string,
  options?: RequestInit,
  timeoutMs = API_TIMEOUT_MS,
): Promise<T> {
  const budget = timeoutBudget(timeoutMs);
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      ...options,
      signal: budget.signal(options?.signal),
      headers: { "Content-Type": "application/json", ...options?.headers },
    });
  } catch (error) {
    throw toApiError(error, budget, options?.signal);
  }
  try {
    const data = await readResponse<T>(response, budget);
    noteResponded();
    return data;
  } catch (error) {
    throw toApiError(error, budget, options?.signal);
  }
}
export async function download(path: string, filename: string): Promise<void> {
  const budget = timeoutBudget(API_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch(`/api${path}`, { signal: budget.signal() });
  } catch (error) {
    throw toApiError(error, budget);
  }
  if (!response.ok) {
    throw toApiError(
      new ApiError("http", "导出失败，请稍后重试。", response.status),
      budget,
    );
  }
  noteResponded();
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}
export async function upload<T>(path: string, file: Blob): Promise<T> {
  const budget = timeoutBudget(API_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      method: "POST",
      body: file,
      signal: budget.signal(),
      headers: { "Content-Type": "application/octet-stream" },
    });
  } catch (error) {
    throw toApiError(error, budget);
  }
  try {
    const data = await readResponse<T>(response, budget);
    noteResponded();
    return data;
  } catch (error) {
    throw toApiError(error, budget);
  }
}
export const post = <T>(path: string, body: unknown = {}) =>
  api<T>(path, { method: "POST", body: JSON.stringify(body) });
export function readable(value: unknown): string {
  if (value == null) return "暂无资料";
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(readable).join("；");
  if (typeof value === "object")
    return Object.entries(value)
      .map(([key, val]) => `${key}：${readable(val)}`)
      .join("\n");
  return String(value);
}
export function plain(text: string) {
  return (
    new DOMParser().parseFromString(text || "", "text/html").body.textContent ||
    ""
  );
}
export function date(value: string | null) {
  if (!value) return "时间未知";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime())
    ? value
    : parsed.toLocaleDateString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
}
// 相对天数（2026-11-19）：列表卡片扫描用「X 天前」，比绝对时间戳更快读出档案新旧；解析失败返回原文。
export function relativeDays(value: string | null | undefined, fallback = "") {
  if (!value) return fallback;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  const days = Math.floor((Date.now() - parsed.getTime()) / 86400000);
  if (days <= 0) return "今天";
  if (days === 1) return "昨天";
  return `${days} 天前`;
}
// 距今天数（2026-12-11）：给要把天数拼进句子的场景用。relativeDays 返回的是成句的「X 天前」，
// 再往句子里拼会得到「已 18 天前未变化」（今日页踩过）。解析失败返回 null，由调用方兜底。
export function daysSince(value: string | null | undefined) {
  if (!value) return null;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return null;
  return Math.floor((Date.now() - parsed.getTime()) / 86400000);
}
// 数据新鲜度（2026-11-17）：岗位/证据的采集时间超过阈值时，卡片给出「数据较旧」提示。
// 求职数据半衰期短：岗位 30 天、公司证据 90 天；只提示不拦截，时间解析失败不判旧。
export function isStale(value: string | null | undefined, days: number) {
  if (!value) return false;
  const parsed = new Date(value);
  return (
    !Number.isNaN(parsed.getTime()) &&
    Date.now() - parsed.getTime() > days * 86400000
  );
}
export function safeUrl(url: string) {
  try {
    const parsed = new URL(url);
    return ["http:", "https:"].includes(parsed.protocol)
      ? parsed.href
      : undefined;
  } catch {
    return undefined;
  }
}
// ---- 简历工坊：JD 定向优化、版本管理、模板预览与多格式导出 ----
export type ResumeTemplate = {
  id: string;
  name: string;
  description: string;
  body_pt?: number;
};
// 排版设置：空值/空串 = 跟随模板缺省；随版本落库，预览与导出共用。
export type ResumeTypography = {
  font: string;
  font_size: number | null;
  line_height: number | null;
  margin: string;
  one_page: boolean;
};
export const DEFAULT_TYPOGRAPHY: ResumeTypography = {
  font: "",
  font_size: null,
  line_height: null,
  margin: "standard",
  one_page: false,
};
export type ResumeVersionSummary = {
  id: number;
  title: string;
  job_id: string;
  company: string;
  job_title: string;
  template_id: string;
  pinned: boolean;
  created_at: string;
  updated_at: string;
  characters: number;
};
export type ResumeVersion = ResumeVersionSummary & {
  job_id: string;
  jd_digest: string;
  base_text: string;
  markdown: string;
  notes: string[];
  typography?: ResumeTypography | null;
};
export type ResumeVersionDraft = {
  title: string;
  markdown: string;
  template_id?: string;
  job_id?: string;
  company?: string;
  job_title?: string;
  jd_digest?: string;
  base_text?: string;
  notes?: string[];
  typography?: ResumeTypography;
};
export function listResumeTemplates() {
  return api<{ templates: ResumeTemplate[] }>("/resume-templates");
}
export function previewResumeDocument(
  markdown: string,
  templateId: string,
  typography?: ResumeTypography,
) {
  return post<{ html: string }>("/resume-templates/preview", {
    markdown,
    template_id: templateId,
    typography: typography || {},
  });
}
export function listResumeVersions(jobId?: string) {
  return api<{ versions: ResumeVersionSummary[] }>(
    `/resume-versions${jobId ? `?job_id=${encodeURIComponent(jobId)}` : ""}`,
  );
}
export function getResumeVersion(id: number) {
  return api<ResumeVersion>(`/resume-versions/${id}`);
}
export function createResumeVersion(draft: ResumeVersionDraft) {
  return post<ResumeVersion>("/resume-versions", draft);
}
export function updateResumeVersion(
  id: number,
  patch: Partial<
    Pick<
      ResumeVersionDraft,
      "title" | "markdown" | "template_id" | "notes" | "typography"
    >
  >,
) {
  return api<ResumeVersion>(`/resume-versions/${id}`, {
    method: "PUT",
    body: JSON.stringify(patch),
  });
}
export function deleteResumeVersion(id: number) {
  return api<{ ok: boolean }>(`/resume-versions/${id}`, { method: "DELETE" });
}
// 岗位绑定「评估用」存档：pin 互斥同岗位旧标记，评估适配自动取用；解 pin 回退全局我的简历。
export function pinResumeVersion(id: number, pinned: boolean) {
  return post<ResumeVersion>(`/resume-versions/${id}/pin`, { pinned });
}
export function startResumeOptimizeRun(payload: {
  resume_text?: string;
  job_id?: string;
  jd_text?: string;
  company?: string;
  job_title?: string;
  instructions?: string;
  profile_entry_ids?: string[];
}) {
  return post<{ run_id: string; reused: boolean }>(
    "/resume-versions/optimize/runs",
    payload,
  );
}
const RESUME_OPTIMIZE_STREAM_EVENTS = [
  "start",
  "done",
  "error",
  "end",
] as const;
export function openResumeOptimizeStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/resume-versions/optimize/runs/${encodeURIComponent(runId)}/stream`,
    RESUME_OPTIMIZE_STREAM_EVENTS,
    onEvent,
  );
}
// 个人资料库（2026-11-17）：完整版个人材料，与「我的简历」（可为篇幅而删减）分离；
// 简历工坊优化时勾选条目取材，扩写充实阉割版内容。
// preference 类（2026-11-18 并入，原求职偏好独立页退役）：硬性条件提前申报，
// 启用条目评估适配时自动注入事实池；不进工坊取材。
export type ProfileCategory =
  | "project"
  | "work"
  | "gap"
  | "education"
  | "skill"
  | "cert"
  | "award"
  | "preference"
  | "other";
export const PROFILE_CATEGORY_NAMES: Record<ProfileCategory, string> = {
  project: "项目经历",
  work: "工作经历",
  gap: "空窗经历",
  education: "教育背景",
  skill: "专业技能",
  cert: "证书",
  award: "奖项荣誉",
  preference: "求职偏好",
  other: "其他材料",
};
export type ProfileEntry = {
  id: string;
  category: ProfileCategory;
  title: string;
  org: string;
  period: string;
  content: string;
  tags: string[];
  enabled: boolean;
  created_at: string;
  updated_at: string;
};
export function listProfileEntries(enabledOnly = false) {
  return api<{ entries: ProfileEntry[] }>(
    `/profile-entries${enabledOnly ? "?enabled_only=true" : ""}`,
  );
}
export function createProfileEntry(body: {
  category: ProfileCategory;
  title: string;
  org?: string;
  period?: string;
  content: string;
  tags?: string[];
  enabled?: boolean;
}) {
  return post<ProfileEntry>("/profile-entries", body);
}
export function replaceProfileEntry(
  id: string,
  body: {
    category: ProfileCategory;
    title: string;
    org?: string;
    period?: string;
    content: string;
    tags?: string[];
    enabled?: boolean;
  },
) {
  return api<ProfileEntry>(`/profile-entries/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}
export function patchProfileEntry(
  id: string,
  patch: Partial<{
    category: ProfileCategory;
    title: string;
    org: string;
    period: string;
    content: string;
    tags: string[];
    enabled: boolean;
  }>,
) {
  return api<ProfileEntry>(`/profile-entries/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });
}
export function deleteProfileEntry(id: string) {
  return api<{ deleted: string }>(
    `/profile-entries/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
}
// 对话记忆（2026-11-25）：Agent 对话完成后自动提取的跨会话事实/约束，新会话注入 system prompt；
// 管理分区在个人资料库页。独立于 profile_entries——preference 类有评估事实池/工坊取材的专属读取器。
export type ChatMemory = {
  id: string;
  content: string;
  tag: string;
  source_conversation_id: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
};
export function listChatMemories() {
  return api<{ memories: ChatMemory[] }>("/chat-memories");
}
export function patchChatMemory(
  id: string,
  patch: Partial<{ enabled: boolean; content: string; tag: string }>,
) {
  return api<ChatMemory>(`/chat-memories/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });
}
export function deleteChatMemory(id: string) {
  return api<{ ok: boolean }>(`/chat-memories/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
export function clearChatMemories() {
  return api<{ ok: boolean; cleared: number }>("/chat-memories", {
    method: "DELETE",
  });
}
export function exportResumeVersion(
  id: number,
  format: "pdf" | "docx" | "html" | "md",
  filename: string,
) {
  return download(`/resume-versions/${id}/export?format=${format}`, filename);
}
// ---- 知识库：分块文档模型——手写条目与上传文档统一入库，Agent 经 knowledge_search 检索引用（K-…） ----
export type KnowledgeStrategy =
  "recursive" | "hard" | "punct" | "semantic" | "llm";
export type KnowledgeRetrievalMode = "lexical" | "hybrid";
export type KnowledgeDoc = {
  id: string;
  title: string;
  content: string;
  tags: string[];
  created_at: string;
  updated_at: string;
  source: "manual" | "upload";
  file_name?: string;
  file_size?: number;
  chunk_strategy: KnowledgeStrategy;
  chunk_size: number;
  chunk_overlap: number;
  chunk_count: number;
  content_truncated?: boolean;
  characters?: number;
  hit_excerpt?: string;
};
export type KnowledgeChunk = {
  ordinal: number;
  text: string;
  characters: number;
};
export type KnowledgeSettings = {
  strategy: KnowledgeStrategy;
  size: number;
  overlap: number;
  separators: string[];
  retrieval_mode: KnowledgeRetrievalMode;
};
export type KnowledgeStatus = {
  docs: number;
  chunks: number;
  embedded: number;
  pending: number;
  stale: boolean;
  embedding_model: string | null;
  embedding_ready: boolean;
};
export type KnowledgeSettingsPayload = {
  settings: KnowledgeSettings;
} & KnowledgeStatus;
export type KnowledgeList = {
  entries: KnowledgeDoc[];
  tags: string[];
  total: number;
  page: number;
  page_size: number;
  pages: number;
} & KnowledgeStatus;
// 批量导入任务：登记→逐文件上传暂存→后台导入（可取消）；Task 基础字段复用采集记录类型。
export type KnowledgeImportFile = {
  index: number;
  name: string;
  size: number | null;
  state:
    | "pending"
    | "staged"
    | "processing"
    | "imported"
    | "failed"
    | "skipped"
    | "cancelled";
  entry_id?: string | null;
  chunks?: number | null;
  error?: string | null;
  warnings?: string[];
};
export type KnowledgeImportTask = Task & {
  kind: "knowledge_import";
  files: KnowledgeImportFile[];
};
export function listKnowledge(q = "", tag = "", page = 1, pageSize = 20) {
  const params = new URLSearchParams({
    q,
    tag,
    page: String(page),
    page_size: String(pageSize),
  });
  return api<KnowledgeList>(`/knowledge?${params.toString()}`);
}
export function getKnowledge(id: string) {
  return api<KnowledgeDoc>(`/knowledge/${encodeURIComponent(id)}`);
}
export function getKnowledgeChunks(id: string) {
  return api<{ chunks: KnowledgeChunk[] }>(
    `/knowledge/${encodeURIComponent(id)}/chunks`,
  );
}
export function createKnowledge(draft: {
  title: string;
  content: string;
  tags: string[];
}) {
  return post<KnowledgeDoc>("/knowledge", draft);
}
export function updateKnowledge(
  id: string,
  patch: { title?: string; content?: string; tags?: string[] },
) {
  return api<KnowledgeDoc>(`/knowledge/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: JSON.stringify(patch),
  });
}
export function deleteKnowledge(id: string) {
  return api<{ deleted: boolean }>(`/knowledge/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
// 导入任务：创建（登记文件名）→ 逐个上传暂存 → start 触发后台导入 → 轮询进度 → 可取消。
export function createKnowledgeImport(names: string[]) {
  return post<KnowledgeImportTask>("/knowledge/imports", { names });
}
export function stageKnowledgeImportFile(
  taskId: string,
  index: number,
  filename: string,
  file: File,
) {
  return upload<KnowledgeImportTask>(
    `/knowledge/imports/${encodeURIComponent(taskId)}/files?index=${index}&filename=${encodeURIComponent(filename)}`,
    file,
  );
}
export function startKnowledgeImport(taskId: string) {
  return post<KnowledgeImportTask>(
    `/knowledge/imports/${encodeURIComponent(taskId)}/start`,
  );
}
export function cancelKnowledgeImport(taskId: string) {
  return post<KnowledgeImportTask>(
    `/knowledge/imports/${encodeURIComponent(taskId)}/cancel`,
  );
}
export function getKnowledgeImport(taskId: string) {
  return api<KnowledgeImportTask>(
    `/knowledge/imports/${encodeURIComponent(taskId)}`,
  );
}
export function getLatestKnowledgeImport() {
  return api<KnowledgeImportTask | null>("/knowledge/imports/latest");
}
export function getKnowledgeSettings() {
  return api<KnowledgeSettingsPayload>("/knowledge/settings");
}
export function updateKnowledgeSettings(
  patch: Partial<
    Pick<
      KnowledgeSettings,
      "strategy" | "size" | "overlap" | "separators" | "retrieval_mode"
    >
  >,
) {
  return api<KnowledgeSettingsPayload>("/knowledge/settings", {
    method: "PUT",
    body: JSON.stringify(patch),
  });
}
export type KnowledgeReembedResult = KnowledgeStatus & { model: string };
export function reembedKnowledge() {
  return post<KnowledgeReembedResult>("/knowledge/reembed");
}

// 需求行手动改判：改判记忆按岗位保存（重评沿用），并同步重算所有已存报告；返回最新报告。
export type AnalysisStatusResult = {
  report: Analysis | null;
  message: string | null;
};
export function updateAnalysisStatus(
  jobId: string,
  jdQuote: string,
  status: string,
) {
  return api<AnalysisStatusResult>(
    `/jobs/${encodeURIComponent(jobId)}/analysis/status`,
    { method: "PUT", body: JSON.stringify({ jd_quote: jdQuote, status }) },
  );
}

// ---- 模拟面试：岗位专家卡 × 公司风格 → 出题 → 逐题对话 → 复盘（后台 run + SSE，同 analyze/chat 模式） ----
export type InterviewRound = { id: string; label: string };
// 卡片=岗位角色（产品/运营/数据/研发/设计/HR/自定义），公司风格是独立开关，二者自由组合。
export type InterviewPersonaCard = {
  id: string;
  name: string;
  blurb: string;
  tags: string[];
  rounds: InterviewRound[];
  default_round: string;
};
export type InterviewStyle = { id: string; label: string };
// drill：错题强化场次里本题对应 material.drills 的下标（常规场次没有这个键）。
// reference：过程中生成并查看过的参考答案（面试官上下文看不到；题单页/面试间/复盘三处展示）。
export type InterviewPlanQuestion = {
  topic: string;
  question: string;
  focus: string;
  followups: string[];
  source: string;
  drill?: number;
  reference?: string;
};
export type InterviewPlan = {
  opening: string;
  questions: InterviewPlanQuestion[];
  fallback?: boolean;
};
// 进度片段：按题归档的回答/弱点信号/面试官内心评价；index=-1 是反问环节的 wrap 片段（不复盘）。
export type InterviewSegment = {
  index: number;
  question: {
    topic: string;
    question: string;
    focus: string;
    followups: string[];
  };
  answers: string[];
  notes: string[];
  signals: string[];
  reviewable: boolean;
};
export type InterviewProgress = {
  phase: "opening" | "questioning" | "wrapup";
  current_index: number;
  rounds: number;
  segments: InterviewSegment[];
};
export type InterviewDimension = {
  name: string;
  score: number;
  comment: string;
};
// previous_problems：错题强化场次带上——这道题上次被点出的失分要素（复盘逐题对照上次）；
// drill_ref：这道题重练的原错题引用（再练一轮要指回原题，而不是上次的变式题）。
// reference：过程中生成过的参考答案（报告生成时按题干从题单回填，复盘页留档展示）。
export type InterviewReview = {
  topic: string;
  question: string;
  critique: string;
  missing: string[];
  model_answer: string;
  bad_answer_note: string;
  previous_problems?: string[];
  drill_ref?: InterviewDrillRef;
  reference?: string;
};
// 错题强化的纯计数对照：重练几道、几道本次没再被点出缺失要素、缺失要素 上次→本次 条数。
export type InterviewDrillStats = {
  total: number;
  cleared: number;
  before: number;
  after: number;
};
export type InterviewReport = {
  summary: string;
  dimensions: InterviewDimension[];
  risk_list: string[];
  actions: string[];
  questions: InterviewReview[];
  reviewed?: number;
  generated_at?: string;
  drill_stats?: InterviewDrillStats;
};
export type InterviewIntensity = "gentle" | "standard" | "stress";
// 错题强化（2026-11-24）：drills 是建场时落下的重练目标快照（原题 + 上次失分点 + 上次高分示范；ref 指回原错题）；
// habit_note 是既往复盘里反复出现的失分要素一句话（面试官每题都盯）。常规场次没有这两个键。
export type InterviewDrill = {
  id: string;
  question: string;
  topic: string;
  problems: string[];
  advice: string;
  critique: string;
  source: "mock" | "real";
  session_id: string;
  label: string;
  job_id: string;
  ref: InterviewDrillRef;
};
export type InterviewSession = {
  id: string;
  title: string;
  job_id: string;
  company: string;
  job_title: string;
  persona: {
    preset_id: string;
    name: string;
    role_label: string;
    company: string;
    round: string;
    round_label: string;
    intensity_label: string;
    job_title: string;
    company_name: string;
  };
  config: {
    question_count: number;
    intensity: InterviewIntensity;
    preset_id: string;
  };
  material: {
    resume_label?: string;
    resume_digest?: string;
    gaps?: string[];
    jd_summary?: string;
    company_brief?: string;
    drills?: InterviewDrill[];
    habit_note?: string;
  };
  question_plan: InterviewPlan | null;
  progress: InterviewProgress;
  status: "planning" | "ready" | "live" | "reporting" | "done" | "failed";
  report: InterviewReport | null;
  conversation_id: string;
  created_at: string;
  updated_at: string;
};
export type InterviewSessionSummary = {
  id: string;
  title: string;
  company: string;
  job_id: string;
  status: InterviewSession["status"];
  persona_name: string;
  round_label: string;
  has_report: boolean;
  created_at: string;
  updated_at: string;
};
export type InterviewMessage = {
  id: string;
  ts: string;
  role: "user" | "assistant";
  content: string;
  reasoning?: string;
};
export type InterviewRunStatus = {
  run_id: string;
  session_id: string;
  done: boolean;
  cancelled: boolean;
  kind?: string; // run 类别（plan/turn/report/reference）：刷新续接时前端据此分流到对应的事件流
};
export function listInterviewPersonas() {
  return api<{ cards: InterviewPersonaCard[]; styles: InterviewStyle[] }>(
    "/interview/personas",
  );
}
export function listInterviewSessions() {
  return api<{ sessions: InterviewSessionSummary[] }>("/interview/sessions");
}
export function getInterviewSession(id: string) {
  return api<{
    session: InterviewSession;
    active_run: InterviewRunStatus | null;
  }>(`/interview/sessions/${encodeURIComponent(id)}`);
}
export function getInterviewMessages(id: string) {
  return api<{ messages: InterviewMessage[] }>(
    `/interview/sessions/${encodeURIComponent(id)}/messages`,
  );
}
// 错题引用：来源记录（mock 模拟面试场次 / real 真实复盘逐字稿）+ 该记录 report.questions 的下标。
export type InterviewDrillRef = {
  source: "mock" | "real";
  session_id: string;
  index: number;
};
// 错题本：既往复盘里被点了失分点的题，同一道题跨场合并（refs 是它每一次出现的引用，最近的在前）。
// practice：最近一次重练的计数对照（before/after = 上次/本次缺失要素条数），没重练过为 null。
export type InterviewWeakPoint = {
  id: string;
  question: string;
  topic: string;
  problems: string[];
  critique: string;
  source: "mock" | "real";
  session_id: string;
  label: string;
  job_id: string;
  job_title: string;
  company: string;
  tags: string[];
  occurrences: number;
  last_at: string;
  practice: { at: string; before: number; after: number; count: number } | null;
  practice_count: number;
  refs: InterviewDrillRef[];
};
export type InterviewWeakPoints = {
  items: InterviewWeakPoint[];
  patterns: { tag: string; label: string; count: number }[];
  limitations: string[];
  total: number;
  tags: { id: string; label: string }[]; // 失分要素标签字典：题上的 tags 是这里的 id
};
export function listInterviewWeakPoints() {
  return api<InterviewWeakPoints>("/interview/weak-points");
}
export function createInterviewSession(body: {
  persona_id: string;
  company_style?: string;
  round?: string;
  intensity?: InterviewIntensity;
  question_count?: number;
  job_id?: string;
  jd_text?: string;
  job_title?: string;
  company?: string;
  focus?: string;
  drill?: InterviewDrillRef[];
}) {
  return post<{ session_id: string; run_id: string }>(
    "/interview/sessions",
    body,
  );
}
export function sendInterviewTurn(id: string, answer: string) {
  return post<{ run_id: string; session_id: string }>(
    `/interview/sessions/${encodeURIComponent(id)}/runs`,
    { answer },
  );
}
// 过程中参考答案：questionIndex=单题；null=一键全部（题单页批量）。
// run_id 为 null 表示目标已全部有存档（幂等快路径），刷新场次即可拿到。
export function requestInterviewReference(id: string, questionIndex: number | null) {
  return post<{
    run_id: string | null;
    question_index: number | null;
    reference?: string;
  }>(`/interview/sessions/${encodeURIComponent(id)}/reference`, {
    question_index: questionIndex,
  });
}
export function finishInterview(id: string) {
  return post<{ run_id: string }>(
    `/interview/sessions/${encodeURIComponent(id)}/finish`,
    {},
  );
}
export function deleteInterviewSession(id: string) {
  return api<{ ok: boolean }>(`/interview/sessions/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
export function cancelInterviewRun(runId: string) {
  return post<InterviewRunStatus>(
    `/interview/runs/${encodeURIComponent(runId)}/cancel`,
  );
}
const INTERVIEW_STREAM_EVENTS = [
  "start",
  "delta",
  "reasoning_delta",
  "progress",
  "done",
  "error",
  "cancelled",
  "end",
] as const;
export function openInterviewStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/interview/runs/${encodeURIComponent(runId)}/stream`,
    INTERVIEW_STREAM_EVENTS,
    onEvent,
  );
}

// ---- 面试备战计划（2026-11-24）：模型分析短板与练法 → 每日任务 → 打卡；模型不可用退规则 ----
export type PrepFocus = {
  topic: string;
  detail: string;
  source: string;
  weight: number;
  kind_hint: string;
  kind?: string;
  drill?: string;
  session_id: string;
  job_id?: string;
};
export type PrepPrefs = {
  goal: string;
  job_id: string;
  minutes_per_day: number;
  use_llm: boolean;
};
export type PrepPlan = {
  id: string;
  status: "active" | "archived";
  days: number;
  start_date: string;
  end_date: string;
  // 到期轮（2026-12-06）：end_date < 今天时后端置 true，today/overdue 同时清零展示。
  expired?: boolean;
  created_from: "interview_report" | "failure_museum" | "jd_gaps" | "generic";
  origin: "model" | "rules";
  diagnosis: string;
  prefs: PrepPrefs;
  focus: PrepFocus[];
  source_sessions: string[];
  created_at: string;
  updated_at: string;
};
export type PrepTask = {
  id: string;
  plan_id: string;
  day_index: number;
  date: string;
  kind: "mock" | "study" | "drill" | "review";
  title: string;
  detail: string;
  topic: string;
  minutes: number;
  required: number;
  source: string;
  session_id: string;
  job_id: string;
  status: "pending" | "done" | "skipped";
  note: string;
  completed_at: string;
  overdue?: boolean;
};
export type PrepWeekDay = {
  day_index: number;
  date: string;
  total: number;
  done: number;
  tasks: {
    id: string;
    kind: PrepTask["kind"];
    title: string;
    status: PrepTask["status"];
    required: number;
  }[];
};
export type PrepProgress = {
  total: number;
  done: number;
  skipped: number;
  required_total: number;
  required_done: number;
  rate: number;
  streak: number;
  best_streak: number;
  last_done_at: string;
};
export type PrepSnapshot = {
  plan: PrepPlan | null;
  today: {
    date: string;
    tasks: PrepTask[];
    overdue: PrepTask[];
    done: number;
    required_total: number;
    required_done: number;
  };
  week: PrepWeekDay[];
  progress: PrepProgress;
  history: {
    id: string;
    status: string;
    days: number;
    start_date: string;
    created_from: string;
  }[];
  generated_at: string;
  model_configured: boolean;
  active_run?: { run_id: string; done: boolean } | null;
  active_adjust?: { run_id: string; done: boolean } | null;
};
export type PrepBrief = {
  plan: PrepPlan;
  today: PrepSnapshot["today"];
  progress: PrepProgress;
};
export type PrepGenerateInput = {
  days?: number;
  goal?: string;
  job_id?: string;
  minutes_per_day?: number;
  use_llm?: boolean;
  force?: boolean;
};
export type PrepRunStart = {
  run_id: string | null;
  reused: boolean;
  plan?: PrepPlan;
  snapshot?: PrepSnapshot;
};
export function getPrepPlan() {
  return api<PrepSnapshot>("/prep-plan");
}
export function generatePrepPlan(payload: PrepGenerateInput = {}) {
  return post<PrepSnapshot>("/prep-plan", payload);
}
export function startPrepPlanRun(payload: PrepGenerateInput = {}) {
  return post<PrepRunStart>("/prep-plan/runs", payload);
}
export function getPrepPlanRun(runId: string) {
  return api<{ run_id: string; done: boolean }>(
    `/prep-plan/runs/${encodeURIComponent(runId)}`,
  );
}

// 备战计划流式生成：focus 阶段事件 + diagnosis_delta 逐字诊断 + focus_item 逐条短板，done 携带完整快照。
const PREP_STREAM_EVENTS = [
  "start",
  "focus",
  "model_start",
  "diagnosis_delta",
  "model_done",
  "model_fallback",
  "focus_item",
  "scheduled",
  "done",
  "error",
  "end",
] as const;
export function openPrepPlanStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/prep-plan/runs/${encodeURIComponent(runId)}/stream`,
    PREP_STREAM_EVENTS,
    onEvent,
  );
}

// ---- 备战计划对话式调整：自然语言说改哪，教练回复逐字流 + applied/skipped 逐条结果；rebuild 推 confirm_required。 ----
export type PrepAdjustTurn = {
  id?: string;
  role: "user" | "assistant";
  content: string;
  changes?: string;
  rebuild_pending?: boolean;
};
export type PrepAdjustApplied = {
  action: string;
  task_id?: string;
  summary?: string;
  note?: string;
};
export type PrepAdjustDone = {
  reply: string;
  applied: PrepAdjustApplied[];
  skipped: PrepAdjustApplied[];
  confirm_required: { reason: string } | null;
  snapshot: PrepSnapshot;
};
export function startPrepAdjust(message: string) {
  return post<{ run_id: string; reused: boolean }>("/prep-plan/adjust", {
    message,
  });
}
export function getPrepAdjustConversation() {
  return api<{ conversation_id: string | null; messages: PrepAdjustTurn[] }>(
    "/prep-plan/adjust/conversation",
  );
}
const PREP_ADJUST_EVENTS = [
  "start",
  "delta",
  "applied",
  "skipped",
  "confirm_required",
  "done",
  "error",
  "end",
] as const;
export function openPrepAdjustStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/prep-plan/adjust/runs/${encodeURIComponent(runId)}/stream`,
    PREP_ADJUST_EVENTS,
    onEvent,
  );
}
export function donePrepTask(id: string, note = "") {
  return post<PrepSnapshot>(`/prep-plan/tasks/${encodeURIComponent(id)}/done`, {
    note,
  });
}
export function skipPrepTask(id: string) {
  return post<PrepSnapshot>(`/prep-plan/tasks/${encodeURIComponent(id)}/skip`);
}
export function reopenPrepTask(id: string) {
  return post<PrepSnapshot>(
    `/prep-plan/tasks/${encodeURIComponent(id)}/reopen`,
  );
}
export function archivePrepPlan(id: string) {
  return api<{ archived: boolean }>(`/prep-plan/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

// ---- 真实面试复盘：外部 ASR 逐字稿导入 → 模型初标说话人 + 人工核对 → 结合 JD 的复盘报告 ----
// 说话人取值与后端归一化一致：me=候选人，interviewer_N=第 N 位面试官（1..5）。
export type TranscriptSegment = {
  index: number;
  speaker: string;
  text: string;
};
export type TranscriptQaReview = {
  question: string;
  critique: string;
  good: string[];
  bad: string[];
  suggestion: string;
};
export type TranscriptReport = {
  overall_score: number;
  summary: string;
  strengths: string[];
  problems: string[];
  jd_match: { fit_score: number; evidence: string[]; gaps: string[] };
  actions: string[];
  questions: TranscriptQaReview[];
  limitations?: string[];
  reviewed?: number;
  generated_at?: string;
};
export type Transcript = {
  id: string;
  job_id: string;
  job_title: string;
  company: string;
  raw_text: string;
  status: "imported" | "labeling" | "labeled" | "reporting" | "done" | "failed";
  error: string;
  segments: TranscriptSegment[];
  report: TranscriptReport | null;
  labeling_meta: {
    labeled_at: string;
    segment_count: number;
    method?: string;
  } | null;
  created_at: string;
  updated_at: string;
};
export type TranscriptSummary = {
  id: string;
  job_id: string;
  job_title: string;
  company: string;
  status: Transcript["status"];
  segment_count: number;
  has_report: boolean;
  created_at: string;
  updated_at: string;
};
export type TranscriptRunStatus = {
  run_id: string;
  transcript_id: string;
  done: boolean;
  cancelled: boolean;
};
export function listInterviewTranscripts() {
  return api<{ transcripts: TranscriptSummary[] }>("/interview/transcripts");
}
export function getInterviewTranscript(id: string) {
  return api<{
    transcript: Transcript;
    active_run: TranscriptRunStatus | null;
  }>(`/interview/transcripts/${encodeURIComponent(id)}`);
}
export function importInterviewTranscript(jobId: string, text: string) {
  return post<{ transcript_id: string; run_id: string; direct?: boolean }>(
    "/interview/transcripts",
    { job_id: jobId, text },
  );
}
export function saveTranscriptSegments(
  id: string,
  segments: { speaker: string; text: string }[],
) {
  return api<{ transcript: Transcript }>(
    `/interview/transcripts/${encodeURIComponent(id)}/segments`,
    { method: "PATCH", body: JSON.stringify({ segments }) },
  );
}
export function generateTranscriptReport(id: string) {
  return post<{ run_id: string }>(
    `/interview/transcripts/${encodeURIComponent(id)}/report`,
    {},
  );
}
export function relabelInterviewTranscript(id: string) {
  return post<{ run_id: string }>(
    `/interview/transcripts/${encodeURIComponent(id)}/relabel`,
    {},
  );
}
export function deleteInterviewTranscript(id: string) {
  return api<{ ok: boolean }>(
    `/interview/transcripts/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
}
export function cancelTranscriptRun(runId: string) {
  return post<TranscriptRunStatus>(
    `/interview/transcript-runs/${encodeURIComponent(runId)}/cancel`,
  );
}
const TRANSCRIPT_STREAM_EVENTS = [
  "start",
  "progress",
  "done",
  "error",
  "cancelled",
  "end",
] as const;
export function openTranscriptRunStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/interview/transcript-runs/${encodeURIComponent(runId)}/stream`,
    TRANSCRIPT_STREAM_EVENTS,
    onEvent,
  );
}

// ---- 面经：抖音面经视频采集 → 本地 ASR（可选依赖）→ LLM 分析（2026-11-29） ----
export type ExperienceStatus =
  | "discovered"
  | "downloading"
  | "transcribing"
  | "analyzing"
  | "done"
  | "failed";
export type ExperienceCandidate = {
  aweme_id: string;
  title: string;
  desc?: string;
  author?: string;
  url?: string;
  duration_sec?: number;
  digg_count?: number;
  // video|note|''：图文帖没有语音可转写，分析自动走简介版
  kind?: string;
  recommended?: boolean;
};
export type ExperienceAnalysis = {
  markdown: string;
  generated_at: string;
  mode: "full" | "brief";
};
export type Experience = {
  id: string;
  source: string;
  keyword: string;
  job_id: string;
  company: string;
  role: string;
  aweme_id: string;
  title: string;
  desc: string;
  author: string;
  url: string;
  kind: string;
  duration_sec: number;
  digg_count: number;
  status: ExperienceStatus;
  error: string;
  mode: "" | "full" | "brief";
  transcript: string;
  asr_segments: { start: number; end: number; text: string }[];
  asr_meta: {
    model: string;
    duration_sec: number;
    segment_count: number;
  } | null;
  analysis: ExperienceAnalysis | null;
  media_path: string;
  media_bytes: number;
  created_at: string;
  updated_at: string;
};
export type ExperienceSummary = {
  id: string;
  aweme_id: string;
  source: string;
  keyword: string;
  job_id: string;
  company: string;
  role: string;
  title: string;
  author: string;
  url: string;
  kind: string;
  duration_sec: number;
  digg_count: number;
  status: ExperienceStatus;
  error: string;
  mode: string;
  has_analysis: boolean;
  created_at: string;
  updated_at: string;
};
export type ExperienceRunStatus = {
  run_id: string;
  experience_id: string;
  done: boolean;
  cancelled: boolean;
};
export type AsrModelSize = {
  key: "tiny" | "base" | "small" | "medium";
  label: string;
  note: string;
  size_mb: number;
  downloaded: boolean;
};
export type AsrStatus = {
  installed: boolean;
  model_dir: string;
  default_size: AsrModelSize["key"];
  configured_size: AsrModelSize["key"];
  sizes: AsrModelSize[];
};
export function searchExperiences(
  keyword: string,
  limit: number,
  preFilter: boolean,
) {
  return post<{ task: Task }>("/experiences/search", {
    keyword,
    limit,
    pre_filter: preFilter,
  });
}
export function createExperiences(
  keyword: string,
  candidates: ExperienceCandidate[],
  jobId = "",
) {
  return post<{ created: Experience[]; skipped: number }>("/experiences", {
    keyword,
    job_id: jobId,
    candidates,
  });
}
export function listExperiences(status = "") {
  const query = status ? `?status=${encodeURIComponent(status)}` : "";
  return api<{
    experiences: ExperienceSummary[];
    asr_installed: boolean;
  }>(`/experiences${query}`);
}
export function getExperience(id: string) {
  return api<{
    experience: Experience;
    active_run: ExperienceRunStatus | null;
  }>(`/experiences/${encodeURIComponent(id)}`);
}
export function patchExperience(
  id: string,
  patch: { company?: string; role?: string },
) {
  return api<{ experience: Experience }>(
    `/experiences/${encodeURIComponent(id)}`,
    { method: "PATCH", body: JSON.stringify(patch) },
  );
}
export function deleteExperience(id: string) {
  return api<{ ok: boolean }>(`/experiences/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
export function deleteExperienceMedia(id: string) {
  return api<{ experience: Experience }>(
    `/experiences/${encodeURIComponent(id)}/media`,
    { method: "DELETE" },
  );
}
export type ExperienceMediaCache = {
  dir: string;
  count: number;
  bytes: number;
};
export function getExperienceMediaCache() {
  return api<ExperienceMediaCache>("/experiences/media-cache");
}
export function clearExperienceMediaCache() {
  return api<{ ok: boolean; cleared: number; bytes: number }>(
    "/experiences/media-cache",
    { method: "DELETE" },
  );
}
export function analyzeExperience(id: string) {
  return post<{ run_id: string; experience_id: string }>(
    `/experiences/${encodeURIComponent(id)}/analyze`,
    {},
  );
}
export function cancelExperienceRun(runId: string) {
  return post<ExperienceRunStatus>(
    `/experiences/runs/${encodeURIComponent(runId)}/cancel`,
  );
}
const EXPERIENCE_STREAM_EVENTS = [
  "start",
  "progress",
  "delta",
  "done",
  "error",
  "cancelled",
  "end",
] as const;
export function openExperienceRunStream(
  runId: string,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): EventSource {
  return openStream(
    `/api/experiences/runs/${encodeURIComponent(runId)}/stream`,
    EXPERIENCE_STREAM_EVENTS,
    onEvent,
  );
}
export function getAsrStatus() {
  return api<AsrStatus>("/asr/status");
}
export function installAsr() {
  return post<{ task_id: string; already?: boolean }>("/asr/install", {});
}
export function downloadAsrModel(size: AsrModelSize["key"]) {
  return post<{ task_id: string }>(`/asr/models/${size}/download`, {});
}
export function transcribeAsrAudio(audio: Blob, ext = "webm") {
  return upload<{ text: string; duration_sec: number; model: string }>(
    `/asr/transcribe?ext=${encodeURIComponent(ext)}`,
    audio,
  );
}

// ---- TTS 语音合成（模拟面试提问朗读 / 语音模式，默认 edge-tts） ----
export type TtsVoice = {
  id: string;
  label: string;
  gender: string;
};
export type TtsEngineInfo = {
  key: "edge-tts";
  label: string;
  note: string;
  installed: boolean;
  voices: TtsVoice[];
};
export type TtsStatus = {
  installed: boolean;
  default_engine: "edge-tts";
  configured_engine: "edge-tts";
  configured_voice: string;
  configured_rate: string;
  engines: TtsEngineInfo[];
};
export function getTtsStatus() {
  return api<TtsStatus>("/tts/status");
}
export function installTts() {
  return post<{ task_id: string; already?: boolean }>("/tts/install", {});
}
export async function synthesizeTts(
  body: {
    text: string;
    engine?: "edge-tts";
    voice?: string;
    rate?: string;
  },
  signal?: AbortSignal,
): Promise<Blob> {
  // 语音合成可被调用方主动停止：调用方 signal 已中止时原样抛出（调用方按 AbortError 识别）。
  const budget = timeoutBudget(API_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch("/api/tts/synthesize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: budget.signal(signal),
    });
  } catch (error) {
    throw toApiError(error, budget, signal);
  }
  if (!response.ok) {
    try {
      await readResponse<never>(response, budget);
    } catch (error) {
      throw toApiError(error, budget, signal);
    }
  }
  noteResponded();
  return response.blob();
}

// ---- 失败博物馆：面试可控/不可控结构化归因 + 跨场失分模式报告（纯规则，无 LLM） ----
export type AttributionTag = {
  scope: "controlled" | "uncontrolled";
  tag: string;
  note: string;
};
export type AttributionRecord = {
  id: string;
  session_id: string;
  source: "mock" | "real";
  job_id: string;
  company: string;
  job_title: string;
  outcome:
    | ""
    | "self_positive"
    | "self_neutral"
    | "self_negative"
    | "pass"
    | "fail"
    | "unknown";
  tags: AttributionTag[];
  note: string;
  created_at: string;
  updated_at: string;
};
export type AttributionTagDef = {
  id: string;
  label: string;
  hint: string;
  advice?: string;
};
export type PatternReport = {
  total_sessions: number;
  recurring: {
    tag: string;
    label: string;
    count: number;
    advice: string;
    negative: number;
    positive: number;
  }[];
  uncontrolled: { tag: string; label: string; count: number; hint: string }[];
  by_tag: {
    tag: string;
    label: string;
    scope: string;
    count: number;
    negative: number;
    positive: number;
  }[];
  limitations: string[];
};
export type FailureMuseum = {
  records: AttributionRecord[];
  report: PatternReport;
  controlled: AttributionTagDef[];
  uncontrolled: AttributionTagDef[];
};
export type SuggestedSignal = { tag: string; source: string }; // 面试官暗线弱点信号 → 预选建议
export function saveAttribution(body: {
  source: "mock" | "real";
  session_id: string;
  tags: AttributionTag[];
  note?: string;
  outcome?: string;
}) {
  return post<AttributionRecord>("/interview/attributions", body);
}
export function getAttribution(sessionId: string) {
  return api<AttributionRecord>(
    `/interview/attributions/${encodeURIComponent(sessionId)}`,
  );
}
export function deleteAttribution(sessionId: string) {
  return api<{ ok: boolean }>(
    `/interview/attributions/${encodeURIComponent(sessionId)}`,
    { method: "DELETE" },
  );
}
export function getFailureMuseum() {
  return api<FailureMuseum>("/interview/failure-museum");
}
