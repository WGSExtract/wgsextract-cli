import { JobRequestError, type Job } from "./api.ts";
import { diagnosticAdvice, plainFailure } from "./failure-advice.ts";
import { jobsText as text } from "./text.ts";

export type ActionRecoverable = "reload" | "retry" | "settings";

export interface JobActionErrorInfo {
  title: string;
  detail?: string;
  code?: string;
  status?: number;
  recoverable?: ActionRecoverable;
}

export interface JobActionErrorOptions {
  fallback: string;
  actionLabel?: string;
  /** Keep `fallback` as the title on status conflicts (e.g. file receipt changes) while showing server detail. */
  preferFallbackTitle?: boolean;
}

export interface LogLoadErrorInfo {
  message: string;
  recoverable?: "reload" | "retry";
}

function serverMessageOf(error: JobRequestError): string | undefined {
  const raw = error.message.trim();
  if (!raw || raw === `Job request failed: ${error.status}`) return undefined;
  return raw;
}

function distinctDetail(title: string, candidate?: string): string | undefined {
  const trimmed = candidate?.trim();
  if (!trimmed || trimmed === title) return undefined;
  return trimmed;
}

function combineDetail(title: string, serverMessage?: string, help?: string): string | undefined {
  const serverDetail = distinctDetail(title, serverMessage);
  const helpDetail = distinctDetail(title, help);
  if (serverDetail && helpDetail && serverDetail !== helpDetail) {
    return `${serverDetail} ${helpDetail}`;
  }
  return serverDetail ?? helpDetail;
}

function fallbackTitle(options: JobActionErrorOptions): string {
  if (options.preferFallbackTitle || !options.actionLabel) return options.fallback;
  return `${options.actionLabel}: ${options.fallback}`;
}

export function describeJobActionError(error: unknown, options: JobActionErrorOptions): JobActionErrorInfo {
  if (error instanceof JobRequestError) {
    const { code, status } = error;
    const serverMessage = serverMessageOf(error);
    if (code === "setup_required") {
      return { title: plainFailure({ code }), code, status };
    }

    if (code === "path_not_allowed") {
      return {
        title: text.pathIssue,
        detail: distinctDetail(text.pathIssue, serverMessage),
        code,
        status,
        recoverable: "settings",
      };
    }
    if (code === "job_rerun_original_tool") {
      return {
        title: text.downloadResumeHelp,
        detail: distinctDetail(text.downloadResumeHelp, serverMessage),
        code,
        status,
      };
    }
    if (code === "job_server_unavailable") {
      return {
        title: text.actionUnavailable,
        detail: distinctDetail(text.actionUnavailable, serverMessage),
        code,
        status,
        recoverable: "retry",
      };
    }
    if (code === "job_active") {
      return {
        title: text.removeHistoryActiveError,
        detail: distinctDetail(text.removeHistoryActiveError, serverMessage),
        code,
        status,
      };
    }
    if (code === "use_type_disallowed") {
      const advice = diagnosticAdvice({ code, message: serverMessage });
      const title = advice?.title ?? serverMessage ?? fallbackTitle(options);
      return {
        title,
        detail: combineDetail(title, serverMessage, advice?.help),
        code,
        status,
        recoverable: "settings",
      };
    }

    if (status === 401) {
      return {
        title: text.actionSessionExpired,
        detail: distinctDetail(text.actionSessionExpired, serverMessage),
        code,
        status,
        recoverable: "reload",
      };
    }
    if (status === 404 || code === "unknown_job" || code === "job_not_found") {
      const title = options.preferFallbackTitle ? options.fallback : text.actionJobMissing;
      return {
        title,
        detail: distinctDetail(title, serverMessage),
        code,
        status,
      };
    }

    const advice = code ? diagnosticAdvice({ code, message: serverMessage }) : undefined;
    if (advice) {
      return {
        title: advice.title,
        detail: combineDetail(advice.title, serverMessage, advice.help),
        code,
        status,
        recoverable: advice.href?.startsWith("/next/settings") ? "settings" : undefined,
      };
    }

    if (status === 409) {
      if (options.preferFallbackTitle) {
        return {
          title: options.fallback,
          detail: distinctDetail(options.fallback, serverMessage),
          code,
          status,
          recoverable: "retry",
        };
      }
      if (serverMessage) {
        return { title: serverMessage, code, status };
      }
      if (code === "finished" || code === "already_finished") {
        return { title: text.actionAlreadyFinished, code, status };
      }
      return { title: fallbackTitle(options), code, status };
    }

    if (status === 400 || status === 422) {
      return {
        title: serverMessage ?? fallbackTitle(options),
        code,
        status,
      };
    }

    if (status === 502 || status === 503 || status === 504) {
      const title = options.preferFallbackTitle ? options.fallback : (serverMessage ?? fallbackTitle(options));
      return {
        title,
        detail: options.preferFallbackTitle ? distinctDetail(title, serverMessage) : undefined,
        code,
        status,
        recoverable: "retry",
      };
    }

    if (serverMessage) {
      if (options.preferFallbackTitle) {
        return {
          title: options.fallback,
          detail: distinctDetail(options.fallback, serverMessage),
          code,
          status,
        };
      }
      return { title: serverMessage, code, status };
    }

    return { title: fallbackTitle(options), code, status };
  }

  if (error instanceof Error) {
    const title = fallbackTitle(options);
    const networkLike = error instanceof TypeError || error.name === "AbortError" || error.name === "TimeoutError";
    return {
      title,
      detail: distinctDetail(title, error.message),
      recoverable: networkLike ? "retry" : undefined,
    };
  }

  return { title: fallbackTitle(options) };
}

