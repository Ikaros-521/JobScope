import type { DecideItem, Job } from "../api";
import { ApiError, getDecideQueue, patchJobs, safeUrl } from "../api";
import { Icon } from "../Icon";
import { sourceNames } from "../JobCard";

// 待决策卡（2026-12-12 易用性方案批次 7B，方案里 7C「一卡三键」与 7B 合并：卡就是队列的那一行）。
// 今日概览的待决策面板与岗位研究页的队列模式共用：三个键 + 三句核对过的事实，不摆 JD 正文。
// 「去投」不是「已投递」——投递发生在招聘站；这里标的是「意向」进管线（既有语义：设状态即
// 收藏、标星即评估），之后由 Boss 投递同步把状态推进过去。

// 后端能力位：dist 重建后前端先于后端生效（8765 的后端要重启才换代码）。旧后端没有
// /api/jobs/decide（落到 /api/jobs/{id} → 404），PATCH 也不认识 decide（422）——这些入口只在
// 新后端上露出，旧后端上提示重启。null = 还没探过。
let backendHasDecide: boolean | null = null;
export function decideSupported() {
  return backendHasDecide === true;
}
export function noteDecideSupport(ok: boolean) {
  backendHasDecide = ok;
}
export async function probeDecideSupport() {
  if (backendHasDecide !== null) return backendHasDecide;
  try {
    await getDecideQueue({ limit: 1 });
    backendHasDecide = true;
  } catch (err) {
    // 只有「端点不存在」才算旧后端；网络断 / 超时不下结论，照常走错误提示。
    if (err instanceof ApiError && err.status === 404) backendHasDecide = false;
  }
  return backendHasDecide;
}
export const RESTART_HINT =
  "本地服务版本落后于当前页面：关闭旧的 JobScope 服务窗口，重新运行 .\\start.ps1，再刷新页面";

export type DecideVerdict = "go" | "no" | "later";

export const DECIDE_LABELS: Record<DecideVerdict, string> = {
  go: "去投",
  no: "不投",
  later: "稍后",
};

export function sendDecision(
  id: string,
  verdict: DecideVerdict,
  snoozeDays: number,
) {
  if (verdict === "go")
    return patchJobs([id], { pipeline_status: "interested" });
  return patchJobs(
    [id],
    verdict === "no"
      ? { decide: "no" }
      : { decide: "later", decide_days: snoozeDays },
  );
}

// 撤销：队列成员按定义原本就是未收藏、不在管线，所以「去投」的撤销就是取消收藏（连带移出管线）。
export function undoDecision(id: string, verdict: DecideVerdict) {
  return patchJobs(
    [id],
    verdict === "go" ? { starred: false } : { decide: "" },
  );
}

export type PostingState = "opened" | "blocked" | "none";

/** 去投时开原始岗位：必须在点击手势里同步开（等请求回来再开会被浏览器拦）。
 *
 * 故意不带 noopener：带了以后返回值恒为 null，分不清「开了」和「被浏览器拦了」，提示条就没法
 * 说实话。开完立刻断开 opener，两个页面互相够不着，等价于 noopener。链接不合法就不开、只做标记。 */
export function openPosting(url: string): PostingState {
  const href = safeUrl(url);
  if (!href) return "none";
  try {
    const opened = window.open(href, "_blank");
    if (!opened) return "blocked";
    opened.opener = null;
    return "opened";
  } catch {
    return "blocked";
  }
}

// 「去投」的提示只说实际发生的事：新标签页没开成就说没开成，并指出还能从哪儿打开。
export function goFeedback(state: PostingState) {
  if (state === "opened") return "已标为「意向」，原始岗位已在新标签页打开";
  if (state === "blocked")
    return "已标为「意向」；新标签页没能自动打开（浏览器拦截了），岗位详情里有「查看原始岗位」";
  return "已标为「意向」（这个岗位没有可打开的来源链接）";
}

// 岗位研究页「队列模式」的行内键：只给两个便宜的键（不投 / 稍后，都能撤销）。「去投」不在行内
// ——它会开新标签页，放到今日概览的卡上和详情页，避免扫列表时误点。
export function DecideRowActions({
  item,
  busy,
  onDecide,
}: {
  item: Job;
  busy: boolean;
  onDecide: (verdict: "no" | "later" | "") => void;
}) {
  if (item.decide)
    return (
      <button
        type="button"
        className="text-button decide-key"
        disabled={busy}
        title="清掉结论，岗位回到待决策队列"
        onClick={() => onDecide("")}
      >
        改回待决策
      </button>
    );
  return (
    <>
      <button
        type="button"
        className="text-button decide-key"
        disabled={busy}
        title="不再出现在待决策队列；档案与证据原样保留，随时可改回"
        onClick={() => onDecide("no")}
      >
        不投
      </button>
      <button
        type="button"
        className="text-button decide-key"
        disabled={busy}
        title="7 天后回到待决策队列"
        onClick={() => onDecide("later")}
      >
        稍后
      </button>
    </>
  );
}

