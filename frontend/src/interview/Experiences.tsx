// 面经工作区（2026-11-29）：抖音面经视频搜索勾选 → 下载/转写/分析 → markdown 面经。
// 搜索面板（无选中记录时）与详情视图（选中后，SSE 流式）各一个导出组件，
// 由 InterviewView 的第三个分段编排：左栏是面经记录列表，右侧按选中态二选一。
// 轻量化口径：ASR 是可选依赖——未安装时给出明确提示并支持「仅简介分析」降级。
import { useCallback, useEffect, useRef, useState } from "react";
import { Icon } from "../Icon";
import { Markdown } from "../chat/Markdown";
import { Button } from "../ui";
import { ConfirmDialog } from "../ConfirmDialog";
import { toast } from "../toast";
import {
  analyzeExperience,
  cancelExperienceRun,
  createExperiences,
  deleteExperience,
  deleteExperienceMedia,
  getExperience,
  getTask,
  openExperienceRunStream,
  patchExperience,
  post,
  searchExperiences,
} from "../api";
import type { Experience, ExperienceCandidate } from "../api";
import { EXPERIENCE_STAGE_NAMES, EXPERIENCE_STATUS_NAMES } from "./shared";

function durationText(seconds: number) {
  if (!seconds) return "";
  const minutes = Math.floor(seconds / 60);
  return minutes >= 1 ? `${minutes} 分 ${seconds % 60} 秒` : `${seconds} 秒`;
}

// 统一的轻量化提示条：ASR 未安装不阻塞功能，给口径与去设置中心的入口。
function AsrBanner({
  onOpenSystemSettings,
}: {
  onOpenSystemSettings: () => void;
}) {
  return (
    <div className="iv-asr-banner" role="status">
      <Icon name="mic" size={16} />
      <span>
        未安装本地语音识别（ASR）。不装也能用：将按视频<b>标题与简介</b>生成简介版面经；
        安装后可解析视频语音，得到完整提问清单。功能保持轻量，按需安装即可。
      </span>
      <button className="text-button" onClick={onOpenSystemSettings}>
        前往设置
      </button>
    </div>
  );
}

