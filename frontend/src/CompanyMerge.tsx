import { useCallback, useEffect, useState } from "react";
import {
  acceptConfidentProposals,
  acceptMergeProposal,
  dismissMergeProposal,
  errorMessage,
  getMergeOverview,
  getTask,
  mergeCompanies,
  splitCompanyAlias,
  startMergeScan,
  taskPollBudget,
} from "./api";
import type { MergeOverview, MergeProposal, Task } from "./api";
import { toast, dismissToast } from "./toast";
import { ConfirmDialog } from "./ConfirmDialog";
import { LoadError } from "./ui";
import { useBackendReload } from "./backendStatus";

// 公司主体归并面板：招聘平台上同一家公司写法不一（缩写/全称/带城市前缀），归并后数据集中复用。
// 扫描只出建议、不自动合并（2026-12-11 批次 6），建议分两层（2026-12-11 批次 6）：
// 「规则确信」（同名重复登记 / 登记过的别名 / 只差公司后缀或括号地名）可一键全收；
// 「需要你判断」（城市前缀、字头、子串这类相似，模型只给倾向）必须逐对过目。
// 子公司/关联公司刻意隔离不并——错合并比漏合并更糟，拆分按钮是错合并的退路。

const RULE_NAMES: Record<string, string> = {
  "same-name": "同名重复登记",
  alias: "登记过的别名",
  code: "同一信用代码",
  suffix: "只差公司后缀",
  bracket: "括号地名写法不同",
  "city-form": "城市前缀有无不同",
  prefix: "字头相同",
  contain: "名字包含",
};

const VERDICT_NAMES: Record<string, string> = {
  same: "模型倾向同一主体",
  subsidiary: "模型倾向认为是母子公司 / 关联公司",
  unrelated: "模型倾向认为是不同主体",
};

type Entity = MergeOverview["entities"][number];

// 建议落库的 reason 形如 `rule:<rule> <依据>[ llm:<verdict>(<置信>) <理由>]`，模型那段只有
// 「需要你判断」层才有。拆开显示成结论名，不把原始串甩给用户。
function verdictOf(reason: string) {
  const match = / llm:(\w+)\(([\d.]+)\)\s*(.*)$/.exec(reason);
  if (!match) return null;
  return {
    label: VERDICT_NAMES[match[1]] ?? `模型：${match[1]}`,
    confidence: Number(match[2]),
    text: match[3],
  };
}

// 一条建议当前的双方实体摘要。同名双行（主体确认前后的两行）按名只会取到同一行，要按
// 「已绑信用代码的那行 = 主名方」分开取；一方被并走后名字成了别名，按别名找它现在的实体。
function sidesOf(item: MergeProposal, entities: Entity[]) {
  const poolOf = (name: string) => {
    const exact = entities.filter((entry) => entry.name === name);
    return exact.length
      ? exact
      : entities.filter((entry) => entry.aliases.includes(name));
  };
  const codedFirst = (pool: Entity[], coded: boolean) =>
    pool.find((entry) => Boolean(entry.credit_code) === coded);
  const first = poolOf(item.company_a);
  const second =
    item.company_a === item.company_b ? first : poolOf(item.company_b);
  return {
    a: codedFirst(first, true) ?? first[0],
    b:
      item.company_a === item.company_b
        ? codedFirst(second, false)
        : (codedFirst(second, true) ?? second[0]),
  };
}