export function DecideActions({
  item,
  snoozeDays,
  busy,
  onDecide,
}: {
  item: DecideItem;
  snoozeDays: number;
  busy: boolean;
  onDecide: (item: DecideItem, verdict: DecideVerdict) => void;
}) {
  return (
    <div className="decide-actions">
      <button
        type="button"
        className="button primary small decide-go"
        disabled={busy}
        title="标为「意向」进管线（自动收藏、开始评估适配），并在新标签页打开原始岗位；投递本身在招聘站完成。点错了用提示条上的「撤销」"
        onClick={() => onDecide(item, "go")}
      >
        去投
      </button>
      <button
        type="button"
        className="text-button decide-key"
        disabled={busy}
        title="不再出现在待决策队列；档案与证据原样保留，详情页可改回待决策"
        onClick={() => onDecide(item, "no")}
      >
        不投
      </button>
      <button
        type="button"
        className="text-button decide-key"
        disabled={busy}
        title={`${snoozeDays} 天后回到待决策队列`}
        onClick={() => onDecide(item, "later")}
      >
        稍后
      </button>
    </div>
  );
}

// 三理由：匹配点 / 要留意 / 硬冲突。每句都是后端核对过的事实；匹配点可以为空——
// 「没命中」不等于「不合适」，所以空着也不拦着岗位出现。硬冲突只让岗位沉底，照样可投。
export function DecideCard({
  item,
  snoozeDays,
  done,
  busy,
  working,
  onDecide,
  onUndo,
  onOpen,
}: {
  item: DecideItem;
  snoozeDays: number;
  // 本盘里已处理：原地变灰、换成一行结论 + 撤销。高度不变，下面的卡不位移（见面板头注）。
  done?: DecideVerdict;
  // busy：整列正在刷新（请求在途，点了也不作数）；working：这张卡的动作在途。
  busy: boolean;
  working: boolean;
  onDecide: (item: DecideItem, verdict: DecideVerdict) => void;
  onUndo: (id: string, verdict: DecideVerdict) => void;
  onOpen: (item: DecideItem) => void;
}) {
  const { brief } = item;
  const score =
    item.reliability_score != null
      ? `公司参考 ${Math.round(item.reliability_score)}`
      : "公司暂无参考";
  const doneText =
    done === "go"
      ? "已标为「意向」，进了管线"
      : done === "no"
        ? `已记下「${DECIDE_LABELS.no}」，档案与证据都还在`
        : `已记下「${DECIDE_LABELS.later}」，${snoozeDays} 天后回到这里`;
  return (
    <li
      className={`decide-card${brief.blockers.length ? " blocked" : ""}${done ? " done" : ""}${working ? " working" : ""}`}
    >
      <div className="decide-head">
        <button
          type="button"
          className="decide-title"
          title={`${item.title} · ${item.company}——打开岗位详情`}
          onClick={() => onOpen(item)}
        >
          {item.title}
        </button>
        <span className="job-salary">{item.salary || "薪资未披露"}</span>
      </div>
      <div className="decide-meta">
        <span className="decide-company">{item.company}</span>
        <span className="decide-dot">·</span>
        <span>{item.location || "地点待确认"}</span>
        <span className="decide-dot">·</span>
        <span>{sourceNames[item.source] || item.source}</span>
        <span className="decide-dot">·</span>
        <span className={item.reliability_score != null ? "" : "muted"}>
          {score}
        </span>
      </div>
      {(brief.matches.length > 0 ||
        brief.cautions.length > 0 ||
        brief.blockers.length > 0) && (
        <ul className="decide-reasons">
          {brief.matches.map((text) => (
            <li key={text} className="match">
              {text}
            </li>
          ))}
          {brief.cautions.map((text) => (
            <li key={text} className="caution">
              {text}
            </li>
          ))}
          {brief.blockers.map((text) => (
            <li key={text} className="blocker">
              <Icon name="alert" size={12} />
              {text}
            </li>
          ))}
        </ul>
      )}
      {done ? (
        <div className="decide-done" role="status">
          <span className="decide-done-text">
            <Icon name="check" size={13} />
            {doneText}
          </span>
          <button
            type="button"
            className="text-button decide-key"
            onClick={() => onUndo(item.id, done)}
          >
            撤销
          </button>
        </div>
      ) : (
        <DecideActions
          item={item}
          snoozeDays={snoozeDays}
          busy={busy || working}
          onDecide={onDecide}
        />
      )}
    </li>
  );
}
