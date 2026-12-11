import { useEffect, useState } from "react";
import { errorMessage, patchJobs } from "../api";
import type { PipelineQuiet } from "../api";
import { toast } from "../toast";
import { localDateIn } from "./pipelineMeta";

// 大概无回音（2026-12-11 批次 6，杠杆 E）：已投递超过 14 天没变化、又没设截止日的岗位，从「每天提醒」
// 降级为「收起可查」。今日页与收藏页的待跟进区共用这一块：一行说明，展开才列清单。
// 「继续跟进」不新造概念——给岗位设一个 N 天后的截止日（既有字段、既有端点），它随即回到
// 截止日待办里，到期可以推进状态、生成跟进话术；想改日期或取消，用现成的「跟进」弹窗即可。
// 首次出现时提示一次（按岗位记在本地），之后只留这一行，不再弹。

// 已提示过的岗位 id（本地保存，最多留 500 个）。
const ANNOUNCED_KEY = "jobscope.quiet-announced";

const monthDay = (due: string) => `${due.slice(5, 7)}-${due.slice(8, 10)}`;

// 「继续跟进 / 恢复提醒」是同一个动作：设一个 remindDays 天后的截止日。提示条带「撤销」（清掉截止日，
// 岗位回到无回音栏）。被收起的岗位原本没有截止日，所以清空就是准确的逆操作。
export async function continueFollowing(
  ids: string[],
  label: string,
  remindDays: number,
  onChanged: () => void,
) {
  const due = localDateIn(remindDays);
  await patchJobs(ids, { pipeline_due: due });
  toast(
    `已继续跟进：${label}，${remindDays} 天后（${monthDay(due)}）提醒`,
    "notice",
    false,
    {
      label: "撤销",
      onClick: () => {
        void patchJobs(ids, { pipeline_due: "" })
          .then(onChanged)
          .catch((err) => toast(errorMessage(err), "error"));
      },
    },
  );
  onChanged();
}

function announcedIds(): string[] {
  try {
    const seen: unknown = JSON.parse(
      localStorage.getItem(ANNOUNCED_KEY) || "[]",
    );
    return Array.isArray(seen)
      ? seen.filter((id) => typeof id === "string")
      : [];
  } catch {
    return [];
  }
}

function announceOnce(quiet: PipelineQuiet) {
  const known = announcedIds();
  const fresh = quiet.items.filter((item) => !known.includes(item.id));
  if (fresh.length === 0) return;
  try {
    localStorage.setItem(
      ANNOUNCED_KEY,
      JSON.stringify([...known, ...fresh.map((item) => item.id)].slice(-500)),
    );
  } catch {
    // 隐私模式等存不进去：下次打开再提示一次，不影响功能。
  }
  toast(
    `${fresh.length} 个已投递岗位超过 ${quiet.days} 天没变化，先收为「大概无回音」不再每天提醒；有进展随时点「继续跟进」。`,
    "notice",
    false,
    undefined,
    9000,
  );
}

export function QuietFollowUps({
  quiet,
  onOpenJob,
  onChanged,
  announce = false,
}: {
  quiet?: PipelineQuiet;
  onOpenJob: (jobId: string) => void;
  onChanged: () => void;
  // 今日页传 true：新收起的岗位第一次出现时提示一次。收藏页是翻看的地方，不弹。
  announce?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");

  useEffect(() => {
    if (announce && quiet && quiet.items.length) announceOnce(quiet);
  }, [announce, quiet]);

  if (!quiet || quiet.count === 0) return null;

  // 嵌套函数里拿不到上面收窄后的类型，取出来用。
  const remindDays = quiet.remind_days;

  async function restore(id: string, title: string) {
    setBusy(id);
    try {
      await continueFollowing([id], `「${title}」`, remindDays, onChanged);
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setBusy("");
    }
  }

  // 清单最多列 30 条；没列进来的在收藏夹「已投递」页签里仍带标记可见。
  const rest = quiet.count - quiet.items.length;
  return (
    <div className="quiet-followups" data-testid="quiet-followups">
      <div className="quiet-followups-line">
        <span className="tiny-label">
          另有 {quiet.count} 个已投递岗位超过 {quiet.days}{" "}
          天没变化，已收为「大概无回音」，不再每天提醒。
        </span>
        <button
          type="button"
          className="text-button"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? "收起" : "查看"}
        </button>
      </div>
      {open ? (
        <ul className="quiet-followups-list">
          {quiet.items.map((item) => (
            <li key={item.id} className="quiet-followups-item">
              <button
                type="button"
                className="text-button quiet-followups-item-title"
                onClick={() => onOpenJob(item.id)}
              >
                {item.title} · {item.company}
              </button>
              <span className="tiny-label">{item.quiet_days} 天没变化</span>
              <button
                type="button"
                className="text-button"
                disabled={Boolean(busy)}
                title={`继续等这家：${quiet.remind_days} 天后回到待办提醒你跟进`}
                onClick={() => void restore(item.id, item.title)}
              >
                {busy === item.id ? "处理中…" : "继续跟进"}
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      {open && rest > 0 ? (
        <span className="tiny-label">
          还有 {rest} 个没列出来，在收藏夹「已投递」页签里带「无回音」标记。
        </span>
      ) : null}
    </div>
  );
}
