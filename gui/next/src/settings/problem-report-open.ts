import { DesktopResponseError, HttpStatusError } from "./api.ts";

export const PROBLEM_REPORT_ISSUE_PAGE = "https://github.com/WGSExtract/wgsextract-cli/issues/new";
export const PROBLEM_REPORT_NEW_ISSUE_URL = `${PROBLEM_REPORT_ISSUE_PAGE}?template=bug_report.yml`;

export type ProblemReportOpenFailure =
  | { kind: "network" }
  | { kind: "expired"; fallbackUrl: string }
  | { kind: "popup"; fallbackUrl: string }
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
      parsed.protocol === "https:" &&
      parsed.hostname === "github.com" &&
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

export function classifyProblemReportOpenError(err: unknown): ProblemReportOpenFailure {
  const status = err instanceof DesktopResponseError || err instanceof HttpStatusError ? err.status : undefined;
  const code = err instanceof DesktopResponseError ? err.code : undefined;
  if (status === 403 || code === "network_disallowed") {
    return { kind: "network" };
  }
  if (status === 409 || code === "expired") {
    return { kind: "expired", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL };
  }
  if (code === "open_failed" || status === 500) {
    return { kind: "host", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL };
  }
  return {
    kind: "unknown",
    detail: err instanceof DesktopResponseError ? err.message : undefined,
    fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL,
  };
}
