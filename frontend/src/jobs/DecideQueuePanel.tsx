import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, errorMessage, getDecideQueue } from "../api";
import type { DecideItem, DecideQueue } from "../api";
import { useBackendReload } from "../backendStatus";
import { LoadError } from "../ui";
import { toast } from "../toast";
import { trackedFeedback } from "../researchWatch";
import { Icon } from "../Icon";
import {
  DECIDE_LABELS,
  DecideCard,
  goFeedback,
  noteDecideSupport,
  openPosting,
  RESTART_HINT,
  sendDecision,
  undoDecision,
} from "./DecideCard";
import type { DecideVerdict, PostingState } from "./DecideCard";

// 今日概览的「待决策」面板（2026-12-12 易用性方案批次 7B）：独立加载的一块——有自己的骨架、
// 错误态与重试，不并进 /dashboard（粗排要逐条过几百个岗位的正文，不该拖慢今日页首屏）。
// 一次摆一盘（5 个），每个键都让岗位离开队列。处理过的卡**原地**变灰并带撤销，整盘处理完才
// 自动换下一盘：要是点完就抽走，下面的卡会在鼠标下方位移，连点时第二下会落到下一张卡的
// 「去投」上（会开新标签页）——位移只发生在用户没在点的时候。默认只看 BOSS直聘（方案 §7 的
// 裁决：非 boss 来源不进待决策、可一键显示）。

const PAGE_SIZE = 5;
const DEFAULT_LABEL = "只看 BOSS直聘";
// 整盘处理完后留一小会儿再换：让用户看到最后一张落下，而不是眼前一闪。
const NEXT_TRAY_DELAY_MS = 600;