export function describeLogLoadError(error: unknown): LogLoadErrorInfo {
  if (error instanceof JobRequestError) {
    if (error.status === 404 || error.code === "unknown_job" || error.code === "job_not_found") {
      return { message: text.logMissing };
    }
    if (error.status === 401) {
      return { message: text.logSessionExpired, recoverable: "reload" };
    }
    if (
      error.status === 502 ||
      error.status === 503 ||
      error.status === 504 ||
      error.code === "job_server_unavailable"
    ) {
      return { message: text.logUnavailable, recoverable: "retry" };
    }
    const serverMessage = serverMessageOf(error);
    if (serverMessage) {
      return { message: serverMessage, recoverable: "retry" };
    }
    return { message: text.logFailed, recoverable: "retry" };
  }
  if (
    error instanceof TypeError ||
    (error instanceof Error && (error.name === "AbortError" || error.name === "TimeoutError"))
  ) {
    return { message: text.logUnavailable, recoverable: "retry" };
  }
  return { message: text.logFailed, recoverable: "retry" };
}

export function formatTechnicalMeta(info: Pick<JobActionErrorInfo, "code" | "status">): string | undefined {
  const parts: string[] = [];
  if (typeof info.status === "number" && info.status > 0) parts.push(`HTTP ${info.status}`);
  if (info.code) parts.push(info.code);
  return parts.length ? parts.join(" · ") : undefined;
}

export function formatJobErrorSummary(job: Pick<Job, "status" | "error" | "failure" | "result">): string | undefined {
  const diagnostic =
    job.error || job.result?.error
      ? {
          ...job.error,
          ...job.result?.error,
        }
      : undefined;
  const rawMessage = diagnostic?.code === "setup_required" ? undefined : diagnostic?.message?.trim();
  const base =
    rawMessage ||
    (job.status === "failed" || job.status === "interrupted"
      ? plainFailure(diagnostic, job.failure, text.unknownDiagnostic)
      : undefined);
  if (!base) return undefined;
  return diagnostic?.code ? `${base} (${diagnostic.code})` : base;
}
