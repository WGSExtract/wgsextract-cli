import { isRecord, isStringArray } from "../../json.ts";

type Visit = { path: string; id: string; openExamples?: readonly string[] };
export type ReadingPosition = {
  path: string;
  href: string;
  entryId?: string;
  linkIndex: number;
  top?: number;
  glossaryQuery: string;
  fromShell?: boolean;
};

function isVisit(value: unknown): value is Visit {
  return (
    isRecord(value) &&
    typeof value.path === "string" &&
    typeof value.id === "string" &&
    (value.openExamples === undefined || isStringArray(value.openExamples))
  );
}

function isPosition(value: unknown): value is ReadingPosition {
  return (
    isRecord(value) &&
    typeof value.path === "string" &&
    typeof value.href === "string" &&
    typeof value.linkIndex === "number" &&
    typeof value.glossaryQuery === "string" &&
    (value.entryId === undefined || typeof value.entryId === "string") &&
    (value.top === undefined || typeof value.top === "number") &&
    (value.fromShell === undefined || typeof value.fromShell === "boolean")
  );
}

export function learnHistory(state: unknown = history.state) {
  const { learnVisit, learnPosition, ...rest } = isRecord(state) ? state : {};
  return {
    ...rest,
    ...(isVisit(learnVisit) && { learnVisit }),
    ...(isPosition(learnPosition) && { learnPosition }),
  };
}
