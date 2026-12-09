import { useEffect, useState } from "react";
import { Button } from "./ui";
import { confirmCompanyIdentity, safeUrl } from "./api";
import { toast } from "./toast";

// 主体确认面板（2026-12-04）：同名多主体是常态，名字只是搜索词、统一社会信用代码才是身份。
// 用户从候选中点选一家并确认后，实体绑定信用代码进入 confirmed 态——信号采集按码选卡、
// 归并扫描按码互斥，同名不同城的公司从此各自独立。N 选一列表，不用 ConfirmDialog（二选一框），
// 复用同一 modal 样式约定；绑定可逆（可在快查页重绑），不走 danger。

export type IdentityCandidate = {
  name: string;
  url?: string;
  city?: string;
  legal_rep?: string;
  credit_code?: string;
  founded?: string;
};

export function CompanyIdentityPicker({
  company,
  searchKeyword,
  candidates,
  onClose,
  onConfirmed,
}: {
  // company 是发起检索的原始搜索词（岗位侧常是简称）：只用于文案与随确认登记为
  // 已选主体实体的别名（2026-12-09 修确认断链）；绑定路径参数用所选卡片的工商名。
  company: string;
  searchKeyword?: string;
  candidates: IdentityCandidate[];
  onClose: () => void;
  onConfirmed: (message: string) => void;
}) {
  const [selected, setSelected] = useState<string>("");
  const [busy, setBusy] = useState(false);
  // 无码候选不能确认（码是身份本体）；有码候选默认选中第一家，减少一次点击。
  const withCode = candidates.filter(
    (item): item is IdentityCandidate & { credit_code: string } =>
      Boolean(item.credit_code),
  );
  useEffect(() => {
    if (!selected && withCode.length) setSelected(withCode[0].credit_code);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  async function confirm() {
    const chosen = candidates.find(
      (item): item is IdentityCandidate & { credit_code: string } =>
        item.credit_code === selected,
    );
    if (!chosen) return;
    setBusy(true);
    try {
      const result = await confirmCompanyIdentity(
        chosen.name,
        chosen.credit_code,
        searchKeyword || company,
      );
      toast(result.message);
      onConfirmed(result.message);
      onClose();
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="modal-backdrop" onMouseDown={(event) => {
      if (event.target === event.currentTarget && !busy) onClose();
    }}>
      <section className="modal paper-panel confirm-modal" role="dialog" aria-modal="true" aria-labelledby="identity-picker-title">
        <h2 id="identity-picker-title">确认目标公司主体</h2>
        <p className="muted body-small">
          「{company}」检索到 {candidates.length} 家候选。名字只是搜索词，请点选你要查的那家公司
          （以统一社会信用代码为准），确认后后续采集将始终对准这家公司。城市只作参考，不代表你要找的那家。
        </p>
        <div className="identity-candidates">
          {candidates.map((item) => {
            const url = safeUrl(item.url || "");
            const code = item.credit_code || "";
            const active = selected === code;
            return (
              <button
                key={item.url + item.name}
                type="button"
                className={`identity-candidate${active ? " active" : ""}${code ? "" : " disabled"}`}
                disabled={!code || busy}
                onClick={() => code && setSelected(code)}
              >
                <span className="identity-candidate-name">
                  <strong>{item.name}</strong>
                  {url ? (
                    <a className="external-link" href={url} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>
                      出处
                    </a>
                  ) : null}
                </span>
                <span className="identity-candidate-meta">
                  {[
                    item.city ? `城市：${item.city}` : "",
                    item.legal_rep ? `法定代表人：${item.legal_rep}` : "",
                    item.founded ? `成立：${item.founded}` : "",
                    code ? `信用代码：${code}` : "未解析到信用代码（不可确认）",
                  ].filter(Boolean).join(" · ")}
                </span>
              </button>
            );
          })}
        </div>
        <div className="modal-actions">
          <Button onClick={confirm} disabled={!selected || busy}>
            {busy ? "确认中…" : "确认主体"}
          </Button>
          <Button onClick={onClose} disabled={busy}>取消</Button>
        </div>
      </section>
    </div>
  );
}
