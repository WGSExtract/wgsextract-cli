import { message } from "../locale.ts";
import type { Person } from "../library.ts";
import type { Diagnostic } from "../tools/api.ts";
import type { Params } from "../tools/schema.ts";

export type BatchPerson = Pick<Person, "id" | "name" | "avatar">;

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
  | { kind: "decision"; reason: string; diagnostic?: Partial<Diagnostic> }
  | { kind: "redundant"; reason: string };

export interface BatchItem {
  id: string;
  sourceKey: string;
  label: string;
  person?: BatchPerson;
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

export function groupItems(items: BatchItem[], ungroupedLabel = message("next.shell.unassigned")) {
  const groups = new Map<string, { name: string; person?: BatchPerson; items: [BatchItem, ...BatchItem[]] }>();
  for (const item of items) {
    const key = item.person?.id ?? "";
    const group = groups.get(key);
    if (!group) {
      groups.set(key, { name: item.person?.name ?? ungroupedLabel, person: item.person, items: [item] });
    } else {
      group.items.push(item);
    }
  }
  return [...groups.values()];
}
