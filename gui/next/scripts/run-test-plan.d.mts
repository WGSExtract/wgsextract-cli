export interface RunnerArgs {
  help: boolean;
  plan?: string | null;
  all?: boolean;
  dryRun?: boolean;
  mode?: "mock" | "real";
  allowNetwork?: boolean;
  out?: string | null;
  overrides?: Record<string, string>;
  url?: string | null;
  serverJson?: string | null;
  chromium?: string | null;
}

export interface StepReport {
  id: string;
  title: string;
  kind: string;
  route: string;
  op: string | null;
  dependsOn: string[];
  requiresNetwork: boolean;
  consent: { kind: string; label?: string; resource?: string } | null;
  status: "passed" | "failed" | "skipped" | "planned";
  durationMs: number;
  logFile: string | null;
  observedOps: Array<{ op: string; status: string }>;
  error: { name: string; code: string; message: string } | null;
}

export type RunStatus = "passed" | "failed" | "aborted";

export interface PlanReport {
  schemaVersion: 1;
  runner: "wgsextract-next-test-plan";
  mode: "mock" | "real";
  dryRun: boolean;
  network: {
    required: boolean;
    allowed: boolean;
    effective: "offline" | "mock-simulated" | "online";
    networkSteps: string[];
    consentSteps: Array<{ stepId: string; kind: string; label?: string; resource?: string }>;
    externalRequestsBlocked: number;
  };
  plan: {
    id: string;
    title: string;
    path: string;
    schemaVersion: 1;
  };
  status: RunStatus;
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  outDir: string | null;
  summary: {
    total: number;
    passed: number;
    failed: number;
    skipped: number;
    planned: number;
  };
  resolvedInputs: {
    values: Record<string, string>;
    options: Record<string, string[]>;
  };
  steps: StepReport[];
  error: { name: string; code: string; message: string } | null;
}

export interface RunPlanDeps {
  startServer?: (options: Record<string, unknown>) => Promise<{ url: string; stop(): Promise<void> }>;
  launchBrowser?: (options: Record<string, unknown>) => Promise<{
    newContext(options?: Record<string, unknown>): Promise<{
      newPage(): Promise<{ close(): Promise<void> }>;
      close(): Promise<void>;
    }>;
    close(): Promise<void>;
  }>;
  attachObserver?: (
    page: unknown,
    options: { baseUrl: string; log: (line: string) => void }
  ) =>
    | Promise<{
        getExternalRequestsBlocked(): number;
        getObservedOps(): Map<string, string>;
        getRequestBoundary?(): number;
        getRequestsSince?(boundary: number): unknown[];
        clearStepOps(): void;
      }>
    | {
        getExternalRequestsBlocked(): number;
        getObservedOps(): Map<string, string>;
        getRequestBoundary?(): number;
        getRequestsSince?(boundary: number): unknown[];
        clearStepOps(): void;
      };
  executeStep?: (
    page: unknown,
    step: { id: string; op: string | null; params: Record<string, unknown> },
    context: Record<string, unknown>
  ) => Promise<Array<{ op: string; status: string }>>;
}

export interface RunPlanOptions {
  planPath: string;
  mode?: "mock" | "real";
  dryRun?: boolean;
  allowNetwork?: boolean;
  outDir?: string | null;
  overrides?: Record<string, string>;
  url?: string | null;
  serverJson?: string | null;
  chromiumPath?: string | null;
  allowedRoot?: string;
  cwd?: string;
  signal?: AbortSignal;
  knownPlanIds?: Iterable<string>;
  _deps?: RunPlanDeps;
}

export interface AggregatePlanReport {
  schemaVersion: 1;
  runner: "wgsextract-next-test-plan";
  mode: "mock" | "real";
  dryRun: boolean;
  allowNetwork: boolean;
  status: RunStatus;
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  plans: Array<{
    id: string;
    title: string;
    status: RunStatus;
    durationMs: number;
    summary: PlanReport["summary"];
    network: PlanReport["network"];
    reportPath: string | null;
  }>;
  error: { name: string; code: string; message: string } | null;
}

export function parseRunnerArgs(argv?: string[]): RunnerArgs;

export function terminateChildGracefully(
  child: unknown,
  options?: { stopChild?: (child: unknown, signal?: string) => void; killTimeoutMs?: number }
): Promise<void>;

export function waitForChildStartup<T>(
  child: unknown,
  options: {
    waitForReady: (controls: {
      resolve: (value: T) => void;
      reject: (error: Error) => void;
      getLogs: () => string;
    }) => (() => void) | void;
    signal?: AbortSignal;
    timeoutMs?: number;
    label?: string;
    stopChild?: (child: unknown, signal?: string) => void;
    killTimeoutMs?: number;
  }
): Promise<{ value: T; stop(): Promise<void> }>;

export function startRealServer(options: {
  url?: string | null;
  serverJson?: string | null;
  workspaceDir: string;
  signal?: AbortSignal;
  _deps?: Record<string, unknown>;
}): Promise<{ url: string; stop(): Promise<void> }>;

export function runTestPlan(options: RunPlanOptions): Promise<{ report: PlanReport; reportPath: string | null }>;

export function runAllTestPlans(
  options: Omit<RunPlanOptions, "planPath" | "allowedRoot"> & { plansDir?: string }
): Promise<{
  report: AggregatePlanReport;
  reportPath: string | null;
  results: Array<{ report: PlanReport; reportPath: string | null }>;
}>;
