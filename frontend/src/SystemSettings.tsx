import { useCallback, useEffect, useRef, useState } from "react";
import { updateSystemSettings, useSystemSettings } from "./systemSettingsStore";
import {
  clearExperienceMediaCache,
  createBackup,
  date,
  deleteBackup,
  downloadAsrModel,
  downloadBackup,
  getAppliedSyncSchedule,
  getAsrStatus,
  getBackupStatus,
  getExperienceMediaCache,
  getSystemSettings,
  getTask,
  getTtsStatus,
  installAsr,
  installTts,
  listLlmChannels,
  restoreBackup,
  saveAppliedSyncSchedule,
  saveSystemSettings,
  synthesizeTts,
} from "./api";
import type {
  AgentLimits,
  AppliedSyncSchedule,
  AsrStatus,
  BackupStatus,
  ExperienceMediaCache,
  LlmChannel,
  SystemSettings as SystemSettingsPayload,
  TtsStatus,
} from "./api";
import { toast } from "./toast";
import { ConfirmDialog } from "./ConfirmDialog";
import { BaseModal } from "./BaseModal";
import { useBackendReload } from "./backendStatus";
import { registerDirtyGuard, unregisterDirtyGuard } from "./dirtyGuard";
import {
  listRecycleBin,
  purgeExpiredRecycle,
  purgeRecycleItem,
  restoreRecycleItem,
} from "./api";
import type { RecycleItem } from "./api";
import { Icon } from "./Icon";

const LIMIT_FIELDS: {
  key: keyof AgentLimits;
  label: string;
  help: string;
  min: number;
  max: number;
  unit: string;
}[] = [
  {
    key: "max_model_calls",
    label: "模型轮数上限",
    help: "一次回答最多进行多少轮模型调用，达到即收尾",
    min: 1,
    max: 200,
    unit: "轮",
  },
  {
    key: "max_tool_calls",
    label: "工具调用上限",
    help: "一次回答最多执行多少次工具（含 MCP）",
    min: 1,
    max: 300,
    unit: "次",
  },
  {
    key: "context_characters",
    label: "上下文字符上限",
    help: "工具结果累计占用上下文的额度，超出后不再执行新工具",
    min: 10000,
    max: 1000000,
    unit: "字符",
  },
  {
    key: "max_seconds",
    label: "执行时长上限",
    help: "一次回答的最长运行时间",
    min: 60,
    max: 7200,
    unit: "秒",
  },
];

const DEFAULT_LIMITS: AgentLimits = {
  max_model_calls: 60,
  max_tool_calls: 50,
  context_characters: 160000,
  max_seconds: 900,
};

const DISPLAY_MODES: {
  value: SystemSettingsPayload["chat_display_mode"];
  label: string;
  desc: string;
}[] = [
  {
    value: "merged",
    label: "合并显示",
    desc: "思维链聚成一段、工具汇总成「执行过程」折叠条，正文压轴",
  },
  {
    value: "sequential",
    label: "顺序显示",
    desc: "像 AI IDE：思维链、工具、正文按发生顺序穿插；思维链被打断即换新卡片",
  },
];

