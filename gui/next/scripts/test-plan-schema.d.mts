export const PLAN_SCHEMA_VERSION: 1;
export const REPORT_SCHEMA_VERSION: 1;
export const NEXT_ROOT: string;
export const REPO_ROOT: string;
export const SHIPPED_PLANS_DIR: string;
export const DEFAULT_OUT_ROOT: string;

export const VALID_STEP_KINDS: readonly ["setup", "navigate", "inventory", "reference-action", "task"];
export const VALID_CONSENT_KINDS: readonly ["download", "destructive", "health"];
export const VALID_ACTION_TYPES: readonly string[];
export const VALID_ASSERTION_TYPES: readonly string[];
export const ACTION_REQUEST_PATHS: readonly ["/api/next/references/check", "/api/next/references/download"];

export interface PlanConsent {
  kind: "download" | "destructive" | "health";
  label?: string;
  resource?: string;
}

/** The POST body subset a `click` or `review-consent` action must send to a job-starting endpoint. */
export interface PlanActionRequest {
  path: (typeof ACTION_REQUEST_PATHS)[number];
  body: Record<string, unknown>;
}

export interface PlanAction {
  type: string;
  role?: string;
  name?: string;
  label?: string;
  text?: string;
  value?: string;
  exact?: boolean;
  state?: "visible" | "hidden" | "detached";
  triggerRole?: string;
  triggerName?: string;
  dialogName?: string;
  confirmName?: string;
  buttonName?: string;
  request?: PlanActionRequest;
}

export interface PlanAssertion {
  type: string;
  region?: string;
  pattern?: string;
  name?: string;
  text?: string;
  role?: string;
  exact?: boolean;
  op?: string;
  status?: "ok" | "succeeded" | "submitted";
}

export interface ValidatedPlanStep {
  id: string;
  title: string;
  kind: "setup" | "navigate" | "inventory" | "reference-action" | "task";
  route: string;
  op: string | null;
  dependsOn: string[];
  requiresNetwork: boolean;
  consent: PlanConsent | null;
  params: Record<string, unknown>;
  presetParams?: string[];
  actions: PlanAction[];
  assertions: PlanAssertion[];
  timeoutMs: number;
}

export interface ValidatedPlan {
  schemaVersion: 1;
  id: string;
  title: string;
  description: string;
  classicSource: string | null;
  requiresNetwork: boolean;
  networkSteps: string[];
  consentSteps: Array<PlanConsent & { stepId: string }>;
  executionOrder: string[];
  inputs: {
    values: Record<string, string>;
    options: Record<string, string[]>;
  };
  overrides: {
    allowed: string[];
    required: string[];
    defaults: Record<string, string>;
  };
  steps: ValidatedPlanStep[];
}

export class PlanValidationError extends Error {
  readonly code: string;
  readonly details: string[];
  constructor(message: string, options?: { code?: string; details?: string[] });
}

export class NetworkPolicyError extends PlanValidationError {
  readonly planId: string;
  readonly networkSteps: string[];
  constructor(planId: string, networkSteps: string[]);
}

export function assertSafePathValue(
  value: unknown,
  fieldName: string,
  options?: { allowAbsolute?: boolean; allowRelative?: boolean }
): void;

export function assertSafeInternalRoute(route: unknown, context: string): void;

export function resolvePlanPath(planPath: string, options?: { cwd?: string; allowedRoot?: string }): string;

export function resolveOutputDir(outDir?: string | null, options?: { cwd?: string; repoRoot?: string }): string;

export function validatePlan(raw: unknown): ValidatedPlan;

export function parseOverrideKey(rawKey: string): { planId: string | null; key: string };

export function selectPlanOverrides(
  planId: string,
  rawOverrides?: Record<string, string>,
  options?: { knownPlanIds?: Iterable<string> }
): Record<string, string>;

export function resolvePlanInputs(
  plan: ValidatedPlan,
  rawOverrides?: Record<string, string>,
  options?: { workspace?: string; outDir?: string; mode?: "dry-run" | "mock" | "real"; knownPlanIds?: Iterable<string> }
): { values: Record<string, string>; options: Record<string, string[]> };

export function assertNetworkPolicy(plan: ValidatedPlan, options?: { allowNetwork?: boolean }): void;

export function loadPlanFile(
  planPath: string,
  options?: { cwd?: string; allowedRoot?: string }
): { plan: ValidatedPlan; planPath: string };

export function listShippedPlanPaths(plansDir?: string): string[];
