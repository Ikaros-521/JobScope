import { useCallback, useEffect, useState } from "react";
import {
  getDuplicateScan,
  markDuplicates,
  releaseDuplicates,
  date,
  relativeDays,
  errorMessage,
} from "./api";
import type {
  DedupCandidate,
  DedupExactGroup,
  DedupGroup,
  DedupJobSummary,
  DedupScan,
} from "./api";
import { sourceNames } from "./JobCard";
import { toast } from "./toast";
import { Button, LoadError } from "./ui";
import { Icon } from "./Icon";
import { PIPELINE_NAMES } from "./jobs/pipelineMeta";
import "./jobOps.css";

// 岗位去重面板（2026-11-19）：同一岗位多平台/多次采集各存一条时，标记主次而不是删除。
// 重复项默认不再出现在列表与统计（薪资中位数、管线回顾都不再双算），可随时拆开还原；
// 收藏与管线这类用户意图在标记时上提给主记录，不会静默消失。扫描是纯规则（同公司 + 标题
// 归一相等或互相包含），只出候选，标记永远由人工确认。
// 同名成组（2026-12-11 批次 6）：同公司同标题的整组一张卡——此前按两两成对出卡，一组 6 条
// 要出 15 张，还和「标题互相包含」的弱候选抢同一个 50 对名额。现在强候选（同名）在前成组，
// 弱候选（互相包含，多数是不同岗位）折叠在后。

const MATCH_NAMES: Record<string, string> = { exact: "同名", contains: "包含" };
const sourceName = (id: string) => sourceNames[id] || id;

// 同名组：新后端整组给；旧后端（响应里没有 exact_groups）时用同名候选对在本地并查集成组。
function exactGroupsOf(scan: DedupScan): DedupExactGroup[] {
  if (scan.exact_groups) return scan.exact_groups;
  const parent = new Map<string, string>();
  const jobs = new Map<string, DedupJobSummary>();
  const find = (id: string): string => {
    const up = parent.get(id);
    if (up === undefined || up === id) {
      parent.set(id, id);
      return id;
    }
    const root = find(up);
    parent.set(id, root);
    return root;
  };
  for (const pair of scan.candidates) {
    if (pair.match !== "exact") continue;
    jobs.set(pair.a.id, pair.a);
    jobs.set(pair.b.id, pair.b);
    const rootA = find(pair.a.id);
    const rootB = find(pair.b.id);
    if (rootA !== rootB) parent.set(rootA, rootB);
  }
  const buckets = new Map<string, DedupExactGroup>();
  for (const [id, job] of jobs) {
    const root = find(id);
    const bucket = buckets.get(root);
    if (bucket) bucket.members.push(job);
    else
      buckets.set(root, {
        company: job.company,
        title: job.title,
        members: [job],
      });
  }
  const groups = [...buckets.values()];
  for (const group of groups)
    group.members.sort((left, right) =>
      left.updated_at < right.updated_at ? 1 : -1,
    );
  return groups;
}

const squash = (value?: string) =>
  (value || "").replace(/\s+/g, "").toUpperCase();

// 「像同一份」的预选判断：薪资与地点写得一样。同组里薪资 / 地点不同的多半是不同岗位
// （「大客户经理」与「大客户经理（徐州）」归一后同名），不替你勾——只是预选，以你点的为准。
const looksLikeCopy = (left: DedupJobSummary, right: DedupJobSummary) =>
  squash(left.salary) === squash(right.salary) &&
  squash(left.location) === squash(right.location);

function initialTicks(members: DedupJobSummary[], keepId: string) {
  const kept = members.find((member) => member.id === keepId) ?? members[0];
  return Object.fromEntries(
    members
      .filter((member) => member.id !== kept?.id)
      .map((member) => [member.id, kept ? looksLikeCopy(member, kept) : false]),
  );
}

