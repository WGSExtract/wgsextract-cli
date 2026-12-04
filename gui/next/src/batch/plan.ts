import type { Params } from "../tools/schema.ts";

export type BatchEligibility =
  | { kind: "eligible"; op: string; params: Params; creates: string }
  | { kind: "decision" | "redundant"; reason: string };

export interface BatchItem {
  id: string;
  sourceKey: string;
  label: string;
  person?: { id: string; name: string };
  eligibility: BatchEligibility;
}

export interface BatchPlan {
  title: string;
  activity: string;
  explanation: string;
  items: BatchItem[];
  consent?: string;
}

export const eligibleItems = (plan: BatchPlan) => plan.items.filter(({ eligibility }) => eligibility.kind === "eligible");

export function groupItems(items: BatchItem[]) {
  const groups = new Map<string, { name: string; items: BatchItem[] }>();
  for (const item of items) {
    const key = item.person?.id ?? "";
    let group = groups.get(key);
    if (!group) {
      group = { name: item.person?.name ?? "Not assigned", items: [] };
      groups.set(key, group);
    }
    group.items.push(item);
  }
  return [...groups.values()];
}
