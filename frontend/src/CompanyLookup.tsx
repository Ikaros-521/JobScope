import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api, post, safeUrl, openBossSearch } from "./api";
import { toast, failedTaskToast, taskSucceeded } from "./toast";
import { getTask, isQueuedTask, taskPollBudget } from "./api";
import type { BrowserStatus, Task } from "./api";
import { CompanyIdentityPicker } from "./CompanyIdentityPicker";
import type { IdentityCandidate } from "./CompanyIdentityPicker";

type LookupCard = {
  name: string;
  url: string;
  fields: Record<string, string>;
  text: string;
  city?: string;
  legal_rep?: string;
  credit_code?: string;
  founded?: string;
};
type LookupResult = { task: Task; cards: LookupCard[] };

const CHANNELS = [
  { id: "qcc", name: "企查查" },
  { id: "tyc", name: "天眼查" },
  { id: "aiqicha", name: "爱企查" },
] as const;

export function CompanyLookup({
  refreshMetadata,
  prefillCompany,
  onPrefillConsumed,
}: {
  refreshMetadata: () => Promise<unknown>;
  // identity_pending（同名多主体待确认）跳转预填：非空时挂载即以该名发起快查，
  // 消费后回调清空，防止切页回来重复触发（与 chat prefill 同款防重复约定）。
  prefillCompany?: string;
  onPrefillConsumed?: () => void;
}) {
  const [channel, setChannel] = useState<"qcc" | "tyc" | "aiqicha">("qcc");
  const [company, setCompany] = useState("");
  // 本次结果对应的搜索词（发起检索时定格）：轮询期间用户改输入框也不会张冠李戴，
  // 主体确认靠它把搜索词登记成已绑码实体的别名（2026-12-09 修确认断链）。
  const [searchedFor, setSearchedFor] = useState("");
  const [browser, setBrowser] = useState<BrowserStatus | null>(null);
  const [result, setResult] = useState<LookupResult | null>(null);
  const [busy, setBusy] = useState(false);
  // 查询期间若在排队等浏览器，显示后端给的排队位；不排队或已出结果时为空。
  const [queueNote, setQueueNote] = useState("");
  const [startBusy, setStartBusy] = useState(false);
  const [bossBusy, setBossBusy] = useState(false);
  const [error, setError] = useState("");
  // 主体确认（2026-12-04）：候选卡片上提供「确认主体」入口——同名不同城的公司，
  // 绑定信用代码后全链对准一家，不再靠名字碰运气。
  const [picking, setPicking] = useState(false);
  useEffect(() => {
    let active = true;
    api<BrowserStatus>("/browser/status")
      .then((data) => {
        if (active) setBrowser(data);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);
  async function startBrowser() {
    setStartBusy(true);
    setError("");
    try {
      // 与岗位浏览器采集共用同一入口；公司快查渠道只要求打开站点首页完成登录/验证。
      const status = await post<BrowserStatus>(
        `/browser/start?source=${channel}`,
      );
      setBrowser(status);
      toast(status.message);
      await refreshMetadata();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setStartBusy(false);
    }
  }
  // 联动入口：在项目浏览器打开 Boss 上该公司的岗位检索；用户自己筛到满意后，
  // 回岗位页「从 Boss 导入」捕获本页（或开着逛即采集自动入篮）。
  async function openBoss() {
    if (!company.trim()) return;
    setBossBusy(true);
    setError("");
    try {
      const result = await openBossSearch(company.trim());
      if (result.status === "ok") toast(result.message);
      else toast(result.message, "error");
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBossBusy(false);
    }
  }
  // 快查已改后台任务（2026-12-09 B5）：响应立即返回 running 任务，这里轮询收尾后
  // 从任务载荷取卡片（服务端把卡片随任务带回并归档成证据）。面板的 busy 旋转即
  // 「正在查询」反馈；请求线程不再被 10~30s 的浏览器操作占住。
  // 浏览器被占用时快查走优先道排队（只需等当前持有者）：排队中的轮次不计入 60 轮上限
  // （taskPollBudget），并把排队位显示在面板上，不让用户对着旋转猜。
  async function pollLookup(taskId: string): Promise<LookupResult> {
    setQueueNote(""); // 上一次查询残留的排队位不带进来
    let latest: LookupResult = { task: { status: "running", message: "" } as Task, cards: [] };
    const budget = taskPollBudget(60);
    while (budget.tick(latest.task)) {
      await new Promise((resolve) =>
        setTimeout(resolve, budget.delay(latest.task, 1000)),
      );
      const wrapped = await getTask(taskId).catch(() => null);
      const task = wrapped?.task;
      if (!task) continue;
      latest = {
        task,
        cards: ((task as unknown as { cards?: LookupResult["cards"] }).cards ?? []) as LookupResult["cards"],
      };
      // 排队中把位次亮出来（「排队第 1 位，等待浏览器（正在执行：…）」）；轮到了就撤掉。
      setQueueNote(isQueuedTask(task) ? task.message : "");
      if (task.status !== "running" && task.status !== "pending") break;
    }
    return latest;
  }

  function applyResult(data: LookupResult) {
    setResult(data);
    // 未登录/需验证的结果同样要红色长提示，快查失败静悄悄会让用户以为查过了没这公司。
    if (taskSucceeded(data.task)) toast(data.task.message);
    else
      failedTaskToast(
        data.task,
        CHANNELS.find((item) => item.id === channel)?.name || channel,
      );
    if (data.cards.length) void refreshMetadata();
  }

  async function lookup(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setSearchedFor(company);
    try {
      const data = await post<LookupResult>("/company/lookup", {
        channel,
        company,
      });
      applyResult(await pollLookup(data.task.id));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }
  // identity_pending 跳转：预填公司名到输入框并立即发起一次快查（busy 由 lookup 自己管理）。
  // 消费一次即清空，切页回来不重复触发。
  useEffect(() => {
    const name = (prefillCompany || "").trim();
    if (!name) return;
    setCompany(name);
    onPrefillConsumed?.();
    void (async () => {
      setBusy(true);
      setError("");
      setSearchedFor(name);
      try {
        const data = await post<LookupResult>("/company/lookup", {
          channel,
          company: name,
        });
        applyResult(await pollLookup(data.task.id));
      } catch (err) {
        setError((err as Error).message);
      } finally {
        setBusy(false);
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prefillCompany]);
  return (
    <section className="lookup-panel paper-panel">
      <div className="section-heading">
        <div>
          <h2>公司快查</h2>
        </div>
      </div>
      <form onSubmit={lookup}>
        <div className="browser-fields">
          <div>
            <label className="field-label" htmlFor="lookup-channel">
              快查渠道
            </label>
            <select
              id="lookup-channel"
              value={channel}
              onChange={(event) =>
                setChannel(event.target.value as "qcc" | "tyc" | "aiqicha")
              }
            >
              {CHANNELS.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="field-label" htmlFor="lookup-company">
              公司名称
            </label>
            <input
              id="lookup-company"
              value={company}
              onChange={(event) => setCompany(event.target.value)}
              placeholder="例如：华为技术有限公司"
              required
              maxLength={120}
            />
          </div>
        </div>
        <div className="browser-form-actions">
          {!browser?.running && (
            <button
              className="button secondary"
              type="button"
              disabled={startBusy || busy}
              onClick={() => void startBrowser()}
            >
              {startBusy ? <span className="spinner" /> : null}打开专用浏览器
            </button>
          )}
          <button
            className="button secondary"
            type="button"
            disabled={bossBusy || busy || !company.trim()}
            title="在项目浏览器打开 Boss 上该公司的岗位检索；浏览器没开会自动拉起"
            onClick={() => void openBoss()}
          >
            {bossBusy ? <span className="spinner" /> : null}在 Boss 打开岗位
          </button>
          <button
            className="button primary"
            type="submit"
            disabled={busy || startBusy}
          >
            {busy ? <span className="spinner" /> : null}查询快照
          </button>
        </div>
      </form>
      <div className="browser-status">
        <span
          className={`connection-dot ${browser?.running ? "connected" : ""}`}
        />
        {browser?.message || "浏览器状态未知"}
      </div>
      {busy && queueNote && (
        <p className="lookup-message" role="status">
          {queueNote}
        </p>
      )}
      {result && (
        <div className="lookup-result">
          <p className="lookup-message" role="status">
            {result.task.message}
          </p>
          {Boolean(result.cards.length) && (
            <div className="lookup-cards">
              {result.cards.map((card) => {
                const url = safeUrl(card.url);
                return (
                  <article className="lookup-card" key={card.url + card.name}>
                    <div className="lookup-card-heading">
                      <strong>{card.name}</strong>
                      {url ? (
                        <a
                          className="external-link"
                          href={url}
                          target="_blank"
                          rel="noreferrer"
                        >
                          出处
                        </a>
                      ) : null}
                    </div>
                    <p className="lookup-fields">
                      {[
                        card.city ? `城市：${card.city}` : "",
                        card.legal_rep ? `法定代表人：${card.legal_rep}` : "",
                        card.credit_code ? `信用代码：${card.credit_code}` : "",
                        ...Object.entries(card.fields)
                          .filter(
                            ([label]) =>
                              label !== "地址" && label !== "统一社会信用代码",
                          )
                          .map(([label, value]) => `${label}：${value}`),
                      ].filter(Boolean).join(" · ") ||
                        "该页未给出更多结构化字段，原文已按快照保存"}
                    </p>
                  </article>
                );
              })}
            </div>
          )}
          {Boolean(result.cards.some((card) => card.credit_code)) && (
            <button
              type="button"
              className="text-button"
              onClick={() => setPicking(true)}
            >
              {result.cards.length === 1
                ? "补绑信用代码（确认这是目标公司）"
                : "确认目标主体（点选一家绑定信用代码）"}
            </button>
          )}
        </div>
      )}
      {picking && result && (
        <CompanyIdentityPicker
          company={searchedFor || company}
          searchKeyword={searchedFor || company}
          candidates={result.cards as IdentityCandidate[]}
          onClose={() => setPicking(false)}
          onConfirmed={() => setPicking(false)}
        />
      )}
      {error && (
        <p className="alert error" role="alert">
          {error}
        </p>
      )}
      <p className="tiny-label">
        仅读取公开页可见内容；遇到登录或验证时，请在项目浏览器内手动完成后重试，本应用不会自动绕过。
      </p>
    </section>
  );
}