function MemberMeta({ item }: { item: DedupJobSummary }) {
  return (
    <div className="dedup-job-meta">
      <span>{item.salary || "薪资未披露"}</span>
      {item.location && <span>{item.location}</span>}
      <span>{sourceName(item.source)}</span>
      <span>{relativeDays(item.updated_at, date(item.updated_at))}</span>
      {item.pipeline_status && (
        <span>
          管线：{PIPELINE_NAMES[item.pipeline_status] || item.pipeline_status}
        </span>
      )}
    </div>
  );
}

function JobMini({
  item,
  keep,
}: {
  item: DedupCandidate["a"];
  keep?: boolean;
}) {
  return (
    <div className={`dedup-job${keep ? " keep" : ""}`}>
      <strong>{item.title}</strong>
      <div className="dedup-job-meta">
        <span>{item.company}</span>
        {item.location && <span>{item.location}</span>}
        {item.salary && <span>{item.salary}</span>}
      </div>
      <div className="dedup-job-meta">
        <span>{sourceName(item.source)}</span>
        <span>{relativeDays(item.updated_at, date(item.updated_at))}</span>
        {item.pipeline_status && (
          <span>
            管线：{PIPELINE_NAMES[item.pipeline_status] || item.pipeline_status}
          </span>
        )}
      </div>
    </div>
  );
}

// 同名组一张卡：每行选「保留」、勾「重复」。默认保留最新一份，薪资与地点都相同的成员已预选。
function SameTitleGroup({
  group,
  busy,
  onMark,
}: {
  group: DedupExactGroup;
  busy: string;
  onMark: (group: DedupExactGroup, keepId: string, ids: string[]) => void;
}) {
  const groupId = `dedup-keep-${group.company}|${group.title}`;
  const [keepId, setKeepId] = useState(group.members[0]?.id ?? "");
  const [ticked, setTicked] = useState<Record<string, boolean>>(() =>
    initialTicks(group.members, group.members[0]?.id ?? ""),
  );
  const tickedIds = group.members
    .filter((member) => member.id !== keepId && ticked[member.id])
    .map((member) => member.id);

  // 换保留的那份：预选按「与它像不像同一份」重算（上一轮的手动勾选不保留）。
  function choose(id: string) {
    setKeepId(id);
    setTicked(initialTicks(group.members, id));
  }

  return (
    <div
      className="dedup-candidate"
      data-testid="dedup-same-title-group"
      aria-label={`${group.company} ${group.title} 同名 ${group.members.length} 条`}
    >
      <div className="dedup-candidate-head">
        <span className="dedup-match-tag">同名 {group.members.length} 条</span>
        <span>{group.company}</span>
      </div>
      <div className="dedup-members">
        {group.members.map((member) => (
          <div key={member.id} className="dedup-member">
            <label className="dedup-member-pick">
              <input
                type="radio"
                name={groupId}
                checked={member.id === keepId}
                onChange={() => choose(member.id)}
              />
              保留
            </label>
            <div className="dedup-member-main">
              <strong>
                {member.title}
                {member.starred ? (
                  <span className="dedup-member-mark" title="已收藏">
                    ★
                  </span>
                ) : null}
              </strong>
              <MemberMeta item={member} />
            </div>
            {member.id === keepId ? (
              <span className="tiny-label">保留中</span>
            ) : (
              <label className="dedup-member-dup">
                <input
                  type="checkbox"
                  checked={Boolean(ticked[member.id])}
                  onChange={() =>
                    setTicked((prev) => ({
                      ...prev,
                      [member.id]: !prev[member.id],
                    }))
                  }
                />
                重复
              </label>
            )}
          </div>
        ))}
      </div>
      <div className="dedup-actions">
        <span className="tiny-label">
          {tickedIds.length
            ? `将把 ${tickedIds.length} 条标为重复：不再出现在列表与统计，收藏 / 管线先转给保留的那份，可随时拆开。`
            : "没有勾选。薪资与地点都相同的才算像同一份；都不像就都不用动。"}
        </span>
        <button
          type="button"
          className="button secondary small"
          disabled={Boolean(busy) || tickedIds.length === 0}
          onClick={() => onMark(group, keepId, tickedIds)}
        >
          {busy === `mark-${keepId}` ? <span className="spinner" /> : null}
          标记 {tickedIds.length} 条重复
        </button>
      </div>
    </div>
  );
}