export function DecideQueuePanel({
  lowPower,
  onOpenJob,
  onOpenQueue,
  onOpenProfile,
  onOpenResume,
  onChanged,
}: {
  // 最低功耗模式（静默 ≥4 天）：不摆卡片，只留一句可点的话——那本来就代表「不用管」。
  lowPower: boolean;
  onOpenJob: (id: string) => void;
  onOpenQueue: (sources: string) => void;
  onOpenProfile: () => void;
  onOpenResume: () => void;
  // 「去投」与它的撤销会改动收藏与管线：今日页其余面板（待跟进、统计）据此刷新。
  onChanged: () => void;
}) {
  // '' = 后端默认（只看 boss）；'all' = 全部来源。
  const [sources, setSources] = useState("");
  const [data, setData] = useState<DecideQueue | null>(null);
  const dataRef = useRef<DecideQueue | null>(null);
  const [error, setError] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  // 旧后端（端点 404）：不是故障，是前端先于后端生效——提示重启，不摆错误态。
  const [outdated, setOutdated] = useState(false);
  // 本盘里已经处理过的卡（岗位 id → 结论）：原地保留，换盘时清空。
  const [done, setDone] = useState<Record<string, DecideVerdict>>({});
  const [busyIds, setBusyIds] = useState<string[]>([]);
  const request = useRef(0);

  const load = useCallback(async () => {
    const token = ++request.current;
    // 已有旧内容时静默刷新（来源切换、后端恢复）：不退回骨架屏闪一下。
    if (dataRef.current) setRefreshing(true);
    try {
      const next = await getDecideQueue({ sources, limit: PAGE_SIZE });
      if (token !== request.current) return;
      dataRef.current = next;
      setData(next);
      setError("");
      setOutdated(false);
      noteDecideSupport(true);
    } catch (err) {
      if (token === request.current) {
        if (err instanceof ApiError && err.status === 404) {
          noteDecideSupport(false);
          setOutdated(true);
        }
        setError(errorMessage(err));
      }
    } finally {
      if (token === request.current) {
        setRefreshing(false);
        setLoaded(true);
      }
    }
  }, [sources]);
  useEffect(() => {
    void load();
  }, [load]);
  useBackendReload(load);

  // 整盘处理完 → 自动换下一盘（此刻用户没在点任何键，列表位移不会落到鼠标下面）。
  useEffect(() => {
    const items = dataRef.current?.items || [];
    if (items.length === 0) return;
    if (!items.every((item) => done[item.id])) return;
    const timer = window.setTimeout(() => {
      setDone({});
      void load();
    }, NEXT_TRAY_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [done, load]);

  const others = Object.entries(data?.counts || {}).reduce(
    (sum, [source, count]) =>
      source === "boss" || sources === "all" ? sum : sum + count,
    0,
  );

  function revert(id: string, verdict: DecideVerdict) {
    setDone((current) => {
      const next = { ...current };
      delete next[id];
      return next;
    });
    void undoDecision(id, verdict)
      .then(() => {
        void load();
        onChanged();
      })
      .catch((err) => toast(errorMessage(err), "error"));
  }

  function decide(item: DecideItem, verdict: DecideVerdict) {
    if (done[item.id] || busyIds.includes(item.id)) return;
    setBusyIds((current) => [...current, item.id]);
    // 新标签页必须在点击手势里同步开：等请求回来再开会被浏览器拦。
    const opened: PostingState =
      verdict === "go" ? openPosting(item.url) : "none";
    const days = dataRef.current?.snooze_days ?? 7;
    void sendDecision(item.id, verdict, days)
      .then((result) => {
        setDone((current) => ({ ...current, [item.id]: verdict }));
        const base =
          verdict === "go"
            ? goFeedback(opened)
            : verdict === "no"
              ? `已记下「${DECIDE_LABELS.no}」——档案与证据都还在`
              : `已记下「${DECIDE_LABELS.later}」，${days} 天后回到待决策`;
        // 去投会自动收藏：后端因此起了评估 / 补齐参考就如实说（批次 4 D）。
        toast(trackedFeedback(result, base), "notice", false, {
          label: "撤销",
          onClick: () => revert(item.id, verdict),
        });
        if (verdict === "go") onChanged();
      })
      .catch((err) => toast(errorMessage(err), "error"))
      .finally(() =>
        setBusyIds((current) => current.filter((id) => id !== item.id)),
      );
  }

  const panel = "paper-panel today-panel today-decide";

  if (!loaded)
    return (
      <section className={panel} aria-label="待决策" aria-busy="true">
        <h2 className="sr-only">待决策</h2>
        <div className="decide-skeleton" role="status">
          <span className="sr-only">正在读取待决策队列…</span>
          {[0, 1, 2, 3].map((index) => (
            <span key={index} className="decide-skeleton-card" />
          ))}
        </div>
      </section>
    );
  // 旧后端：整块换成一句重启提示（此时行内键也不露出，见 DecideCard 的能力位）。
  if (outdated && !data)
    return (
      <section className={panel} aria-label="待决策">
        <div className="section-heading">
          <div>
            <h2>待决策</h2>
          </div>
        </div>
        <p className="decide-hint" role="status">
          {RESTART_HINT}后启用。
        </p>
      </section>
    );
  // 什么都没加载到：错误态 + 重试（不显示成「待决策已清空」——那是谎报）。
  if (!data)
    return (
      <section className={panel} aria-label="待决策">
        <h2 className="sr-only">待决策</h2>
        <LoadError
          title="待决策队列没能加载出来"
          message={error}
          onRetry={() => void load()}
        />
      </section>
    );

  const { items, total } = data;
  // 没有偏好 / 没有简历时顺序只能按最近更新：如实说，并给出补齐入口（各只在缺的时候出现）。
  const hints: { text: string; label?: string; go?: () => void }[] = [];
  if (!data.resume_saved)
    hints.push({
      text: "还没有简历，匹配点只核对了偏好",
      label: "去上传简历",
      go: onOpenResume,
    });
  if (data.preference_count === 0)
    hints.push({
      text: "还没有求职偏好，顺序按最近更新排",
      label: "去写偏好",
      go: onOpenProfile,
    });

  return (
    <section className={panel} aria-label="待决策">
      <div className="section-heading">
        <div>
          <h2>
            待决策
            <span
              className="decide-count"
              title="当前来源口径下还在待决策的岗位数"
            >
              {total}
            </span>
          </h2>
          <p className="body-small muted">
            {lowPower
              ? "不急，节奏回来了再处理。"
              : "完整 JD、还没评估过的岗位。过一遍：去投 / 不投 / 稍后。"}
          </p>
        </div>
      </div>
      {/* 已有旧内容、只是刷新失败：保留内容，上方一条提示 + 重试 */}
      {error && (
        <LoadError compact message={error} onRetry={() => void load()} />
      )}
      {lowPower ? (
        <button
          type="button"
          className="text-button today-panel-link"
          onClick={() => onOpenQueue(sources)}
        >
          还有 {total} 个在等——去队列看一眼
          <Icon name="arrow" size={13} />
        </button>
      ) : total === 0 ? (
        <div className="inline-empty decide-empty">
          {sources !== "all" && others > 0
            ? `BOSS直聘的待决策已清空；其他来源还有 ${others} 个。`
            : "待决策已清空。新采集到的完整 JD 岗位会出现在这里。"}
        </div>
      ) : (
        <ul
          className={`decide-list${refreshing ? " refreshing" : ""}`}
          title="顺序：与偏好没有硬冲突的在前，其次匹配点多、最近更新的。只排不滤——没命中偏好的岗位照样列出，排在后面"
        >
          {items.map((item) => (
            <DecideCard
              key={item.id}
              item={item}
              snoozeDays={data.snooze_days}
              done={done[item.id]}
              busy={refreshing}
              working={busyIds.includes(item.id)}
              onDecide={decide}
              onUndo={revert}
              onOpen={(entry) => onOpenJob(entry.id)}
            />
          ))}
        </ul>
      )}
      {hints.map((hint) => (
        <p className="decide-hint" key={hint.text}>
          {hint.text}
          {hint.label && hint.go ? (
            <button type="button" className="text-button" onClick={hint.go}>
              {hint.label}
            </button>
          ) : null}
        </p>
      ))}
      {!lowPower && (
        <div className="decide-footer">
          <button
            type="button"
            className="text-button decide-source-toggle"
            disabled={refreshing}
            title={
              sources === "all"
                ? "只看 BOSS直聘的待决策"
                : others > 0
                  ? `其他来源还有 ${others} 个待决策（智联、前程无忧等），点一下一并显示`
                  : "其他来源没有待决策的岗位"
            }
            onClick={() => setSources(sources === "all" ? "" : "all")}
          >
            {sources === "all"
              ? DEFAULT_LABEL
              : others > 0
                ? `显示其他来源（+${others}）`
                : DEFAULT_LABEL}
          </button>
          <button
            type="button"
            className="text-button today-panel-link"
            onClick={() => onOpenQueue(sources)}
          >
            {total > items.length
              ? `还有 ${total - items.length} 个未显示 · 去队列处理全部`
              : "去队列处理全部"}
            <Icon name="arrow" size={13} />
          </button>
        </div>
      )}
    </section>
  );
}