function ProposalCard({
  item,
  entities,
  flipped,
  busy,
  onFlip,
  onAccept,
  onDismiss,
}: {
  item: MergeProposal;
  entities: Entity[];
  flipped: "a" | "b";
  busy: string;
  onFlip: () => void;
  onAccept: (primary: "a" | "b") => void;
  onDismiss: () => void;
}) {
  const { a, b } = sidesOf(item, entities);
  // 只有一方登记了信用代码时它必须做主名：合并只保留主名那一行，被并方的代码会随之丢弃
  // （后端同一口径）。这种建议不给对调。
  const oneCoded = Boolean(a?.credit_code) !== Boolean(b?.credit_code);
  const primaryIsB = oneCoded ? Boolean(b?.credit_code) : flipped === "b";
  const primary = primaryIsB ? b : a;
  const secondary = primaryIsB ? a : b;
  const verdict = verdictOf(item.reason);
  const unresolved = !item.tier;
  return (
    <div className="merge-proposal">
      <div className="merge-proposal-pair">
        <span className="merge-pair-name">
          <i className="merge-primary-tag">主</i>
          {primary?.name ?? item.company_a}
        </span>
        <span className="muted">吸收</span>
        <span className="merge-pair-name">
          {secondary?.name ?? item.company_b}
        </span>
        <button
          type="button"
          className="text-button"
          disabled={Boolean(busy) || oneCoded}
          title={
            oneCoded
              ? "已登记信用代码的一方必须做主名（代码才是身份），这一对不能对调"
              : "对调合并方向（谁做主名）"
          }
          aria-label="对调合并方向"
          onClick={onFlip}
        >
          对调
        </button>
      </div>
      <p className="merge-proposal-reason merge-proposal-reason-line">
        {/* 依据文案本身已经说清是哪一类（「括号地名前移（杭州）」），不再叠一个同义的标签；没有文案时才用标签兜底。 */}
        {!unresolved && !item.note && item.rule ? (
          <span className="merge-rule-tag">
            {RULE_NAMES[item.rule] ?? item.rule}
          </span>
        ) : null}
        <span>
          {unresolved
            ? "这一对按现状已判不成两家的不同写法（可能其中一方已被合并），确认后请点「忽略」。"
            : item.note}
        </span>
      </p>
      {verdict ? (
        <p className="merge-proposal-reason">
          {verdict.label}（把握 {Math.round(verdict.confidence * 100)}%）
          {verdict.text ? `：${verdict.text}` : ""}
        </p>
      ) : null}
      <div className="merge-proposal-actions">
        <span className="tiny-label">
          主名方 {primary?.jobs_count ?? 0} 条 · 并入{" "}
          {secondary?.jobs_count ?? 0} 条
          {primary?.credit_code ? " · 已登记信用代码" : ""}
        </span>
        <button
          type="button"
          className="button secondary small"
          disabled={Boolean(busy)}
          onClick={() => onAccept(primaryIsB ? "b" : "a")}
        >
          {busy === item.id ? <span className="spinner" /> : null}合并
        </button>
        <button
          type="button"
          className="text-button"
          disabled={Boolean(busy)}
          onClick={onDismiss}
        >
          忽略
        </button>
      </div>
    </div>
  );
}

