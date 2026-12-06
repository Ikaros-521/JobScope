import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { toast } from "../toast";
import { EvidenceCard } from "../EvidenceCard";
import { Pagination } from "../Pagination";
import { emptyPage } from "../Pagination";
import { groupEvidenceVersions, versionCountLabel } from "./evidenceVersions";
import type { Evidence, PageInfo } from "../api";

// 详情页「证据资料」子列表：按岗位拉取证据并分页（自 JobResearch.tsx 拆出）。
export function JobEvidence({
  jobId,
  focus = "",
}: {
  jobId: string;
  focus?: string;
}) {
  const [items, setItems] = useState<Evidence[]>([]);
  const [info, setInfo] = useState<PageInfo>(emptyPage);
  const [busy, setBusy] = useState(false);
  const request = useRef(0);
  async function load(page = 1) {
    const token = ++request.current;
    setBusy(true);
    try {
      const data = await api<PageInfo & { evidence: Evidence[] }>(
        `/jobs/${encodeURIComponent(jobId)}/evidence?page=${page}&page_size=10`,
      );
      if (token === request.current) {
        setItems(data.evidence);
        setInfo(data);
      }
    } catch (err) {
      if (token === request.current) toast((err as Error).message, "error");
    } finally {
      if (token === request.current) setBusy(false);
    }
  }
  useEffect(() => {
    void load();
    return () => {
      request.current++;
    };
  }, [jobId]);
  // 求职参考里的「出处」跳到这里：命中那条证据时展开并滚过去，让它自己开口说来源。
  useEffect(() => {
    if (!focus) return;
    const target = document.getElementById(`evidence-entry-${focus}`);
    if (!target) return;
    target.querySelector("details")?.setAttribute("open", "");
    target.scrollIntoView({ block: "center" });
  }, [focus, items]);
  return (
    <>
      {/* 版本合并（批次 3 D9 存量 half）：同公司同标题（同名卡）只展示最新一张，
          多版本时副标注明「N 个版本 · 最新 M/D」，展开可逐版回看——
          本机计算每轮重算落一行、平台自述每次详情读取落一行，平铺会让同名卡淹没列表。 */}
      {groupEvidenceVersions(items).map((group) => (
        <div
          key={group.key}
          id={`evidence-entry-${group.latest.id}`}
          className={group.latest.id === focus ? "evidence-focus" : undefined}
        >
          {group.versions.length > 1 && (
            <p className="tiny-label evidence-versions-label">
              {versionCountLabel(group.versions)}
            </p>
          )}
          <EvidenceCard evidence={group.latest} />
          {group.versions.length > 1 && (
            <details className="evidence-history">
              <summary className="tiny-label">历史版本</summary>
              {group.versions.slice(1).map((item) => (
                <EvidenceCard key={item.id} evidence={item} />
              ))}
            </details>
          )}
        </div>
      ))}
      <Pagination
        info={info}
        label="岗位证据"
        busy={busy}
        onPage={(page) => void load(page)}
      />
    </>
  );
}
