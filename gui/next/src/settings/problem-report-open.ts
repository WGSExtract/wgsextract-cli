import { DesktopResponseError, HttpStatusError } from "./api.ts";

export const PROBLEM_REPORT_ISSUE_PAGE = "https://github.com/WGSExtract/wgsextract-cli/issues/new";
export const PROBLEM_REPORT_NEW_ISSUE_URL = `${PROBLEM_REPORT_ISSUE_PAGE}?template=bug_report.yml`;

export type ProblemReportOpenFailure =
  | { kind: "network" }
  | { kind: "expired"; fallbackUrl: string }
  | { kind: "host"; fallbackUrl: string }
  | { kind: "unknown"; detail?: string; fallbackUrl: string };

export function shouldOpenDraftInBrowserTab(context: { localDesktop: boolean; remote: boolean }): boolean {
  return !context.localDesktop && !context.remote;
}

export function validatedProblemReportDraftUrl(raw: unknown): string | undefined {
  if (typeof raw !== "string" || !raw) return undefined;
  try {
    const parsed = new URL(raw);
    if (
      parsed.origin === "https://github.com" &&
      parsed.pathname === "/WGSExtract/wgsextract-cli/issues/new" &&
      parsed.searchParams.get("template") === "bug_report.yml" &&
      !parsed.username &&
      !parsed.password &&
      !parsed.hash
    ) {
      return parsed.toString();
    }
  } catch {
    return undefined;
  }
  return undefined;
}

export function openProblemReportDraftInBrowserTab(url: string): boolean {
  // Genuine noopener,noreferrer navigation; per the HTML spec window.open returns
  // null even on success when noopener is specified, so return whether a Window
  // handle was confirmed so callers can display neutral fallback copy when null.
  return window.open(url, "_blank", "noopener,noreferrer") !== null;
}

const NETWORK_BLOCKED_CODES = new Set(["network_disallowed", "network_off", "network_forbidden"]);
const EXPIRED_DRAFT_CODES = new Set(["expired", "draft_expired"]);

export function classifyProblemReportOpenError(err: unknown): ProblemReportOpenFailure {
  if (err instanceof DesktopResponseError) {
    if (err.code && NETWORK_BLOCKED_CODES.has(err.code)) {
      return { kind: "network" };
    }
    if (err.code && EXPIRED_DRAFT_CODES.has(err.code)) {
      return { kind: "expired", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL };
    }
    if (err.code === "open_failed") {
      return { kind: "host", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL };
    }
    // Preserve specific server errors (e.g. desktop_only or custom 5xx messages)
    // rather than misclassifying every 403 as network mode or every 500 as host opener.
    return {
      kind: "unknown",
      detail: err.message,
      fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
    };
  }
  if (err instanceof HttpStatusError && err.status === 409) {
    return { kind: "expired", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL };
  }
  return {
    kind: "unknown",
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  };
}
