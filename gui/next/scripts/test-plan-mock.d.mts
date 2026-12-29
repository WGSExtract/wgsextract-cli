import type { ValidatedPlanStep } from "./test-plan-schema.mjs";

export const MICROARRAY_FORMAT_LABELS: Readonly<Record<string, string>>;

export function normalizeMicroarrayFormats(rawFormats: unknown): string[];

export function assertSubmittedPayloadMatches(
  op: string,
  declaredParams: Record<string, unknown> | undefined,
  submittedPayload: Record<string, unknown> | null | undefined,
  options?: {
    resolvedInputs?: { values: Record<string, string>; options: Record<string, string[]> };
    workspace?: string;
    outDir?: string;
  }
): void;

export interface ApiOpObserver {
  getObservedOps(): Map<string, string>;
  getLastSubmittedJobId?(op: string): string | null;
  getJobStatus?(jobId: string): string | undefined;
  pollJobStatus?(jobId: string, options: { deadline: number }): Promise<void>;
  pollOpStatus?(op: string, options?: { deadline?: number }): Promise<void>;
}

/** One request the runner can verify, numbered by when the request started. */
export interface ObservedRequest {
  sequence: number;
  kind: "operation" | "estimate" | "reference";
  path: string;
  /** Operation name for `operation` and `estimate` requests. */
  op?: string | null;
  /** The POST body; for `estimate` requests, the `params` it checked. */
  payload: Record<string, unknown>;
  /** False from request start until its response (for `reference`, its body) arrives or it fails. */
  settled: boolean;
  /** The request failed or answered with an HTTP error, so it started no job. */
  failed: boolean;
  jobId: string | null;
}

export interface StepRequestObserver {
  getRequestBoundary(): number;
  getRequestsSince(boundary: number): ObservedRequest[];
}

export interface RealApiObserver extends ApiOpObserver, StepRequestObserver {
  getJobStatus(jobId: string): string | undefined;
  pollJobStatus(jobId: string, options: { deadline: number }): Promise<void>;
  getExternalRequestsBlocked(): number;
  pollOpStatus(op: string, options?: { deadline?: number }): Promise<void>;
  clearStepOps(): void;
}

export function attachRealApiObserver(
  page: {
    on(event: "request" | "requestfailed" | "response", listener: (value: unknown) => void): void;
    request?: {
      get(url: string, options?: { timeout?: number }): Promise<{ ok(): boolean; json(): Promise<unknown> }>;
    };
  },
  options: { baseUrl: string }
): RealApiObserver;

export interface MockDesktopBridge extends ApiOpObserver, StepRequestObserver {
  getJobStatus(jobId: string): string | undefined;
  getExternalRequestsBlocked(): number;
  clearStepOps(): void;
}

export function attachMockDesktopBridge(
  page: unknown,
  options: { baseUrl: string; allowNetwork: boolean; workspace: string; log: (message: string) => void }
): Promise<MockDesktopBridge>;

export function assertApiOpStatus(options: {
  op: string;
  expected?: "ok" | "submitted" | "succeeded";
  observer: ApiOpObserver;
  timeoutMs?: number;
  wait?: (ms: number) => Promise<void>;
  signal?: AbortSignal;
  log?: (message: string) => void;
}): Promise<string>;

export function executeBrowserStep(
  page: unknown,
  step: ValidatedPlanStep,
  context: {
    baseUrl: string;
    observer: ApiOpObserver & StepRequestObserver & { clearStepOps(): void };
    resolvedInputs: { values: Record<string, string>; options: Record<string, string[]> };
    workspace: string;
    outDir: string;
    signal?: AbortSignal;
    log: (message: string) => void;
  }
): Promise<Array<{ op: string; status: string }>>;