export function CompanyMerge({
  data,
  onUpdated,
}: {
  data: MergeOverview | null;
  onUpdated: (value: MergeOverview) => void;
}) {
  const [busy, setBusy] = useState("");
  const [flip, setFlip] = useState<Record<string, "a" | "b">>({});
  const [loadError, setLoadError] = useState("");
  const [bulkConfirm, setBulkConfirm] = useState(false);
  const [manualA, setManualA] = useState("");
  const [manualB, setManualB] = useState("");
  const [manualConfirm, setManualConfirm] = useState(false);
  const [splitTarget, setSplitTarget] = useState<{
    id: string;
    name: string;
    alias: string;
  } | null>(null);

  // 总览由父层（资料库工作台）先拉一次供页签徽标计数；父层没拉到时这里兜底重拉并把原因摆出来。
  // 读失败不能落成「没有待确认的合并候选」——那是把没加载到谎报成空（数据四态）。
  const load = useCallback(async () => {
    try {
      onUpdated(await getMergeOverview());
      setLoadError("");
    } catch (err) {
      setLoadError(errorMessage(err));
    }
  }, [onUpdated]);

  useEffect(() => {
    if (!data && !loadError) void load();
  }, [data, loadError, load]);
  // 断连恢复后自动重拉；已有数据时不冲掉用户正在过目的建议清单。
  useBackendReload(() => {
    if (!data) void load();
  });

  async function run(key: string, action: () => Promise<void>) {
    setBusy(key);
    try {
      await action();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setBusy("");
    }
  }

  function scan() {
    if (busy) return;
    void run("scan", async () => {
      const started = await startMergeScan();
      const progress = toast(
        "正在扫描合并候选（规则比对 + 模型判定，稍等片刻）…",
        "notice",
        true,
      );
      try {
        // 轮询上限走 taskPollBudget（全站任务轮询统一口径，见 api.ts）。
        const budget = taskPollBudget(150);
        let latest: Task | null = null;
        while (budget.tick(latest)) {
          await new Promise((resolve) =>
            setTimeout(resolve, budget.delay(latest, 2000)),
          );
          const { task } = await getTask(started.task.id);
          latest = task;
          if (task.status !== "running" && task.status !== "pending") {
            if (task.status === "completed") toast(task.message);
            else toast(task.message || "归并扫描未完成，请稍后重试", "error");
            break;
          }
        }
      } finally {
        dismissToast(progress);
        await load();
      }
    });
  }

  function accept(id: string, primary: "a" | "b") {
    if (busy) return;
    void run(id, async () => {
      const result = await acceptMergeProposal(id, primary);
      onUpdated({ entities: result.entities, proposals: result.proposals });
      toast(
        `已合并：${result.company.name}（岗位与资料已并入，参考报告已重算）`,
      );
    });
  }

  function dismiss(id: string) {
    if (busy) return;
    void run(id, async () => {
      const result = await dismissMergeProposal(id);
      onUpdated({
        entities: data?.entities ?? [],
        proposals: result.proposals,
      });
    });
  }

  // 一键全收：只合并「规则确信」层的待审建议（后端同一口径），单对失败不中断其余。
  const acceptConfident = () =>
    run("bulk", async () => {
      const result = await acceptConfidentProposals();
      onUpdated({ entities: result.entities, proposals: result.proposals });
      setBulkConfirm(false);
      setFlip({});
      if (!result.merged.length && !result.failed.length) {
        toast("没有可合并的「规则确信」建议，清单已刷新。");
        return;
      }
      const names = result.merged
        .map((item) => `「${item.primary}」`)
        .join("、");
      if (result.failed.length)
        toast(
          `已合并 ${result.merged.length} 对，${result.failed.length} 对没合并成功：${result.failed[0].a} × ${result.failed[0].b}（${result.failed[0].error}）。没合并成的仍是待审。`,
          "error",
        );
      else
        toast(
          `已合并 ${result.merged.length} 对：${names}。岗位与资料已集中，参考报告已重算。`,
        );
    });

  function submitManual() {
    const a = manualA.trim(),
      b = manualB.trim();
    if (!a || !b || a === b) {
      toast("两家公司的名称都要填，且不能相同。");
      return;
    }
    void run("manual", async () => {
      const result = await mergeCompanies(a, b);
      onUpdated({ entities: result.entities, proposals: result.proposals });
      toast(
        `已合并：${result.company.name}（吸收 ${a === result.company.name ? b : a}，参考报告已重算）`,
      );
      setManualA("");
      setManualB("");
      setManualConfirm(false);
    });
  }

  function submitSplit() {
    if (!splitTarget) return;
    void run(`split:${splitTarget.alias}`, async () => {
      const result = await splitCompanyAlias(splitTarget.id, splitTarget.alias);
      onUpdated({
        entities: result.entities,
        proposals: data?.proposals ?? [],
      });
      toast(
        `已把「${result.company.name}」拆成独立主体；原主体的报告已按剩余口径重算。`,
      );
      setSplitTarget(null);
    });
  }

  const pending = (data?.proposals ?? []).filter(
    (item) => item.status === "pending",
  );
  // 判不出来的（一方已被并走）也归到「需要你判断」：由人看一眼点忽略，不静默消失。
  const confident = pending.filter((item) => item.tier === "confident");
  const review = pending.filter((item) => item.tier !== "confident");
  const resolved = (data?.proposals ?? [])
    .filter((item) => item.status !== "pending")
    .slice(0, 8);
  const entities = data?.entities ?? [];

  // 手动合并的方向：只有一方登记了信用代码时固定由它做主名（后端同一口径）。按名在这里查不到
  // （填的是别名）时当未绑码处理，以后端结果为准。
  const nameA = manualA.trim(),
    nameB = manualB.trim();
  const codeOf = (name: string) =>
    entities.find((entry) => entry.name === name)?.credit_code ?? "";
  const aCoded = Boolean(nameA && codeOf(nameA));
  const bCoded = Boolean(nameB && codeOf(nameB));
  const codeConflict = aCoded && bCoded;
  const survivor =
    aCoded && !bCoded ? nameA : bCoded && !aCoded ? nameB : nameA;
  const absorbed = survivor === nameA ? nameB : nameA;

  const card = (item: MergeProposal) => (
    <ProposalCard
      key={item.id}
      item={item}
      entities={entities}
      flipped={flip[item.id] ?? item.primary ?? "a"}
      busy={busy}
      onFlip={() =>
        setFlip((prev) => ({
          ...prev,
          [item.id]: (flip[item.id] ?? item.primary ?? "a") === "a" ? "b" : "a",
        }))
      }
      onAccept={(primary) => accept(item.id, primary)}
      onDismiss={() => dismiss(item.id)}
    />
  );

  return (
    <section className="paper-panel merge-panel">
      <div className="section-heading">
        <div>
          <h2>主体归并</h2>
          <p className="body-small muted">
            同一家公司的不同写法合并后，岗位与资料集中复用；子公司、关联公司保持隔离。
            扫描只出建议、不自动合并：「规则确信」的可一键全收，其余逐对由你确认。
          </p>
        </div>
        <button
          type="button"
          className="button primary"
          disabled={Boolean(busy) || !data}
          onClick={scan}
        >
          {busy === "scan" ? <span className="spinner" /> : null}扫描合并候选
        </button>
      </div>

      {!data ? (
        loadError ? (
          // 重试只撤错误态：上面的 effect 看到「没数据也没错误」就会重拉，不会发两次请求。
          <LoadError message={loadError} onRetry={() => setLoadError("")} />
        ) : (
          <div className="skeleton-list" aria-hidden="true">
            {[0, 1, 2].map((index) => (
              <div key={index} className="skeleton-row">
                <span className="skeleton skeleton-line" />
                <span className="skeleton skeleton-line" />
              </div>
            ))}
          </div>
        )
      ) : (
        <>
          {confident.length ? (
            <div className="merge-tier">
              <div className="merge-tier-head">
                <div>
                  <strong>规则确信</strong>
                  <span className="tiny-label">
                    同名重复登记、登记过的别名、只差公司后缀或括号地名——
                    {confident.length} 对。
                  </span>
                </div>
                <button
                  type="button"
                  className="button primary small"
                  disabled={Boolean(busy)}
                  onClick={() => setBulkConfirm(true)}
                >
                  一键全收（{confident.length} 对）
                </button>
              </div>
              <div className="merge-proposals">{confident.map(card)}</div>
            </div>
          ) : null}

          {review.length ? (
            <div className="merge-tier">
              <div className="merge-tier-head">
                <div>
                  <strong>需要你判断</strong>
                  <span className="tiny-label">
                    城市前缀、字头、子串这类相似，模型只给倾向——{review.length}{" "}
                    对，逐对确认； 是子公司 / 关联公司的点「忽略」。
                  </span>
                </div>
              </div>
              <div className="merge-proposals">{review.map(card)}</div>
            </div>
          ) : null}

          {!pending.length ? (
            <p className="tiny-label">
              没有待确认的合并候选。点「扫描合并候选」跑一轮：规则确信的可一键全收，其余逐对由你确认。
            </p>
          ) : null}
        </>
      )}

      {bulkConfirm ? (
        <ConfirmDialog
          danger
          busy={busy === "bulk"}
          title={`合并 ${confident.length} 对「规则确信」的建议？`}
          message={`${confident
            .slice(0, 4)
            .map(
              (item) =>
                `「${sidesOf(item, entities).a?.name ?? item.company_a}」`,
            )
            .join(
              "、",
            )}${confident.length > 4 ? ` 等 ${confident.length} 对` : ""}将被合并：已登记信用代码的一方做主名（都没绑码取岗位多的一方），另一方的名字转为别名，岗位与资料集中到主名下，参考报告随即重算。之后可在「已登记主体」里把别名拆开，还原名字与岗位归属（已并入的参考信号不回迁，报告各自重算）。「需要你判断」的那层不受影响。`}
          confirmLabel={`合并 ${confident.length} 对`}
          onConfirm={() => void acceptConfident()}
          onCancel={() => setBulkConfirm(false)}
        />
      ) : null}

      {data ? (
        <>
          <div className="merge-manual">
            <div className="section-label">
              <span className="label-line" />
              手动合并（左边为主名，吸收右边）
            </div>
            <div className="merge-manual-row">
              <input
                list="merge-entity-names"
                value={manualA}
                onChange={(event) => {
                  setManualA(event.target.value);
                  setManualConfirm(false);
                }}
                placeholder="主名（保留的一方）"
                maxLength={300}
                aria-label="合并主名"
                disabled={manualConfirm}
              />
              <input
                list="merge-entity-names"
                value={manualB}
                onChange={(event) => {
                  setManualB(event.target.value);
                  setManualConfirm(false);
                }}
                placeholder="被并入的一方"
                maxLength={300}
                aria-label="被并入的公司"
                disabled={manualConfirm}
              />
              <datalist id="merge-entity-names">
                {entities.map((item) => (
                  <option value={item.name} key={item.id}>
                    {item.jobs_count} 条岗位
                  </option>
                ))}
              </datalist>
              {manualConfirm ? (
                <div className="inline-confirm">
                  <span>
                    合并后「{absorbed}」这个名字转为别名，岗位资料并入「
                    {survivor}」，可再拆分。
                    {survivor === nameB && survivor !== nameA
                      ? `「${nameB}」已登记信用代码，由它做主名。`
                      : ""}
                  </span>
                  <button
                    type="button"
                    className="button danger small"
                    disabled={Boolean(busy)}
                    onClick={submitManual}
                  >
                    {busy === "manual" ? <span className="spinner" /> : null}
                    确认合并
                  </button>
                  <button
                    type="button"
                    className="text-button"
                    onClick={() => setManualConfirm(false)}
                  >
                    取消
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  className="button secondary"
                  disabled={
                    Boolean(busy) ||
                    !nameA ||
                    !nameB ||
                    nameA === nameB ||
                    codeConflict
                  }
                  title={
                    codeConflict
                      ? "两家登记了不同的统一社会信用代码，是两个主体（子公司 / 关联公司），不能合并"
                      : undefined
                  }
                  onClick={() => setManualConfirm(true)}
                >
                  合并主体
                </button>
              )}
            </div>
          </div>

          <div className="merge-entities">
            <div className="section-label">
              <span className="label-line" />
              已登记主体（{entities.length}）
            </div>
            {splitTarget ? (
              <div className="inline-confirm merge-split-confirm">
                <span>
                  把「{splitTarget.alias}」从「{splitTarget.name}
                  」拆成独立主体？拆分后原主体报告按剩余口径重算。
                </span>
                <button
                  type="button"
                  className="button danger small"
                  disabled={Boolean(busy)}
                  onClick={submitSplit}
                >
                  {busy === `split:${splitTarget.alias}` ? (
                    <span className="spinner" />
                  ) : null}
                  确认拆分
                </button>
                <button
                  type="button"
                  className="text-button"
                  onClick={() => setSplitTarget(null)}
                >
                  取消
                </button>
              </div>
            ) : null}
            {entities.map((item) => (
              <div className="merge-entity" key={item.id}>
                <div className="merge-entity-head">
                  <strong>{item.name}</strong>
                  <span className="tiny-label">
                    {item.jobs_count} 条岗位
                    {item.credit_code ? ` · 信用代码已登记` : ""}
                  </span>
                </div>
                {item.aliases.length ? (
                  <div className="merge-aliases">
                    {item.aliases.map((alias) => (
                      <span className="merge-alias" key={alias}>
                        {alias}
                        <button
                          type="button"
                          aria-label={`拆分 ${alias}`}
                          title="拆成独立主体"
                          disabled={Boolean(busy)}
                          onClick={() =>
                            setSplitTarget({
                              id: item.id,
                              name: item.name,
                              alias,
                            })
                          }
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>
            ))}
          </div>

          {data && resolved.length ? (
            <details className="merge-resolved">
              <summary className="tiny-label">
                最近处理过的候选（{resolved.length}）
              </summary>
              {resolved.map((item) => (
                <p className="tiny-label" key={item.id}>
                  {item.company_a} × {item.company_b} ——{" "}
                  {item.status === "accepted" ? "已合并" : "已忽略"} ·{" "}
                  {item.note || item.reason}
                </p>
              ))}
            </details>
          ) : null}
        </>
      ) : null}
    </section>
  );
}