export function JobDedup({ onJobsChanged }: { onJobsChanged: () => void }) {
  const [scan, setScan] = useState<DedupScan | null>(null);
  const [loadError, setLoadError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState("");

  const load = useCallback(async () => {
    // 重试时先撤掉上一轮的错误态：重试期间显示「正在扫描…」，而不是错误与转圈并存。
    setLoadError("");
    try {
      setScan(await getDuplicateScan());
      setLoadError("");
    } catch (err) {
      // 读失败要说清是没加载到（带重试），不能一直停在「正在扫描…」。
      setLoadError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  // 一组里勾选的成员一次标完；只标勾中的，没勾的原样保留。
  async function markGroup(
    group: DedupExactGroup,
    keepId: string,
    ids: string[],
  ) {
    setBusy(`mark-${keepId}`);
    try {
      const result = await markDuplicates(keepId, ids);
      toast(
        `已保留「${result.primary.title}」（${group.company}）；${ids.length} 条不再出现在列表与统计，可随时拆开。`,
        "notice",
        false,
        { label: "查看岗位研究", onClick: onJobsChanged },
      );
      await load();
      onJobsChanged();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setBusy("");
    }
  }

  async function mark(candidate: DedupCandidate, keepId: string) {
    const other = keepId === candidate.a.id ? candidate.b : candidate.a;
    setBusy(`mark-${keepId}`);
    try {
      const result = await markDuplicates(keepId, [other.id]);
      toast(
        `已合并：保留「${result.primary.title}」；「${other.title}」不再出现在列表与统计，可随时拆开。`,
        "notice",
        false,
        { label: "查看岗位研究", onClick: onJobsChanged },
      );
      await load();
      onJobsChanged();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setBusy("");
    }
  }

  async function release(id: string, title: string) {
    setBusy(`release-${id}`);
    try {
      const result = await releaseDuplicates([id]);
      if (result.released) toast(`「${title}」已拆开，恢复出现在列表与统计。`);
      else toast("这份岗位已不在重复组里。");
      await load();
      onJobsChanged();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setBusy("");
    }
  }

  const sameTitle = scan ? exactGroupsOf(scan) : [];
  const contains = (scan?.candidates ?? []).filter(
    (pair) => pair.match === "contains",
  );
  const markedGroups: DedupGroup[] = scan?.groups ?? [];

  return (
    <section className="dedup-panel" aria-label="岗位去重">
      <p className="dedup-hint">
        同一个岗位常被多个平台或多次采集各存一条，薪资统计会被重复样本带偏。这里按{" "}
        <b>同公司 + 职位名归一后相等或互相包含</b> 扫出候选：同名的整组列出，
        你选一份保留、勾选哪些是它的重复（薪资与地点都一样的已预选）。标记只是
        <b>主次</b>
        ，不删除任何档案——被标记的份默认不再出现在列表与统计，收藏/管线会先转给保留的那份，可随时拆开。
      </p>
      <div className="dedup-actions">
        <Button
          className="button secondary small"
          busy={loading}
          disabled={Boolean(busy)}
          onClick={() => {
            setLoading(true);
            void load();
          }}
        >
          <Icon name="search" size={14} />
          重新扫描
        </Button>
        <span className="tiny-label">
          {scan
            ? `同名 ${sameTitle.length} 组 · 标题包含 ${contains.length} 对${
                scan.truncated ? "（已截断，处理后再扫）" : ""
              } · 已标记 ${markedGroups.length} 组`
            : loadError
              ? "没有加载到扫描结果"
              : "正在扫描…"}
        </span>
      </div>

      {/* 读失败：什么都没加载到时整块错误态；已有上一轮结果就保留，上面加一条带重试的紧凑提示。 */}
      {loadError ? (
        <LoadError
          compact={Boolean(scan)}
          message={loadError}
          onRetry={() => void load()}
        />
      ) : null}

      {markedGroups.length > 0 && (
        <>
          <div className="section-heading">
            <div>
              <h3>已标记的重复组</h3>
            </div>
          </div>
          {markedGroups.map((group) => (
            <GroupCard
              key={group.primary.id}
              group={group}
              busy={busy}
              onRelease={release}
            />
          ))}
        </>
      )}

      {sameTitle.length > 0 && (
        <>
          <div className="section-heading">
            <div>
              <h3>同名岗位（{sameTitle.length} 组）</h3>
              <p className="body-small muted">
                一组多半是同一岗位的多次采集，也可能是同名的不同岗位（地点 /
                薪资不同）——看清再勾。
              </p>
            </div>
          </div>
          {sameTitle.map((group) => (
            <SameTitleGroup
              key={`${group.company}|${group.title}`}
              group={group}
              busy={busy}
              onMark={(target, keepId, ids) =>
                void markGroup(target, keepId, ids)
              }
            />
          ))}
        </>
      )}

      {contains.length > 0 && (
        <details className="dedup-contains">
          <summary className="tiny-label">
            标题互相包含的 {contains.length}{" "}
            对（相似度低，多数是不同岗位；点开逐对看）
          </summary>
          {contains.map((candidate) => (
            <div
              key={`${candidate.a.id}-${candidate.b.id}`}
              className="dedup-candidate"
            >
              <div className="dedup-candidate-head">
                <span className="dedup-match-tag">
                  {MATCH_NAMES[candidate.match] || candidate.match}
                </span>
                <span>{candidate.company}</span>
              </div>
              <div className="dedup-pair">
                <JobMini item={candidate.a} keep={false} />
                <JobMini item={candidate.b} keep={false} />
              </div>
              <div className="dedup-actions">
                <button
                  type="button"
                  className="button secondary small"
                  disabled={Boolean(busy)}
                  onClick={() => void mark(candidate, candidate.a.id)}
                >
                  保留上份
                </button>
                <button
                  type="button"
                  className="button secondary small"
                  disabled={Boolean(busy)}
                  onClick={() => void mark(candidate, candidate.b.id)}
                >
                  保留下份
                </button>
              </div>
            </div>
          ))}
        </details>
      )}

      {scan &&
      !sameTitle.length &&
      !contains.length &&
      !markedGroups.length &&
      !loadError ? (
        <div className="inline-empty">
          没有扫出同公司且职位名匹配的候选。不同平台的职位名写法差异大时，规则扫不出来是正常的——它们本来也可能是不同岗位。
        </div>
      ) : null}
    </section>
  );
}

function GroupCard({
  group,
  busy,
  onRelease,
}: {
  group: DedupGroup;
  busy: string;
  onRelease: (id: string, title: string) => Promise<void>;
}) {
  return (
    <div className="dedup-group">
      <div className="dedup-group-title">
        <strong>{group.primary.title}</strong>
        <span>
          保留中 · {sourceName(group.primary.source)} ·{" "}
          {relativeDays(
            group.primary.updated_at,
            date(group.primary.updated_at),
          )}
        </span>
      </div>
      {group.duplicates.map((dup) => (
        <div key={dup.id} className="dedup-dup-row">
          <strong>{dup.title}</strong>
          <span>
            {sourceName(dup.source)} ·{" "}
            {relativeDays(dup.updated_at, date(dup.updated_at))}
          </span>
          <button
            type="button"
            className="text-button"
            disabled={Boolean(busy)}
            title="取消重复标记，恢复出现在列表与统计"
            onClick={() => void onRelease(dup.id, dup.title)}
          >
            拆开
          </button>
        </div>
      ))}
    </div>
  );
}
