import type { Params } from "../tools/schema.ts";

export interface BatchPreparation {
  signal: AbortSignal;
  track: (jobId: string) => Promise<void>;
}

export type BatchEligibility =
  | {
      kind: "eligible";
      op: string;
      params: Params;
      creates: string;
      jobId?: string;
      query?: boolean;
      prepare?: (control: BatchPreparation) => Promise<void>;
    }
  | { kind: "decision" | "redundant"; reason: string };

export interface BatchItem {
  id: string;
  sourceKey: string;
  label: string;
  person?: { id: string; name: string };
  warning?: string;
  resultHref?: (id: string) => string;
  savedHref?: string;
  eligibility: BatchEligibility;
}

export interface BatchPlan {
  title: string;
  activity: string;
  explanation: string;
  items: BatchItem[];
  consent?: string;
  estimates?: { label: string; value: string }[];
  notes?: string[];
  skippedLabel?: string;
  ungroupedLabel?: string;
  staleReason?: string;
  durableAnalysis?: string;
  durableCallers?: true;
}

export const eligibleItems = (plan: BatchPlan) =>
  plan.items.filter(({ eligibility }) => eligibility.kind === "eligible");

export function groupItems(items: BatchItem[], ungroupedLabel = "Not assigned") {
  const groups = new Map<string, { name: string; items: BatchItem[] }>();
  for (const item of items) {
    const key = item.person?.id ?? "";
    let group = groups.get(key);
    if (!group) {
      group = { name: item.person?.name ?? ungroupedLabel, items: [] };
      groups.set(key, group);
    }
    group.items.push(item);
  }
  return [...groups.values()];
}
