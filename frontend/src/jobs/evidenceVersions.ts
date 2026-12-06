import type { Evidence } from "../api";

// 证据版本合并展示（2026-12-06 批次 3 D9 存量 half）：同公司同标题多条记录是
// 「同一规则不同时间算出的版本」（本机计算每轮重算落一行、平台自述每次详情读取落一行），
// 平铺让同名卡淹没列表。合并键 = company + title：与 save_evidence 的 identity 维度
// 一致（正文哈希不同仍算同一条目的版本，历史照常可展开回看）。
export type EvidenceGroup = {
  key: string;
  latest: Evidence;
  versions: Evidence[]; // 新→旧（调用方已按 rowid 倒序返回，直接保持）
};

export function groupEvidenceVersions(items: Evidence[]): EvidenceGroup[] {
  const groups: EvidenceGroup[] = [];
  const byKey = new Map<string, EvidenceGroup>();
  for (const item of items) {
    const key = `${item.company}\u0000${item.title}`;
    const existing = byKey.get(key);
    if (existing) {
      existing.versions.push(item);
      continue;
    }
    const group: EvidenceGroup = { key, latest: item, versions: [item] };
    byKey.set(key, group);
    groups.push(group);
  }
  return groups;
}

/** 「N 个版本 · 最新 M/D」的合并行副标（仅多版本时使用）。 */
export function versionCountLabel(versions: Evidence[]): string {
  if (versions.length <= 1) return "";
  const latestAt = versions[0]?.collected_at || "";
  const matched = latestAt.match(/^\d{4}-(\d{2})-(\d{2})/);
  return `${versions.length} 个版本${matched ? ` · 最新 ${matched[1]}/${matched[2]}` : ""}`;
}