function formatSize(size: number) {
  if (size >= 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`;
  if (size >= 1024) return `${Math.round(size / 1024)} KB`;
  return `${size} B`;
}

// 数据备份（2026-11-18）：在线快照 → zip 存 .data/backups（保留最近 10 份）；
// 恢复前自动落「恢复前」安全备份，选错也能退回。浏览器工作目录可再生，不入备份。
// 每日自动备份（2026-12-05）：应用运行期间当天没备份过就自动落一份，此处开关。
function BackupPanel() {
  const [status, setStatus] = useState<BackupStatus | null>(null);
  const [autoDaily, setAutoDaily] = useState<boolean | null>(null);
  const [autoPrune, setAutoPrune] = useState<boolean | null>(null);
  const [autoAnalyze, setAutoAnalyze] = useState<boolean | null>(null);
  const [autoResearch, setAutoResearch] = useState<boolean | null>(null);
  const [busy, setBusy] = useState("");
  const [pendingRestore, setPendingRestore] = useState<{ file: File } | null>(
    null,
  );
  const fileInput = useRef<HTMLInputElement | null>(null);

  async function load() {
    try {
      setStatus(await getBackupStatus());
    } catch {
      /* 面板失败不阻塞其他设置 */
    }
    try {
      const settings = await getSystemSettings();
      setAutoDaily(settings.backup_auto_daily);
      setAutoPrune(settings.auto_prune_enabled);
      setAutoAnalyze(settings.auto_analyze_on_star);
      // 后端还没重启（不认识这个键）时为 null：开关置灰，而不是显示成「关」让人去点、再吃一个 422。
      setAutoResearch(
        typeof settings.auto_research_on_star === "boolean"
          ? settings.auto_research_on_star
          : null,
      );
    } catch {
      /* 设置读取失败不阻塞备份面板 */
    }
  }
  useEffect(() => {
    void load();
  }, []);
  // 后端恢复后重读（批次 3）：断连期间读不到的开关会一直显示成未知状态
  useBackendReload(() => void load());

  async function toggleSetting(patch: Partial<SystemSettingsPayload>, rollback: () => void) {
    try {
      const settings = await getSystemSettings();
      await saveSystemSettings({ ...settings, ...patch });
    } catch (err) {
      rollback();
      toast((err as Error).message, "error");
    }
  }

  function toggleAutoDaily(next: boolean) {
    const previous = autoDaily;
    setAutoDaily(next); // 乐观更新，失败回滚
    void toggleSetting({ backup_auto_daily: next }, () => setAutoDaily(previous));
  }

  function toggleAutoPrune(next: boolean) {
    const previous = autoPrune;
    setAutoPrune(next);
    void toggleSetting({ auto_prune_enabled: next }, () => setAutoPrune(previous));
  }

  function toggleAutoAnalyze(next: boolean) {
    const previous = autoAnalyze;
    setAutoAnalyze(next);
    void toggleSetting({ auto_analyze_on_star: next }, () => setAutoAnalyze(previous));
  }

  function toggleAutoResearch(next: boolean) {
    const previous = autoResearch;
    setAutoResearch(next);
    void toggleSetting({ auto_research_on_star: next }, () => setAutoResearch(previous));
  }

  function backupNow() {
    setBusy("create");
    void createBackup()
      .then((result) => {
        toast(`已备份：${result.backup.name}`);
        return load();
      })
      .catch((err: Error) => toast(err.message, "error"))
      .finally(() => setBusy(""));
  }

  function remove(id: string, name: string) {
    setBusy(`delete-${id}`);
    void deleteBackup(id)
      .then(() => {
        toast(`已删除 ${name}`);
        return load();
      })
      .catch((err: Error) => toast(err.message, "error"))
      .finally(() => setBusy(""));
  }

  function pickRestore(event: {
    target: { files: FileList | null; value: string };
  }) {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (file) setPendingRestore({ file });
  }

  function runRestore() {
    if (!pendingRestore) return;
    setBusy("restore");
    void restoreBackup(pendingRestore.file)
      .then((result) => {
        toast(
          `已恢复（${result.jobs} 份岗位、${result.evidence} 条证据）；已自动留存恢复前备份 ${result.safety_backup}，建议刷新页面。`,
          "notice",
          false,
          { label: "刷新页面", onClick: () => window.location.reload() },
        );
        setPendingRestore(null);
        return load();
      })
      .catch((err: Error) => toast(err.message, "error"))
      .finally(() => setBusy(""));
  }

  const last = status?.last_backup_at
    ? `最近备份 ${date(status.last_backup_at)}${status.days_since !== null ? ` · ${status.days_since < 1 ? "不到 1 天前" : `${Math.floor(status.days_since)} 天前`}` : ""}`
    : "还没有备份过";
  return (
    <div className="paper-panel system-panel" aria-label="数据备份">
      <div className="section-heading">
        <div>
          <h2>数据备份与恢复</h2>
          <p className="body-small muted">
            岗位、证据、报告与对话都在本机一个数据库文件里。备份打包成 zip
            存在数据目录的 backups 文件夹（保留最近 {status?.retention ?? 10}{" "}
            份），可下载另行保管；恢复会整体替换当前数据，并先自动留存一份「恢复前」备份。
          </p>
        </div>
      </div>
      <div className="backup-actions">
        <span className="body-small muted">{last}</span>
        <div className="backup-action-buttons">
          <label
            className="body-small muted"
            style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
            title="应用运行期间每 30 分钟检查一次，当天还没备份过就自动落一份；手动备份同样计入当天"
          >
            <input
              type="checkbox"
              checked={autoDaily === true}
              disabled={autoDaily === null || Boolean(busy)}
              onChange={(event) => void toggleAutoDaily(event.target.checked)}
            />
            每日自动备份
          </label>
          <label
            className="body-small muted"
            style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
            title="启动时删除超过 90 天的终态任务记录（已完成/被限流/跳过等噪声）；失败、待登录、待验证的任务全量保留；Agent 运行快照只留最近 100 条"
          >
            <input
              type="checkbox"
              checked={autoPrune === true}
              disabled={autoPrune === null || Boolean(busy)}
              onChange={(event) => void toggleAutoPrune(event.target.checked)}
            />
            清理 90 天前的任务记录
          </label>
          <label
            className="body-small muted"
            style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
            title="新收藏的岗位自动后台发起适配评估（批次 2）：仅完整 JD 且已绑定分析模型时触发，每日上限 20 份；关闭后退回手动评估"
          >
            <input
              type="checkbox"
              checked={autoAnalyze === true}
              disabled={autoAnalyze === null || Boolean(busy)}
              onChange={(event) => void toggleAutoAnalyze(event.target.checked)}
            />
            标星即评估（收藏后自动出适配分）
          </label>
          <label
            className="body-small muted"
            style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
            title="新收藏、新标记已投递的岗位，后台自动为这家公司补齐求职参考（多平台检索、快查公开页、信号采集后重算）；打开详情时参考已经在。本地层先算、浏览器步骤排队；每小时最多 6 家、每天 30 家，7 天内检索过的公司不重复访问外部站点。关闭后退回手动「一键完备」"
          >
            <input
              type="checkbox"
              checked={autoResearch === true}
              disabled={autoResearch === null || Boolean(busy)}
              onChange={(event) => void toggleAutoResearch(event.target.checked)}
            />
            标星即补齐求职参考（后台自动备好）
          </label>
          <button
            type="button"
            className="button secondary"
            disabled={Boolean(busy)}
            onClick={backupNow}
          >
            {busy === "create" ? "正在备份…" : "立即备份"}
          </button>
          <button
            type="button"
            className="button secondary"
            disabled={Boolean(busy)}
            onClick={() => fileInput.current?.click()}
          >
            从备份恢复…
          </button>
          <input
            ref={fileInput}
            type="file"
            accept=".zip"
            className="sr-only"
            aria-label="选择备份包"
            onChange={pickRestore}
          />
        </div>
      </div>
      {status && status.backups.length > 0 && (
        <ul className="backup-list">
          {status.backups.map((item) => (
            <li key={item.id}>
              <div className="backup-item-name">
                <span>{item.name}</span>
                {item.pre_restore && (
                  <span className="tiny-label">恢复前安全备份</span>
                )}
              </div>
              <span className="tiny-label">
                {formatSize(item.size)} · {date(item.created_at)}
              </span>
              <span className="backup-item-actions">
                <button
                  type="button"
                  className="text-button"
                  disabled={Boolean(busy)}
                  onClick={() => void downloadBackup(item)}
                >
                  下载
                </button>
                <button
                  type="button"
                  className="text-button danger-text"
                  disabled={Boolean(busy)}
                  onClick={() => remove(item.id, item.name)}
                >
                  删除
                </button>
              </span>
            </li>
          ))}
        </ul>
      )}
      {pendingRestore && (
        <BaseModal
          labelledBy="restore-title"
          onClose={() => setPendingRestore(null)}
          busy={Boolean(busy)}
        >
            <div className="section-heading">
              <div>
                <h2 id="restore-title">确认恢复备份</h2>
              </div>
              <button
                className="icon-button"
                aria-label="关闭弹窗"
                onClick={() => setPendingRestore(null)}
                disabled={Boolean(busy)}
              >
                <Icon name="close" />
              </button>
            </div>
            <p>
              将用 <b>{pendingRestore.file.name}</b>（
              {formatSize(pendingRestore.file.size)}
              ）整体替换当前全部数据。恢复前会自动留存一份「恢复前」备份，误选也能退回。恢复完成后建议刷新页面。
            </p>
            <div className="modal-actions">
              <button
                type="button"
                className="button secondary"
                onClick={() => setPendingRestore(null)}
                disabled={Boolean(busy)}
              >
                取消
              </button>
              <button
                type="button"
                className="button danger"
                disabled={Boolean(busy)}
                onClick={runRestore}
              >
                {busy === "restore" ? "正在恢复…" : "确认恢复"}
              </button>
            </div>
        </BaseModal>
      )}
    </div>
  );
}

// 回收站（2026-12-06 批次 3 G3）：四类内容资产删除后有 30 天后悔期；
// 这里给清单、恢复与彻底删除（内容资产级联大，走 ConfirmDialog 写明后果）。
const RECYCLE_KIND_LABELS: Record<RecycleItem["kind"], string> = {
  interview_session: "模拟面试场次",
  interview_transcript: "面试逐字稿",
  interview_experience: "面经",
  profile_entry: "资料条目",
};

function RecycleBinPanel() {
  const [items, setItems] = useState<RecycleItem[] | null>(null);
  const [retentionDays, setRetentionDays] = useState(30);
  const [busy, setBusy] = useState("");
  const [confirmPurge, setConfirmPurge] = useState<RecycleItem | null>(null);
  const [confirmClear, setConfirmClear] = useState(false);

  const load = useCallback(async () => {
    try {
      const data = await listRecycleBin();
      setItems(data.items);
      setRetentionDays(data.retention_days);
    } catch {
      setItems([]);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  // 后端恢复后重读（批次 3）：断连期间回收站会显示成「空的」，实际条目都还在
  useBackendReload(load);

  function run(key: string, action: () => Promise<void>) {
    setBusy(key);
    void action()
      .catch((err: Error) => toast(err.message, "error"))
      .finally(() => setBusy(""));
  }

  const expiredCount =
    items?.filter((item) => {
      const at = new Date(item.deleted_at).getTime();
      return Number.isFinite(at) && Date.now() - at > retentionDays * 86400_000;
    }).length ?? 0;

  return (
    <div className="paper-panel settings-section">
      <div className="section-heading">
        <div>
          <h2>回收站</h2>
          <p className="body-small muted">
            删除的场次 / 逐字稿 / 面经 / 资料条目在这里保留 {retentionDays}{" "}
            天，可恢复；超期自动彻底删除。
          </p>
        </div>
        {items && items.length > 0 && (
          <button
            type="button"
            className="button secondary small"
            disabled={Boolean(busy)}
            title={expiredCount ? `其中 ${expiredCount} 条已超期，立即彻底删除` : "没有已超期的条目"}
            onClick={() => setConfirmClear(true)}
          >
            清空已过期{expiredCount ? `（${expiredCount}）` : ""}
          </button>
        )}
      </div>
      {items === null ? (
        <div className="loading-state">
          <span className="spinner" />
          正在读取回收站…
        </div>
      ) : items.length === 0 ? (
        <p className="tiny-label">回收站是空的。</p>
      ) : (
        <ul className="backup-list">
          {items.map((item) => (
            <li key={`${item.kind}-${item.id}`}>
              <div className="backup-item-name">
                <span>{item.title || "未命名"}</span>
                <span className="tiny-label">
                  {RECYCLE_KIND_LABELS[item.kind]}
                </span>
              </div>
              <span className="tiny-label">{date(item.deleted_at)} 删除</span>
              <span className="backup-item-actions">
                <button
                  type="button"
                  className="text-button"
                  disabled={Boolean(busy)}
                  onClick={() =>
                    run(`restore-${item.id}`, async () => {
                      await restoreRecycleItem(item.kind, item.id);
                      toast("已恢复");
                      await load();
                    })
                  }
                >
                  恢复
                </button>
                <button
                  type="button"
                  className="text-button danger-text"
                  disabled={Boolean(busy)}
                  onClick={() => setConfirmPurge(item)}
                >
                  彻底删除
                </button>
              </span>
            </li>
          ))}
        </ul>
      )}
      {confirmPurge && (
        <ConfirmDialog
          title="彻底删除这条内容？"
          message={`「${confirmPurge.title || "未命名"}」（${RECYCLE_KIND_LABELS[confirmPurge.kind]}）将连同其对话 / 报告 / 归因等连带记录一并永久删除，此操作不可撤销。`}
          confirmLabel="彻底删除"
          danger
          busy={Boolean(busy)}
          onCancel={() => setConfirmPurge(null)}
          onConfirm={() => {
            const target = confirmPurge;
            setConfirmPurge(null);
            run(`purge-${target.id}`, async () => {
              await purgeRecycleItem(target.kind, target.id);
              toast("已彻底删除");
              await load();
            });
          }}
        />
      )}
      {confirmClear && (
        <ConfirmDialog
          title="清空已超期的回收站条目？"
          message={`超过 ${retentionDays} 天的软删条目将连同连带记录一并永久删除，此操作不可撤销。`}
          confirmLabel="清空已过期"
          danger
          busy={Boolean(busy)}
          onCancel={() => setConfirmClear(false)}
          onConfirm={() => {
            setConfirmClear(false);
            run("purge-expired", async () => {
              const result = await purgeExpiredRecycle();
              toast(result.purged ? `已彻底删除 ${result.purged} 条` : "没有已超期的条目");
              await load();
            });
          }}
        />
      )}
    </div>
  );
}

// Boss 投递记录定时同步（2026-11-24）：开关 + 周期 + 时间点，改动即存；下次 / 上次同步由后端按本机时间算好。
// 与收藏页「同步 Boss 投递」是同一条通路，这里只决定「什么时候跑」。
const SYNC_NEEDS_ATTENTION = new Set([
  "needs_login",
  "needs_verification",
  "failed",
  "backoff",
]);

function clockLabel(iso: string) {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  const day = (value: Date) =>
    `${value.getFullYear()}-${value.getMonth() + 1}-${value.getDate()}`;
  const now = new Date();
  const clock = `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
  if (day(at) === day(now)) return `今天 ${clock}`;
  if (day(at) === day(new Date(now.getTime() + 24 * 3600 * 1000)))
    return `明天 ${clock}`;
  return `${at.getMonth() + 1}月${at.getDate()}日 ${clock}`;
}

function AppliedSyncPanel() {
  const [schedule, setSchedule] = useState<AppliedSyncSchedule | null>(null);
  const [timeDraft, setTimeDraft] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setTimeDraft(schedule?.time || "");
  }, [schedule?.time]);
  // 到点后「下次 / 上次同步」要跟着变：每分钟拉一次，面板卸载即停。
  useEffect(() => {
    let active = true;
    const refresh = () =>
      getAppliedSyncSchedule()
        .then((next) => {
          if (active) setSchedule(next);
        })
        .catch(() => {
          /* 面板失败不阻塞其他设置 */
        });
    void refresh();
    const timer = window.setInterval(() => void refresh(), 60000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, []);

  async function save(
    patch: Partial<Pick<AppliedSyncSchedule, "enabled" | "period" | "time">>,
  ) {
    if (!schedule || busy) return;
    const previous = schedule;
    setSchedule({ ...schedule, ...patch });
    setBusy(true);
    try {
      setSchedule(
        await saveAppliedSyncSchedule({
          enabled: previous.enabled,
          period: previous.period,
          time: previous.time,
          ...patch,
        }),
      );
    } catch (error) {
      setSchedule(previous);
      toast((error as Error).message || "设置保存失败，请稍后重试", "error");
    } finally {
      setBusy(false);
    }
  }

  // 时间点是逐字输入的，不能每敲一下就保存（每次保存都会重排下一次同步）：失焦且格式完整才提交。
  function commitTime() {
    if (
      schedule &&
      /^\d{2}:\d{2}$/.test(timeDraft) &&
      timeDraft !== schedule.time
    )
      void save({ time: timeDraft });
    else setTimeDraft(schedule?.time || "");
  }

  const hourly =
    schedule?.periods.find((item) => item.value === schedule.period)?.hourly ??
    false;
  const last = schedule?.last;
  const needsAttention = Boolean(last && SYNC_NEEDS_ATTENTION.has(last.status));
  return (
    <div className="paper-panel system-panel" aria-label="Boss 投递自动同步">
      <div className="section-heading">
        <div>
          <h2>Boss 投递自动同步</h2>
          <p className="body-small muted">
            到点自动读取 Boss「已投递」，把库里的岗位标为已投递（投递时间取 Boss
            记录）；与收藏页的「同步 Boss 投递」是同一条通路。JobScope
            运行期间生效，错过的同步在恢复后补跑一次。
          </p>
        </div>
      </div>
      <label className="agent-checkbox system-reasoning-toggle">
        <input
          type="checkbox"
          checked={Boolean(schedule?.enabled)}
          disabled={!schedule || busy}
          onChange={(event) => void save({ enabled: event.target.checked })}
        />
        <span>
          定时同步{" "}
          <span className="muted">
            项目浏览器没开时会自动打开；Boss
            登录失效时会把页面留给你处理，下个周期再试
          </span>
        </span>
      </label>
      {schedule?.enabled && (
        <div className="system-limits-grid">
          <div className="system-limit-field">
            <label className="field-label" htmlFor="applied-sync-period">
              同步周期
            </label>
            <select
              id="applied-sync-period"
              value={schedule.period}
              disabled={busy}
              onChange={(event) => void save({ period: event.target.value })}
            >
              {schedule.periods.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </div>
          {!hourly && (
            <div className="system-limit-field">
              <label className="field-label" htmlFor="applied-sync-time">
                时间点
              </label>
              <input
                id="applied-sync-time"
                type="time"
                value={timeDraft}
                disabled={busy}
                onChange={(event) => setTimeDraft(event.target.value)}
                onBlur={commitTime}
              />
            </div>
          )}
        </div>
      )}
      {schedule?.enabled && (
        <p className="body-small muted" role="status">
          {schedule.overdue
            ? "已到同步时间，即将同步"
            : schedule.next_run_at
              ? `下次同步 ${clockLabel(schedule.next_run_at)}`
              : ""}
          {last ? (
            <>
              {" "}
              · 上次自动同步 {date(last.at)}：
              <span className={needsAttention ? "danger-text" : undefined}>
                {last.message}
              </span>
            </>
          ) : (
            " · 还没有自动同步过"
          )}
        </p>
      )}
    </div>
  );
}

export function SystemSettings() {
  const settings = useSystemSettings();
  const [limits, setLimits] = useState<AgentLimits>(settings.agent_limits);
  const [savingLimits, setSavingLimits] = useState(false);
  // 对话备用渠道（2026-11-25）：529 连续过载时 Agent 自动降级到的渠道；空=不降级。
  const [channels, setChannels] = useState<LlmChannel[]>([]);
  const [fallbackChannel, setFallbackChannel] = useState(
    settings.agent_fallback_channel,
  );
  useEffect(() => {
    setLimits(settings.agent_limits);
  }, [settings.agent_limits]);
  useEffect(() => {
    setFallbackChannel(settings.agent_fallback_channel);
  }, [settings.agent_fallback_channel]);
  useEffect(() => {
    void listLlmChannels()
      .then((res) => setChannels(res.channels))
      .catch(() => {
        /* 渠道列表失败不阻塞设置页 */
      });
  }, []);
  const limitsDirty =
    JSON.stringify(limits) !== JSON.stringify(settings.agent_limits);
  // 未保存守卫（批次 3 D10）：执行限额草稿脏态时切视图先确认。
  useEffect(() => {
    registerDirtyGuard("system-limits", () => limitsDirty);
    return () => unregisterDirtyGuard("system-limits");
  }, [limitsDirty]);

  function pickFallbackChannel(value: string) {
    setFallbackChannel(value);
    void updateSystemSettings({ agent_fallback_channel: value })
      .then(() =>
        toast(
          value
            ? "对话备用渠道已保存：连续过载时自动切换"
            : "对话备用渠道已停用",
        ),
      )
      .catch((err) => {
        setFallbackChannel(settings.agent_fallback_channel);
        toast((err as Error).message || "设置保存失败，请稍后重试", "error");
      });
  }

  function pickMode(mode: SystemSettingsPayload["chat_display_mode"]) {
    if (settings.chat_display_mode === mode) return;
    void updateSystemSettings({ chat_display_mode: mode })
      .then(() =>
        toast(
          `已切换为「${mode === "sequential" ? "顺序显示" : "合并显示"}」，新对话即时生效`,
        ),
      )
      .catch((err) =>
        toast((err as Error).message || "设置保存失败，请稍后重试", "error"),
      );
  }

  function toggleReasoning(value: boolean) {
    void updateSystemSettings({ show_reasoning: value }).catch((err) =>
      toast((err as Error).message || "设置保存失败，请稍后重试", "error"),
    );
  }

  async function saveLimits() {
    setSavingLimits(true);
    try {
      const saved = await updateSystemSettings({ agent_limits: limits });
      setLimits(saved.agent_limits);
      toast("Agent 执行限额已保存，下一次提问生效");
    } catch (err) {
      toast((err as Error).message || "设置保存失败，请稍后重试", "error");
    } finally {
      setSavingLimits(false);
    }
  }

  return (
    <section className="system-settings" aria-label="系统设置">
      <div className="paper-panel system-panel">
        <div className="section-heading">
          <div>
            <h2>聊天显示</h2>
          </div>
        </div>
        <div
          className="mode-picks display-mode-picks"
          role="group"
          aria-label="聊天显示模式"
        >
          {DISPLAY_MODES.map((mode) => (
            <button
              type="button"
              key={mode.value}
              aria-pressed={settings.chat_display_mode === mode.value}
              onClick={() => pickMode(mode.value)}
            >
              <strong>{mode.label}</strong>
              <span>{mode.desc}</span>
            </button>
          ))}
        </div>
        <label className="agent-checkbox system-reasoning-toggle">
          <input
            type="checkbox"
            checked={settings.show_reasoning}
            onChange={(event) => toggleReasoning(event.target.checked)}
          />
          <span>
            显示思维链{" "}
            <span className="muted">
              关闭后对话不再展示「思考过程」内容；输入框旁的开关与此处同步
            </span>
          </span>
        </label>
      </div>

      <div className="paper-panel system-panel">
        <div className="section-heading">
          <div>
            <h2>Agent 执行限额</h2>
            <p className="body-small muted">
              防止单次回答无休止调用；多步浏览器类任务可以调高。保存后对下一次提问生效。
            </p>
          </div>
        </div>
        <div className="system-limits-grid">
          {LIMIT_FIELDS.map((field) => (
            <div className="system-limit-field" key={field.key}>
              <label className="field-label" htmlFor={`limit-${field.key}`}>
                {field.label} <span className="muted">{field.unit}</span>
              </label>
              <input
                id={`limit-${field.key}`}
                type="number"
                inputMode="numeric"
                min={field.min}
                max={field.max}
                value={limits[field.key]}
                onChange={(event) =>
                  setLimits((current) => ({
                    ...current,
                    [field.key]: Math.max(
                      field.min,
                      Math.min(
                        field.max,
                        Number(event.target.value) || field.min,
                      ),
                    ),
                  }))
                }
              />
              <p className="field-help">
                {field.help} · 允许 {field.min.toLocaleString()}–
                {field.max.toLocaleString()}
              </p>
            </div>
          ))}
        </div>
        <div className="model-settings-actions system-limits-actions">
          <span className="body-small muted">
            {limitsDirty ? "有未保存的更改" : "与已保存设置一致"}
          </span>
          <button
            type="button"
            className="button secondary"
            disabled={
              !limitsDirty &&
              JSON.stringify(settings.agent_limits) ===
                JSON.stringify(DEFAULT_LIMITS)
            }
            onClick={() => setLimits({ ...DEFAULT_LIMITS })}
          >
            恢复默认
          </button>
          <button
            type="button"
            className="button primary"
            disabled={!limitsDirty || savingLimits}
            onClick={() => void saveLimits()}
          >
            {savingLimits ? "正在保存…" : "保存限额"}
          </button>
        </div>
        <div className="system-limit-field system-fallback-field">
          <label className="field-label" htmlFor="agent-fallback-channel">
            对话备用渠道
          </label>
          <select
            id="agent-fallback-channel"
            value={fallbackChannel}
            onChange={(event) => pickFallbackChannel(event.target.value)}
          >
            <option value="">不降级（默认）</option>
            {channels.map((channel) => (
              <option key={channel.id} value={channel.id}>
                {channel.name || channel.model}（{channel.model}）
              </option>
            ))}
          </select>
          <p className="field-help">
            当前对话渠道连续过载（529）退避无效时，自动切换到该渠道完成本轮回答，切换在「执行过程」可见；留空则不降级。选择后立即生效。
          </p>
        </div>
      </div>

      <AppliedSyncPanel />

      <TtsPanel />

      <AsrPanel />

      <BackupPanel />

      <RecycleBinPanel />
    </section>
  );
}

// 语音识别（ASR）面板（2026-11-29 面经）：faster-whisper 是可选依赖——安装与模型
// 下载都由用户在此显式触发（轻量化承诺：不装不影响任何其他功能），档位与媒体
// 保留写进系统设置键值。安装/下载是分钟级耗时，走后台任务 + 轮询。
function AsrPanel() {
  const settings = useSystemSettings();
  const [status, setStatus] = useState<AsrStatus | null>(null);
  const [taskId, setTaskId] = useState("");
  const [taskMessage, setTaskMessage] = useState("");
  const [busy, setBusy] = useState<"install" | "download" | null>(null);
  const [mediaCache, setMediaCache] = useState<ExperienceMediaCache | null>(null);
  const [confirmClearCache, setConfirmClearCache] = useState(false);

  useEffect(() => {
    let active = true;
    getAsrStatus()
      .then((next) => {
        if (active) setStatus(next);
      })
      .catch(() => {
        /* 状态拉取失败不阻塞其他设置 */
      });
    // 媒体缓存是磁盘上的活文件（保留媒体开关开启时会积累），进面板就刷新一次。
    getExperienceMediaCache()
      .then((next) => {
        if (active) setMediaCache(next);
      })
      .catch(() => {
        /* 同上 */
      });
    return () => {
      active = false;
    };
  }, []);

  // 安装/下载任务轮询：终态即刷新状态探测（装完模型目录/依赖可用性都变了）。
  useEffect(() => {
    if (!taskId) return;
    let stopped = false;
    const timer = window.setInterval(async () => {
      try {
        const data = await getTask(taskId);
        if (stopped) return;
        setTaskMessage(data.task.message);
        if (data.task.status !== "running") {
          window.clearInterval(timer);
          setBusy(null);
          setTaskId("");
          if (data.task.status === "completed") toast(data.task.message || "完成");
          else toast(data.task.message || "未完成，请查看日志", "error");
          const next = await getAsrStatus();
          if (!stopped) setStatus(next);
        }
      } catch {
        /* 单次轮询失败忽略 */
      }
    }, 1500);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [taskId]);

  async function startInstall() {
    setBusy("install");
    setTaskMessage("正在安装 faster-whisper…");
    try {
      const started = await installAsr();
      if (started.already) {
        setBusy(null);
        setTaskMessage("");
        toast("faster-whisper 已安装");
        setStatus(await getAsrStatus());
        return;
      }
      setTaskId(started.task_id);
    } catch (error) {
      setBusy(null);
      setTaskMessage("");
      toast((error as Error).message || "安装失败", "error");
    }
  }

  async function startDownload() {
    setBusy("download");
    setTaskMessage(`正在下载 ${settings.asr_model} 模型…`);
    try {
      const started = await downloadAsrModel(settings.asr_model);
      setTaskId(started.task_id);
    } catch (error) {
      setBusy(null);
      setTaskMessage("");
      toast((error as Error).message || "下载失败", "error");
    }
  }

  async function clearMediaCache() {
    try {
      const result = await clearExperienceMediaCache();
      toast(`已清空 ${result.cleared} 个视频缓存（释放 ${(result.bytes / 1048576).toFixed(1)}MB）`);
      setMediaCache(await getExperienceMediaCache());
    } catch (error) {
      toast((error as Error).message || "清理失败", "error");
    }
    setConfirmClearCache(false);
  }

  const configured = status?.sizes.find((item) => item.key === settings.asr_model);

  return (
    <div className="paper-panel system-panel" aria-label="语音识别 ASR">
      <div className="section-heading">
        <div>
          <h2>语音识别（ASR）</h2>
          <p className="body-small muted">
            面经功能的本地语音转写引擎（faster-whisper）。这是<b>可选组件</b>：
            项目保持轻量，不安装不影响任何其他功能——面领会退化为按视频标题与简介分析；
            安装后可解析视频语音，得到完整提问清单。模型缓存在项目目录
            <code>{status?.model_dir || " .models/asr "}</code>。
          </p>
        </div>
      </div>
      {status && !status.installed && (
        <div className="system-limit-field">
          <button
            type="button"
            className="button primary"
            disabled={busy !== null}
            onClick={() => void startInstall()}
          >
            {busy === "install" ? "正在安装…" : "一键安装 faster-whisper"}
          </button>
          <p className="field-help">
            安装到当前运行环境（pip），完成后无需重启即可使用；也可手动执行
            <code> pip install faster-whisper </code>后重启实例。
          </p>
        </div>
      )}
      {status?.installed && (
        <div className="system-limits-grid">
          <div className="system-limit-field">
            <label className="field-label">模型档位</label>
            <div className="asr-size-list" role="radiogroup" aria-label="模型档位">
              {status.sizes.map((item) => (
                <label
                  key={item.key}
                  className={`asr-size-item${settings.asr_model === item.key ? " active" : ""}`}
                >
                  <input
                    type="radio"
                    name="asr-model-size"
                    checked={settings.asr_model === item.key}
                    onChange={() =>
                      void updateSystemSettings({ asr_model: item.key }).catch(
                        (error) => toast((error as Error).message || "保存失败", "error"),
                      )
                    }
                  />
                  <span className="asr-size-body">
                    <strong>
                      {item.label}
                      <span className="tiny-label muted"> 约 {item.size_mb}MB</span>
                      {item.downloaded ? <span className="tiny-label"> · 已下载</span> : null}
                    </strong>
                    <span className="tiny-label muted">{item.note}</span>
                  </span>
                </label>
              ))}
            </div>
            {!configured?.downloaded && (
              <button
                type="button"
                className="button secondary"
                disabled={busy !== null}
                onClick={() => void startDownload()}
              >
                {busy === "download"
                  ? "正在下载…"
                  : `下载 ${settings.asr_model} 模型（约 ${configured?.size_mb ?? ""}MB）`}
              </button>
            )}
            <p className="field-help">
              档位在下次转写时生效；首次转写用到未下载的档位会自动下载到项目缓存目录。
            </p>
          </div>
          <div className="system-limit-field">
            <label className="agent-checkbox system-reasoning-toggle">
              <input
                type="checkbox"
                checked={settings.experience_keep_media}
                onChange={(event) =>
                  void updateSystemSettings({ experience_keep_media: event.target.checked }).catch(
                    (error) => toast((error as Error).message || "保存失败", "error"),
                  )
                }
              />
              <span>
                保留已下载的视频文件{" "}
                <span className="muted">默认转写成功即删以省空间；保留可免重下（占磁盘）</span>
              </span>
            </label>
            {mediaCache && (
              <div className="asr-media-cache">
                <p className="field-help">
                  当前缓存：{mediaCache.count} 个视频，共 {(mediaCache.bytes / 1048576).toFixed(1)}MB
                  （目录 <code>{mediaCache.dir}</code>）
                </p>
                <button
                  type="button"
                  className="button secondary"
                  disabled={mediaCache.count === 0}
                  onClick={() => setConfirmClearCache(true)}
                >
                  清空全部视频缓存
                </button>
              </div>
            )}
          </div>
        </div>
      )}
      {taskMessage && (
        <p className="body-small muted" role="status">
          {taskMessage}
        </p>
      )}
      {confirmClearCache && (
        <ConfirmDialog
          title="清空全部视频缓存"
          message="删除所有已下载的面经视频文件；逐字稿与分析结果不受影响，重新分析会重新下载。"
          confirmLabel="清空缓存"
          onConfirm={() => void clearMediaCache()}
          onCancel={() => setConfirmClearCache(false)}
        />
      )}
    </div>
  );
}

const TTS_RATES: { value: string; label: string }[] = [
  { value: "-20%", label: "0.8x（放慢）" },
  { value: "-10%", label: "0.9x（稍慢）" },
  { value: "+0%", label: "1.0x（标准）" },
  { value: "+10%", label: "1.1x（稍快）" },
  { value: "+20%", label: "1.2x（较快）" },
  { value: "+30%", label: "1.3x（快速）" },
];

// 语音合成（TTS）面板（2026-12-01）：模拟面试提问朗读与语音模式；默认 edge-tts。
function TtsPanel() {
  const settings = useSystemSettings();
  const [status, setStatus] = useState<TtsStatus | null>(null);
  const [taskId, setTaskId] = useState("");
  const [taskMessage, setTaskMessage] = useState("");
  const [installing, setInstalling] = useState(false);
  const [previewState, setPreviewState] = useState<"idle" | "loading" | "playing">("idle");
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const urlRef = useRef("");
  const abortRef = useRef<AbortController | null>(null);

  const stopPreview = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.src = "";
      audioRef.current = null;
    }
    if (urlRef.current) {
      URL.revokeObjectURL(urlRef.current);
      urlRef.current = "";
    }
    setPreviewState("idle");
  };

  useEffect(() => {
    let active = true;
    getTtsStatus()
      .then((next) => {
        if (active) setStatus(next);
      })
      .catch(() => {
        /* 状态拉取失败不阻塞其他设置 */
      });
    return () => {
      active = false;
      stopPreview();
    };
  }, []);

  useEffect(() => {
    if (!taskId) return;
    let stopped = false;
    const timer = window.setInterval(async () => {
      try {
        const data = await getTask(taskId);
        if (stopped) return;
        setTaskMessage(data.task.message);
        if (data.task.status !== "running") {
          window.clearInterval(timer);
          setInstalling(false);
          setTaskId("");
          if (data.task.status === "completed") toast(data.task.message || "安装完成");
          else toast(data.task.message || "未完成，请查看日志", "error");
          const next = await getTtsStatus();
          if (!stopped) setStatus(next);
        }
      } catch {
        /* 单次轮询失败忽略 */
      }
    }, 1500);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [taskId]);

  async function startInstall() {
    setInstalling(true);
    setTaskMessage("正在安装 edge-tts…");
    try {
      const started = await installTts();
      if (started.already) {
        setInstalling(false);
        setTaskMessage("");
        toast("edge-tts 已就绪");
        setStatus(await getTtsStatus());
        return;
      }
      setTaskId(started.task_id);
    } catch (error) {
      setInstalling(false);
      setTaskMessage("");
      toast((error as Error).message || "安装失败", "error");
    }
  }

  async function togglePreview() {
    if (previewState !== "idle") {
      stopPreview();
      return;
    }
    const controller = new AbortController();
    abortRef.current = controller;
    setPreviewState("loading");
    try {
      const blob = await synthesizeTts(
        {
          text: "你好，我是今天的面试官。请先用两分钟介绍一下你最近主导的一个核心项目。",
          engine: settings.tts_engine,
          voice: settings.tts_voice,
          rate: settings.tts_rate,
        },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      urlRef.current = url;
      const audio = new Audio(url);
      audioRef.current = audio;
      audio.onended = () => stopPreview();
      audio.onerror = () => {
        stopPreview();
        toast("音频播放失败", "error");
      };
      await audio.play();
      setPreviewState("playing");
    } catch (error) {
      if ((error as Error).name === "AbortError") return;
      stopPreview();
      toast((error as Error).message || "试听失败", "error");
    }
  }

  const currentEngine =
    status?.engines.find((item) => item.key === settings.tts_engine) ?? status?.engines[0];
  const voices = currentEngine?.voices ?? [];
  const rateKnown = TTS_RATES.some((item) => item.value === settings.tts_rate);

  return (
    <div className="paper-panel system-panel" aria-label="语音合成 TTS">
      <div className="section-heading">
        <div>
          <h2>语音合成（TTS）</h2>
          <p className="body-small muted">
            用于模拟面试的消息朗读与语音模式。默认接入 Edge TTS（微软神经语音），切换后即时生效。
          </p>
        </div>
      </div>
      {status && currentEngine && !currentEngine.installed && (
        <div className="system-limit-field">
          <button
            type="button"
            className="button primary"
            disabled={installing}
            onClick={() => void startInstall()}
          >
            {installing ? "正在安装…" : "一键安装 edge-tts"}
          </button>
          <p className="field-help">
            安装到当前运行环境（pip），完成后即可朗读面试提问。
          </p>
        </div>
      )}
      {(!status || currentEngine?.installed) && (
        <div className="system-limits-grid">
          <div className="system-limit-field">
            <label className="field-label" htmlFor="tts-engine-select">
              TTS 引擎
            </label>
            <select
              id="tts-engine-select"
              value={settings.tts_engine}
              onChange={(event) =>
                void updateSystemSettings({
                  tts_engine: event.target.value as SystemSettingsPayload["tts_engine"],
                })
                  .then(() => toast("TTS 引擎已更新"))
                  .catch((error) => toast((error as Error).message || "保存失败", "error"))
              }
            >
              {(status?.engines ?? [{ key: "edge-tts", label: "Edge TTS（微软神经语音）", note: "" }]).map(
                (item) => (
                  <option key={item.key} value={item.key}>
                    {item.label}
                  </option>
                ),
              )}
            </select>
            <p className="field-help">
              {currentEngine?.note || "在线神经语音合成，中文自然度高，需联网使用"}
            </p>
          </div>

          <div className="system-limit-field">
            <label className="field-label" htmlFor="tts-voice-select">
              面试官音色
            </label>
            <select
              id="tts-voice-select"
              value={settings.tts_voice}
              onChange={(event) => {
                stopPreview();
                void updateSystemSettings({ tts_voice: event.target.value })
                  .then(() => toast("面试官音色已保存"))
                  .catch((error) => toast((error as Error).message || "保存失败", "error"));
              }}
            >
              {voices.length ? (
                voices.map((voice) => (
                  <option key={voice.id} value={voice.id}>
                    {voice.label}
                  </option>
                ))
              ) : (
                <option value={settings.tts_voice}>{settings.tts_voice}</option>
              )}
            </select>
            <p className="field-help">模拟面试里所有朗读与语音模式共用该音色。</p>
          </div>

          <div className="system-limit-field">
            <label className="field-label" htmlFor="tts-rate-select">
              朗读语速
            </label>
            <select
              id="tts-rate-select"
              value={settings.tts_rate}
              onChange={(event) => {
                stopPreview();
                void updateSystemSettings({ tts_rate: event.target.value })
                  .then(() => toast("朗读语速已保存"))
                  .catch((error) => toast((error as Error).message || "保存失败", "error"));
              }}
            >
              {!rateKnown && <option value={settings.tts_rate}>{settings.tts_rate}</option>}
              {TTS_RATES.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
            <p className="field-help">压力面或节奏偏快时可调至 1.1x～1.2x。</p>
          </div>

          <div className="system-limit-field tts-preview-field">
            <label className="field-label">效果试听</label>
            <button
              type="button"
              className="button secondary"
              onClick={() => void togglePreview()}
            >
              <Icon name={previewState === "playing" ? "stop" : "volume"} size={15} />
              {previewState === "loading"
                ? "正在合成…"
                : previewState === "playing"
                  ? "停止试听"
                  : "试听当前音色"}
            </button>
            <p className="field-help">使用当前引擎、音色与语速合成一句标准开场白。</p>
          </div>
        </div>
      )}
      {taskMessage && (
        <p className="body-small muted" role="status">
          {taskMessage}
        </p>
      )}
    </div>
  );
}