export function ExperienceSearchPanel({
  asrInstalled,
  modelConfigured,
  onConfigureModel,
  onOpenSystemSettings,
  onCreated,
}: {
  asrInstalled: boolean;
  modelConfigured: boolean;
  onConfigureModel: () => void;
  onOpenSystemSettings: () => void;
  onCreated: (ids: string[]) => void;
}) {
  const [keyword, setKeyword] = useState("");
  const [limit, setLimit] = useState(15);
  const [preFilter, setPreFilter] = useState(true);
  const [searching, setSearching] = useState(false);
  const [taskId, setTaskId] = useState("");
  const [task, setTask] = useState<{ status: string; message: string; result_status?: string } | null>(
    null,
  );
  const [candidates, setCandidates] = useState<ExperienceCandidate[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [creating, setCreating] = useState(false);
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState("");

  // 搜索任务轮询：completed/blocked/failed 任一终态即停，候选随任务返回。
  useEffect(() => {
    if (!taskId) return;
    let stopped = false;
    const timer = window.setInterval(async () => {
      try {
        const data = await getTask(taskId);
        if (stopped) return;
        setTask(data.task);
        if (data.task.status !== "running") {
          window.clearInterval(timer);
          setSearching(false);
          setCandidates(data.task.candidates ?? []);
          setSelected(new Set());
        }
      } catch {
        /* 单次轮询失败忽略，下一轮再试 */
      }
    }, 1200);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [taskId]);

  async function runSearch() {
    if (!keyword.trim()) return;
    setSearching(true);
    setTask(null);
    setCandidates([]);
    setError("");
    try {
      const started = await searchExperiences(keyword.trim(), limit, preFilter);
      setTaskId(started.task.id);
      setTask(started.task);
    } catch (err) {
      setError((err as Error).message);
      setSearching(false);
    }
  }

  async function openBrowser() {
    setOpening(true);
    try {
      const result = await post<{ message: string }>("/browser/start?source=douyin");
      toast(result.message);
    } catch (err) {
      toast((err as Error).message);
    } finally {
      setOpening(false);
    }
  }

  async function saveSelected() {
    // 只回传后端 Input 模型约定的字段：任务结果里带 recommended 等展示用标记，
    // 原样回传会被 extra=forbid 拒成 422（2026-11-30 实测踩中）。
    const chosen = candidates
      .filter((item) => selected.has(item.aweme_id))
      .map((item) => ({
        aweme_id: item.aweme_id,
        title: item.title,
        desc: item.desc ?? "",
        author: item.author ?? "",
        url: item.url ?? "",
        duration_sec: item.duration_sec ?? 0,
        digg_count: item.digg_count ?? 0,
        kind: item.kind ?? "",
      }));
    if (!chosen.length) return;
    setCreating(true);
    setError("");
    try {
      const data = await createExperiences(keyword.trim(), chosen);
      toast(
        `已加入面经库 ${data.created.length} 条${data.skipped ? `，跳过重复 ${data.skipped} 条` : ""}`,
      );
      setCandidates([]);
      setTask(null);
      setTaskId("");
      onCreated(data.created.map((item) => item.id));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setCreating(false);
    }
  }

  const blocked = task && task.status !== "running" && task.status !== "completed";
  const needsBrowser =
    blocked && (task?.result_status === "needs_login" || task?.result_status === "needs_verification");

  return (
    <div className="experience-workspace">
      <h1 className="sr-only">面经采集</h1>
      {!modelConfigured && (
        <div className="iv-asr-banner" role="status">
          <Icon name="settings" size={16} />
          <span>面经分析需要先绑定「分析」模型。</span>
          <button className="text-button" onClick={onConfigureModel}>
            去设置
          </button>
        </div>
      )}
      {!asrInstalled && <AsrBanner onOpenSystemSettings={onOpenSystemSettings} />}
      <div className="paper-panel experience-search">
        <div className="experience-search-row">
          <input
            className="text-input grow"
            placeholder="公司名 / 岗位 + 面经，如「字节跳动 后端 面经」"
            value={keyword}
            maxLength={100}
            onChange={(event) => setKeyword(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !searching) void runSearch();
            }}
          />
          <label className="tiny-label experience-limit">
            条数
            <input
              className="text-input"
              type="number"
              min={5}
              max={40}
              value={limit}
              onChange={(event) =>
                setLimit(Math.max(5, Math.min(40, Number(event.target.value) || 15)))
              }
            />
          </label>
          <label className="tiny-label experience-filter-toggle">
            <input
              type="checkbox"
              checked={preFilter}
              onChange={(event) => setPreFilter(event.target.checked)}
            />
            模型初筛
          </label>
          <Button
            className="button primary"
            busy={searching}
            disabled={!keyword.trim()}
            onClick={() => void runSearch()}
          >
            搜索
          </Button>
        </div>
        <p className="tiny-label muted">
          搜索会打开项目浏览器访问抖音；首次使用需在弹出的窗口登录抖音。
        </p>
        {searching && (
          <div className="experience-task-line">
            <span className="spinner" />
            <span>{task?.message || "正在打开抖音搜索…"}</span>
          </div>
        )}
        {!searching && blocked && task && (
          <div className="experience-task-line blocked">
            <span>{task.message}</span>
            {needsBrowser && (
              <Button
                className="button secondary"
                busy={opening}
                onClick={() => void openBrowser()}
              >
                <Icon name="globe" size={15} />
                打开浏览器登录抖音
              </Button>
            )}
          </div>
        )}
        {candidates.length > 0 && (
          <>
            <div className="experience-candidates">
              {candidates.map((item) => (
                <label
                  key={item.aweme_id}
                  className={`experience-candidate${selected.has(item.aweme_id) ? " active" : ""}`}
                >
                  <input
                    type="checkbox"
                    checked={selected.has(item.aweme_id)}
                    onChange={(event) => {
                      const next = new Set(selected);
                      if (event.target.checked) next.add(item.aweme_id);
                      else next.delete(item.aweme_id);
                      setSelected(next);
                    }}
                  />
                  <div className="experience-candidate-body">
                    <strong>
                      {item.recommended ? <span className="iv-recommended">荐</span> : null}
                      {item.kind === "note" ? <span className="iv-note-badge">图文</span> : null}
                      {item.url ? (
                        // 点链接只开原页面，不冒泡回 label 触发勾选
                        <a
                          className="experience-candidate-link"
                          href={item.url}
                          target="_blank"
                          rel="noreferrer"
                          title="打开抖音原页面核对内容（新标签页）"
                          onClick={(event) => event.stopPropagation()}
                        >
                          {item.title}
                        </a>
                      ) : (
                        item.title
                      )}
                    </strong>
                    <span className="tiny-label muted">
                      @{item.author || "未知"}
                      {item.duration_sec ? ` · ${durationText(item.duration_sec)}` : ""}
                      {item.digg_count ? ` · 赞 ${item.digg_count}` : ""}
                      {item.kind === "note" ? " · 无语音，仅简介分析" : ""}
                    </span>
                  </div>
                </label>
              ))}
            </div>
            <div className="experience-candidates-actions">
              <span className="tiny-label muted">已选 {selected.size} / {candidates.length}</span>
              <Button
                className="button primary"
                busy={creating}
                disabled={selected.size === 0}
                onClick={() => void saveSelected()}
              >
                加入面经库
              </Button>
            </div>
          </>
        )}
        {error && <div className="iv-error">{error}</div>}
      </div>
    </div>
  );
}

export function ExperienceDetail({
  id,
  asrInstalled,
  onOpenSystemSettings,
  onChanged,
  onDeleted,
}: {
  id: string;
  asrInstalled: boolean;
  onOpenSystemSettings: () => void;
  onChanged: () => void;
  onDeleted: (id: string) => void;
}) {
  const [experience, setExperience] = useState<Experience | null>(null);
  const [company, setCompany] = useState("");
  const [role, setRole] = useState("");
  const [runId, setRunId] = useState("");
  const [stage, setStage] = useState("");
  const [note, setNote] = useState("");
  const [live, setLive] = useState(""); // 流式中的 markdown 草稿（done 后由持久化版本接替）
  const [error, setError] = useState("");
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [confirmClearMedia, setConfirmClearMedia] = useState(false);
  const [savingMeta, setSavingMeta] = useState(false);
  const streamRef = useRef<EventSource | null>(null);

  const closeStream = useCallback(() => {
    streamRef.current?.close();
    streamRef.current = null;
    setRunId("");
    setStage("");
    setNote("");
    setLive("");
  }, []);

  // load 与 attach 相互引用：attach 经 loadRef 解环（事件 done 后重取详情）。
  const loadRef = useRef<() => Promise<void>>(async () => {});

  const attach = useCallback(
    (attachId: string) => {
      streamRef.current?.close();
      setRunId(attachId);
      setLive("");
      const source = openExperienceRunStream(attachId, (event, data) => {
        if (event === "progress") {
          setStage(String(data.stage ?? ""));
          if (data.note) setNote(String(data.note));
          if (data.stage === "transcribed") {
            setStage("");
            // 转写完成即刷新详情：原文面板立刻可对照，不用等 LLM 分析跑完。
            void loadRef.current();
          }
        } else if (event === "delta") {
          setLive((value) => value + String(data.text ?? ""));
        } else if (event === "done" || event === "error" || event === "cancelled") {
          closeStream();
          void loadRef.current();
          onChanged();
          if (event === "error") setError(String(data.message ?? "分析失败"));
        }
      });
      streamRef.current = source;
    },
    [closeStream, onChanged],
  );

  const load = useCallback(async () => {
    try {
      const detail = await getExperience(id);
      setExperience(detail.experience);
      setCompany(detail.experience.company);
      setRole(detail.experience.role);
      setError(detail.experience.error || "");
      // 后台仍在跑（切走再回来）：重连事件流续播，无需用户操作。
      if (detail.active_run && !detail.active_run.done && streamRef.current === null) {
        attach(detail.active_run.run_id);
      }
    } catch (err) {
      setError((err as Error).message);
    }
  }, [id, attach]);

  loadRef.current = load;

  useEffect(() => {
    setExperience(null);
    closeStream();
    void load();
    return closeStream;
  }, [id, closeStream, load]);

  async function startAnalyze() {
    setError("");
    try {
      const started = await analyzeExperience(id);
      attach(started.run_id);
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function cancelRun() {
    if (!runId) return;
    try {
      await cancelExperienceRun(runId);
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function saveMeta() {
    setSavingMeta(true);
    try {
      const data = await patchExperience(id, { company, role });
      setExperience(data.experience);
      toast("已保存，出题注入会按新公司/岗位匹配");
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSavingMeta(false);
    }
  }

  async function remove() {
    try {
      await deleteExperience(id);
      onDeleted(id);
    } catch (err) {
      setError((err as Error).message);
      setConfirmDelete(false);
    }
  }

  async function removeMedia() {
    try {
      const data = await deleteExperienceMedia(id);
      setExperience(data.experience);
      setConfirmClearMedia(false);
      toast("视频缓存已删除；重新分析会重新下载，逐字稿与分析结果不受影响");
    } catch (err) {
      setError((err as Error).message);
      setConfirmClearMedia(false);
    }
  }

  if (!experience) {
    return (
      <div className="experience-workspace">
        <div className="experience-loading">
          <span className="spinner" />
        </div>
      </div>
    );
  }

  const running = Boolean(runId);
  const analysis = experience.analysis?.markdown || "";

  return (
    <div className="experience-workspace">
      <div className="paper-panel experience-head">
        <div className="experience-head-top">
          <strong className="experience-title">{experience.title}</strong>
          <span className={`iv-status ${experience.status}`}>
            {experience.kind === "note" ? "图文 · " : ""}
            {EXPERIENCE_STATUS_NAMES[experience.status] || experience.status}
            {experience.mode === "brief" ? " · 简介版" : ""}
          </span>
        </div>
        <p className="tiny-label muted">
          @{experience.author || "未知"}
          {experience.duration_sec ? ` · ${durationText(experience.duration_sec)}` : ""}
          {experience.digg_count ? ` · 赞 ${experience.digg_count}` : ""}
          {experience.keyword ? ` · 关键词「${experience.keyword}」` : ""}
          {experience.asr_meta ? ` · 转写 ${experience.asr_meta.model}` : ""}
        </p>
        <div className="experience-meta-row">
          <label className="tiny-label">
            公司
            <input
              className="text-input"
              value={company}
              maxLength={200}
              placeholder="用于出题注入匹配"
              onChange={(event) => setCompany(event.target.value)}
            />
          </label>
          <label className="tiny-label">
            岗位
            <input
              className="text-input"
              value={role}
              maxLength={200}
              placeholder="如 后端开发"
              onChange={(event) => setRole(event.target.value)}
            />
          </label>
          <Button
            className="button secondary small"
            busy={savingMeta}
            disabled={running}
            onClick={() => void saveMeta()}
          >
            保存
          </Button>
          {experience.url && (
            <a className="text-button" href={experience.url} target="_blank" rel="noreferrer">
              原视频
            </a>
          )}
        </div>
        <div className="experience-actions">
          {running ? (
            <>
              <span className="experience-stage">
                <span className="spinner" />
                {EXPERIENCE_STAGE_NAMES[stage] || "处理中…"}
              </span>
              <Button className="button secondary small" onClick={() => void cancelRun()}>
                取消
              </Button>
            </>
          ) : (
            <>
              <Button
                className="button primary small"
                onClick={() => void startAnalyze()}
              >
                {experience.status === "done" ? "重新分析" : "开始分析"}
              </Button>
              <Button
                className="button secondary small"
                onClick={() => setConfirmDelete(true)}
              >
                删除
              </Button>
            </>
          )}
        </div>
        {experience.kind === "video" && experience.status === "done" && !experience.media_path && (
          <p className="tiny-label muted">
            该记录未保留视频缓存（默认转写成功即删）。在设置中心「语音识别
            (ASR)」开启「保留已下载的视频文件」后，分析新视频即可在本页预览与清理缓存。
          </p>
        )}
        {note && !running && <p className="tiny-label muted">{note}</p>}
        {error && <div className="iv-error">{error}</div>}
      </div>
      {!asrInstalled && <AsrBanner onOpenSystemSettings={onOpenSystemSettings} />}
      {experience.kind === "note" && (
        <div className="iv-asr-banner" role="status">
          <Icon name="book" size={16} />
          <span>
            这是<b>图文帖</b>（图片轮播，抖音上没有音频轨），永远不会有语音逐字稿——仅按标题与文案出简介版面经。
            要对照 ASR 逐字稿，请搜索并勾选<b>视频类</b>候选。
          </span>
        </div>
      )}
      {/* 已缓存视频：预览 + 手动删缓存（保留媒体开关开启时文件会留存） */}
      {experience.media_path && (
        <div className="paper-panel experience-preview">
          <div className="experience-preview-head">
            <h2 className="panel-title">
              已缓存视频
              {experience.media_bytes
                ? `（${(experience.media_bytes / 1048576).toFixed(1)}MB）`
                : ""}
            </h2>
            <Button
              className="button secondary small"
              disabled={running}
              onClick={() => setConfirmClearMedia(true)}
            >
              删除视频缓存
            </Button>
          </div>
          <video
            className="experience-preview-video"
            controls
            preload="none"
            src={`/api/experiences/${experience.id}/media`}
          />
        </div>
      )}
      {/* 素材原文常驻展示：判断 LLM 分析是否忠于素材的对照面。有转写=ASR 逐字稿
          （转写完成事件即时刷新进来，分析流式期间就能对照）；无转写=标题+简介。 */}
      {(experience.transcript || experience.desc) && (
        <div className="paper-panel experience-source">
          <h2 className="panel-title">
            {experience.transcript
              ? `素材原文 · ASR 逐字稿${experience.asr_meta ? `（${experience.asr_meta.model} · ${experience.asr_segments.length} 段）` : ""}`
              : experience.kind === "note"
                ? "素材原文 · 图文帖文案（无语音，仅此为分析依据）"
                : "素材原文 · 仅标题与简介（简介版）"}
          </h2>
          {!experience.transcript && experience.desc && (
            <p className="body-small experience-source-text">{experience.desc}</p>
          )}
          {experience.transcript && (
            <p className="body-small experience-source-text">{experience.transcript}</p>
          )}
        </div>
      )}
      {(live || analysis) && (
        <div className="paper-panel experience-analysis">
          <h2 className="panel-title">
            面经整理{experience.analysis?.mode === "brief" ? "（简介版）" : ""}
          </h2>
          <Markdown content={live || analysis} />
          {live && (
            <div className="iv-live-tail">
              <span className="iv-skeleton">
                <i />
              </span>
            </div>
          )}
        </div>
      )}
      {confirmDelete && (
        <ConfirmDialog
          danger
          title="删除面经"
          message="会同时删除已生成的面经整理与转写缓存，不可恢复。"
          confirmLabel="删除"
          onConfirm={() => {
            setConfirmDelete(false);
            void remove();
          }}
          onCancel={() => setConfirmDelete(false)}
        />
      )}
      {confirmClearMedia && (
        <ConfirmDialog
          title="删除视频缓存"
          message="下次分析需重新下载视频（约几十 MB）；逐字稿与分析结果不受影响。"
          confirmLabel="删除缓存"
          onConfirm={() => void removeMedia()}
          onCancel={() => setConfirmClearMedia(false)}
        />
      )}
    </div>
  );
}
