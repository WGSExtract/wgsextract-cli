import { lstatSync, readdirSync, readFileSync, readlinkSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const PLAN_SCHEMA_VERSION = 1;
export const REPORT_SCHEMA_VERSION = 1;

export const NEXT_ROOT = fileURLToPath(new URL("..", import.meta.url));
export const REPO_ROOT = path.resolve(NEXT_ROOT, "../..");
export const SHIPPED_PLANS_DIR = path.join(NEXT_ROOT, "test-plans");
export const DEFAULT_OUT_ROOT = path.join(REPO_ROOT, "out", "next-test-plans");

export const VALID_STEP_KINDS = Object.freeze(["setup", "navigate", "inventory", "reference-action", "task"]);
export const VALID_CONSENT_KINDS = Object.freeze(["download", "destructive", "health"]);
export const VALID_ACTION_TYPES = Object.freeze([
  "click",
  "fill",
  "check",
  "uncheck",
  "select",
  "wait",
  "review-consent",
  "check-inputs",
  "submit-task",
]);
export const VALID_ASSERTION_TYPES = Object.freeze([
  "url",
  "heading",
  "text",
  "visible",
  "absent",
  "no-horizontal-overflow",
  "api-op",
  "job-result",
]);
// Job-starting endpoints whose POST body a `click` or `review-consent` action can declare in `request`.
export const ACTION_REQUEST_PATHS = Object.freeze(["/api/next/references/check", "/api/next/references/download"]);
// Actions that apply or verify `step.params`; any other step that declares params would leave them unused.
const PARAM_CONSUMING_ACTION_TYPES = new Set(["check-inputs", "submit-task"]);

const KEBAB_ID_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const INPUT_KEY_RE = /^[a-zA-Z][a-zA-Z0-9_.-]*$/;
const OP_NAME_RE = /^[a-z][a-z0-9-]*(?:\/[a-z][a-z0-9-]*)*$/;
const INTERNAL_ROUTE_RE = /^\/next(?:\/[A-Za-z0-9._~:/?#[\]@!$&'()*+,;=%-]*)?$/;
const TRAVERSAL_SEGMENT_RE = /(?:^|[\\/])\.\.(?:$|[\\/])/;
const ENCODED_TRAVERSAL_RE = /%2e%2e/i;
const URL_SCHEME_RE = /^[a-z][a-z0-9+.-]*:/i;

const PLAN_KEYS = new Set([
  "schemaVersion",
  "id",
  "title",
  "description",
  "classicSource",
  "requiresNetwork",
  "inputs",
  "overrides",
  "steps",
]);
const INPUTS_KEYS = new Set(["values", "options"]);
const OVERRIDES_KEYS = new Set(["allowed", "required", "defaults"]);
const STEP_KEYS = new Set([
  "id",
  "title",
  "kind",
  "route",
  "op",
  "dependsOn",
  "requiresNetwork",
  "consent",
  "params",
  "presetParams",
  "actions",
  "assertions",
  "timeoutMs",
]);
const CONSENT_KEYS = new Set(["kind", "label", "resource"]);
const ACTION_KEYS = new Set([
  "type",
  "role",
  "name",
  "label",
  "text",
  "value",
  "exact",
  "state",
  "triggerRole",
  "triggerName",
  "dialogName",
  "confirmName",
  "buttonName",
  "request",
]);
const ACTION_REQUEST_KEYS = new Set(["path", "body"]);
const ASSERTION_KEYS = new Set(["type", "pattern", "name", "text", "role", "exact", "op", "status", "region"]);

export class PlanValidationError extends Error {
  constructor(message, { code = "ERR_INVALID_PLAN", details = [] } = {}) {
    super(message);
    this.name = "PlanValidationError";
    this.code = code;
    this.details = details;
  }
}

export class NetworkPolicyError extends PlanValidationError {
  constructor(planId, networkSteps) {
    const stepNote = networkSteps.length > 0 ? ` (steps: ${networkSteps.join(", ")})` : "";
    super(
      `Plan "${planId}" requires network access${stepNote}; offline mode is the default. Pass --allow-network to opt in.`,
      {
        code: "ERR_NETWORK_NOT_ALLOWED",
        details: [`plan=${planId}`, ...networkSteps.map((step) => `step=${step}`)],
      }
    );
    this.name = "NetworkPolicyError";
    this.planId = planId;
    this.networkSteps = [...networkSteps];
  }
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function assertAllowedKeys(obj, allowed, context) {
  for (const key of Object.keys(obj)) {
    if (!allowed.has(key)) {
      throw new PlanValidationError(`Unknown key "${key}" in ${context}`);
    }
  }
}

/** Rejects null bytes, path traversal (`..` / `%2e%2e`), and URL schemes in path-like values. */
export function assertSafePathValue(value, fieldName, { allowAbsolute = true, allowRelative = true } = {}) {
  if (typeof value !== "string") {
    throw new PlanValidationError(`${fieldName} must be a string`);
  }
  if (value.includes("\0")) {
    throw new PlanValidationError(`${fieldName} contains a null byte`);
  }
  if (TRAVERSAL_SEGMENT_RE.test(value) || ENCODED_TRAVERSAL_RE.test(value)) {
    throw new PlanValidationError(`${fieldName} must not contain path traversal ("..")`, {
      code: "ERR_PATH_TRAVERSAL",
    });
  }
  if (URL_SCHEME_RE.test(value) && !/^[A-Za-z]:[\\/]/.test(value)) {
    throw new PlanValidationError(`${fieldName} must not use a URL scheme`);
  }
  if (!allowAbsolute && path.isAbsolute(value)) {
    throw new PlanValidationError(`${fieldName} must be a relative path`);
  }
  if (!allowRelative && value.length > 0 && !path.isAbsolute(value) && !value.startsWith("{{")) {
    throw new PlanValidationError(`${fieldName} must be an absolute path or template`);
  }
}

/** Validates an internal Next UI route beginning with `/next`. */
export function assertSafeInternalRoute(route, context) {
  if (typeof route !== "string" || route.length === 0) {
    throw new PlanValidationError(`${context} route must be a non-empty string`);
  }
  if (
    route.includes("\0") ||
    route.includes("\\") ||
    route.includes("//") ||
    TRAVERSAL_SEGMENT_RE.test(route) ||
    ENCODED_TRAVERSAL_RE.test(route)
  ) {
    throw new PlanValidationError(`${context} route contains unsafe path syntax: ${route}`, {
      code: "ERR_PATH_TRAVERSAL",
    });
  }
  if (!INTERNAL_ROUTE_RE.test(route)) {
    throw new PlanValidationError(`${context} route must be an internal /next path: ${route}`);
  }
}

/** Resolves a plan path safely and ensures it stays inside allowedRoot when provided. */
export function resolvePlanPath(planPath, { cwd = process.cwd(), allowedRoot } = {}) {
  if (typeof planPath !== "string" || planPath.trim().length === 0) {
    throw new PlanValidationError("Plan path must be a non-empty string");
  }
  assertSafePathValue(planPath, "plan path");
  const resolved = path.resolve(cwd, planPath);
  if (allowedRoot) {
    const rootResolved = path.resolve(allowedRoot);
    const rel = path.relative(rootResolved, resolved);
    if (rel === ".." || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) {
      throw new PlanValidationError(`Plan path escapes allowed root: ${planPath}`, {
        code: "ERR_PATH_TRAVERSAL",
      });
    }
  }
  if (!resolved.endsWith(".json")) {
    throw new PlanValidationError(`Plan path must point to a .json file: ${planPath}`);
  }
  return resolved;
}

const MAX_SYMLINK_HOPS = 40;

/**
 * Resolves a filesystem path to its canonical target, following existing and
 * dangling symlinks even when trailing path components do not yet exist.
 */
function canonicalizePath(targetPath) {
  let cursor = path.resolve(targetPath);
  const remaining = [];
  let hops = 0;

  while (true) {
    let stats;
    try {
      stats = lstatSync(cursor);
    } catch (error) {
      if (error && typeof error === "object" && "code" in error && error.code === "ENOENT") {
        const parent = path.dirname(cursor);
        if (parent === cursor) {
          return path.join(cursor, ...remaining.reverse());
        }
        remaining.push(path.basename(cursor));
        cursor = parent;
        continue;
      }
      throw error;
    }

    if (stats.isSymbolicLink()) {
      hops += 1;
      if (hops > MAX_SYMLINK_HOPS) {
        throw new PlanValidationError(`Too many symbolic link hops resolving path: ${targetPath}`, {
          code: "ERR_UNSAFE_OUT_DIR",
        });
      }
      const linkTarget = readlinkSync(cursor);
      const nextBase = path.resolve(path.dirname(cursor), linkTarget);
      cursor = remaining.length > 0 ? path.join(nextBase, ...remaining.reverse()) : nextBase;
      remaining.length = 0;
      continue;
    }

    const realBase = realpathSync(cursor);
    return remaining.length > 0 ? path.join(realBase, ...remaining.reverse()) : realBase;
  }
}

/**
 * Resolves an output directory safely, enforcing positive containment strictly
 * inside `<repoRoot>/out` after resolving symlinks and canonical paths.
 */
export function resolveOutputDir(outDir, { cwd = process.cwd(), repoRoot = REPO_ROOT } = {}) {
  const resolvedRepo = path.resolve(repoRoot);
  const canonicalRepoRoot = canonicalizePath(resolvedRepo);
  const canonicalOutRoot = path.join(canonicalRepoRoot, "out");
  const isDefault = outDir === undefined || outDir === null || outDir === "";
  if (!isDefault) {
    assertSafePathValue(outDir, "--out");
  }
  const resolved = isDefault ? path.join(resolvedRepo, "out", "next-test-plans") : path.resolve(cwd, outDir);
  const canonicalTarget = canonicalizePath(resolved);
  const rel = path.relative(canonicalOutRoot, canonicalTarget);
  if (rel === ".." || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) {
    throw new PlanValidationError(
      `Refusing to write test-plan outputs outside ${canonicalOutRoot} (got "${isDefault ? resolved : outDir}")`,
      {
        code: "ERR_UNSAFE_OUT_DIR",
      }
    );
  }
  return canonicalTarget;
}

function validateParamValue(value, fieldName) {
  if (typeof value === "string") {
    assertSafePathValue(value, fieldName);
    return;
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new PlanValidationError(`${fieldName} must be a finite number`);
    return;
  }
  if (typeof value === "boolean" || value === null) return;
  if (Array.isArray(value)) {
    value.forEach((item, index) => validateParamValue(item, `${fieldName}[${index}]`));
    return;
  }
  if (isPlainObject(value)) {
    for (const [key, nested] of Object.entries(value)) {
      validateParamValue(nested, `${fieldName}.${key}`);
    }
    return;
  }
  throw new PlanValidationError(`${fieldName} has unsupported value type`);
}

function validateActionRequest(action, context) {
  if (action.type !== "click" && action.type !== "review-consent") {
    throw new PlanValidationError(`${context}.request is only supported on click and review-consent actions`);
  }
  const request = action.request;
  if (!isPlainObject(request)) {
    throw new PlanValidationError(`${context}.request must be an object`);
  }
  assertAllowedKeys(request, ACTION_REQUEST_KEYS, `${context}.request`);
  if (!ACTION_REQUEST_PATHS.includes(request.path)) {
    throw new PlanValidationError(`${context}.request.path must be one of: ${ACTION_REQUEST_PATHS.join(", ")}`);
  }
  if (!isPlainObject(request.body) || Object.keys(request.body).length === 0) {
    throw new PlanValidationError(`${context}.request.body must be a non-empty object`);
  }
  validateParamValue(request.body, `${context}.request.body`);
}

function validateAction(action, context) {
  if (!isPlainObject(action)) {
    throw new PlanValidationError(`${context} must be an object`);
  }
  assertAllowedKeys(action, ACTION_KEYS, context);
  if (typeof action.type !== "string" || !VALID_ACTION_TYPES.includes(action.type)) {
    throw new PlanValidationError(`${context} has unknown action type "${String(action.type)}"`, {
      code: "ERR_UNKNOWN_ACTION",
    });
  }
  if (action.exact !== undefined && typeof action.exact !== "boolean") {
    throw new PlanValidationError(`${context}.exact must be a boolean`);
  }
  if (action.request !== undefined) {
    validateActionRequest(action, context);
  }
  switch (action.type) {
    case "click":
      if (!action.role && !action.text) {
        throw new PlanValidationError(`${context} click requires "role" or "text"`);
      }
      break;
    case "fill":
    case "select":
      if (!action.label && !action.role) {
        throw new PlanValidationError(`${context} ${action.type} requires "label" or "role"`);
      }
      if (typeof action.value !== "string") {
        throw new PlanValidationError(`${context} ${action.type} requires string "value"`);
      }
      assertSafePathValue(action.value, `${context}.value`);
      break;
    case "check":
    case "uncheck":
      if (!action.label && !action.role) {
        throw new PlanValidationError(`${context} ${action.type} requires "label" or "role"`);
      }
      break;
    case "wait":
      if (!action.role && !action.text) {
        throw new PlanValidationError(`${context} wait requires "role" or "text"`);
      }
      if (action.state !== undefined && !["visible", "hidden", "detached"].includes(action.state)) {
        throw new PlanValidationError(`${context}.state must be visible, hidden, or detached`);
      }
      break;
    case "review-consent":
      if (typeof action.triggerName !== "string" || action.triggerName.length === 0) {
        throw new PlanValidationError(`${context} review-consent requires non-empty "triggerName"`);
      }
      if (typeof action.confirmName !== "string" || action.confirmName.length === 0) {
        throw new PlanValidationError(`${context} review-consent requires non-empty "confirmName"`);
      }
      break;
    case "check-inputs":
    case "submit-task":
      if (action.buttonName !== undefined && (typeof action.buttonName !== "string" || !action.buttonName.trim())) {
        throw new PlanValidationError(`${context}.buttonName must be a non-empty string`);
      }
      if (action.type === "submit-task" && (action.dialogName !== undefined || action.confirmName !== undefined)) {
        if ([action.dialogName, action.confirmName].some((value) => typeof value !== "string" || !value.trim())) {
          throw new PlanValidationError(
            `${context} task confirmation requires non-empty "dialogName" and "confirmName"`
          );
        }
      }
      break;
  }
  if (action.request !== undefined) {
    return { ...action, request: { path: action.request.path, body: JSON.parse(JSON.stringify(action.request.body)) } };
  }
  return { ...action };
}

function validateAssertion(assertion, context) {
  if (!isPlainObject(assertion)) {
    throw new PlanValidationError(`${context} must be an object`);
  }
  assertAllowedKeys(assertion, ASSERTION_KEYS, context);
  if (typeof assertion.type !== "string" || !VALID_ASSERTION_TYPES.includes(assertion.type)) {
    throw new PlanValidationError(`${context} has unknown assertion type "${String(assertion.type)}"`, {
      code: "ERR_UNKNOWN_ASSERTION",
    });
  }
  if (assertion.exact !== undefined && typeof assertion.exact !== "boolean") {
    throw new PlanValidationError(`${context}.exact must be a boolean`);
  }
  if (assertion.region !== undefined) {
    if (typeof assertion.region !== "string" || assertion.region.trim().length === 0) {
      throw new PlanValidationError(`${context}.region must be a non-empty string`);
    }
    if (assertion.type !== "text") {
      throw new PlanValidationError(`${context}.region is supported only for text assertions`);
    }
  }
  switch (assertion.type) {
    case "url":
      if (typeof assertion.pattern !== "string" || assertion.pattern.length === 0) {
        throw new PlanValidationError(`${context} url assertion requires non-empty "pattern"`);
      }
      break;
    case "heading":
      if (typeof assertion.name !== "string" || assertion.name.length === 0) {
        throw new PlanValidationError(`${context} heading assertion requires non-empty "name"`);
      }
      break;
    case "text":
      if (typeof assertion.text !== "string" || assertion.text.length === 0) {
        throw new PlanValidationError(`${context} text assertion requires non-empty "text"`);
      }
      break;
    case "visible":
      if (typeof assertion.role !== "string" || assertion.role.length === 0) {
        throw new PlanValidationError(`${context} visible assertion requires non-empty "role"`);
      }
      break;
    case "absent":
      if (!assertion.text && !assertion.role) {
        throw new PlanValidationError(`${context} absent assertion requires "text" or "role"`);
      }
      break;
    case "no-horizontal-overflow":
      break;
    case "job-result":
    case "api-op":
      if (typeof assertion.op !== "string" || !OP_NAME_RE.test(assertion.op)) {
        throw new PlanValidationError(`${context} ${assertion.type} assertion requires a valid operation name`);
      }
      if (assertion.status !== undefined && !["ok", "succeeded", "submitted"].includes(assertion.status)) {
        throw new PlanValidationError(`${context}.status must be ok, succeeded, or submitted`);
      }
      break;
  }
  return { ...assertion };
}

function validateConsent(consent, context) {
  if (consent === undefined) return null;
  if (!isPlainObject(consent)) {
    throw new PlanValidationError(`${context}.consent must be an object`);
  }
  assertAllowedKeys(consent, CONSENT_KEYS, `${context}.consent`);
  if (typeof consent.kind !== "string" || !VALID_CONSENT_KINDS.includes(consent.kind)) {
    throw new PlanValidationError(`${context}.consent.kind must be one of: ${VALID_CONSENT_KINDS.join(", ")}`);
  }
  if (consent.label !== undefined && typeof consent.label !== "string") {
    throw new PlanValidationError(`${context}.consent.label must be a string`);
  }
  if (consent.resource !== undefined && typeof consent.resource !== "string") {
    throw new PlanValidationError(`${context}.consent.resource must be a string`);
  }
  return {
    kind: consent.kind,
    ...(consent.label ? { label: consent.label } : {}),
    ...(consent.resource ? { resource: consent.resource } : {}),
  };
}

function validateStepGraph(steps) {
  const indexById = new Map(steps.map((step, index) => [step.id, index]));
  for (const step of steps) {
    for (const dep of step.dependsOn) {
      if (!indexById.has(dep)) {
        throw new PlanValidationError(`Step "${step.id}" depends on unknown step "${dep}"`, {
          code: "ERR_UNKNOWN_DEPENDENCY",
        });
      }
      if (dep === step.id) {
        throw new PlanValidationError(`Step "${step.id}" cannot depend on itself`, {
          code: "ERR_CYCLIC_DEPENDENCY",
        });
      }
    }
  }
  // Topological cycle detection (DFS 3-colour).
  const state = new Map();
  const order = [];
  const byId = new Map(steps.map((step) => [step.id, step]));
  function visit(stepId, trail) {
    const current = state.get(stepId) ?? 0;
    if (current === 2) return;
    if (current === 1) {
      throw new PlanValidationError(`Cyclic step dependency: ${[...trail, stepId].join(" -> ")}`, {
        code: "ERR_CYCLIC_DEPENDENCY",
      });
    }
    state.set(stepId, 1);
    const step = byId.get(stepId);
    for (const dep of step.dependsOn) {
      visit(dep, [...trail, stepId]);
    }
    state.set(stepId, 2);
    order.push(stepId);
  }
  for (const step of steps) visit(step.id, []);
  return order;
}

/**
 * Strictly validates a declarative Next UI E2E scenario plan object.
 * Normalizes defaults (`requiresNetwork` -> `false`) and validates the step DAG.
 */
export function validatePlan(raw) {
  if (!isPlainObject(raw)) {
    throw new PlanValidationError("Plan must be a JSON object");
  }
  assertAllowedKeys(raw, PLAN_KEYS, "plan");

  if (raw.schemaVersion !== PLAN_SCHEMA_VERSION) {
    throw new PlanValidationError(
      `Unsupported schemaVersion "${String(raw.schemaVersion)}"; expected ${PLAN_SCHEMA_VERSION}`
    );
  }
  if (typeof raw.id !== "string" || !KEBAB_ID_RE.test(raw.id) || raw.id.length > 100) {
    throw new PlanValidationError(`Plan "id" must be a kebab-case identifier (got "${String(raw.id)}")`);
  }
  if (typeof raw.title !== "string" || raw.title.trim().length === 0 || raw.title.length > 200) {
    throw new PlanValidationError('Plan "title" must be a non-empty string (<= 200 chars)');
  }
  if (raw.description !== undefined && typeof raw.description !== "string") {
    throw new PlanValidationError('Plan "description" must be a string');
  }
  if (raw.classicSource !== undefined) {
    assertSafePathValue(raw.classicSource, "classicSource", { allowAbsolute: false });
  }
  if (raw.requiresNetwork !== undefined && typeof raw.requiresNetwork !== "boolean") {
    throw new PlanValidationError('Plan "requiresNetwork" must be a boolean');
  }

  // Validate inputs
  const inputs = { values: {}, options: {} };
  if (raw.inputs !== undefined) {
    if (!isPlainObject(raw.inputs)) throw new PlanValidationError('Plan "inputs" must be an object');
    assertAllowedKeys(raw.inputs, INPUTS_KEYS, "inputs");
    if (raw.inputs.values !== undefined) {
      if (!isPlainObject(raw.inputs.values)) throw new PlanValidationError('"inputs.values" must be an object');
      for (const [key, value] of Object.entries(raw.inputs.values)) {
        if (!INPUT_KEY_RE.test(key)) throw new PlanValidationError(`Invalid input key "${key}"`);
        assertSafePathValue(value, `inputs.values.${key}`);
        inputs.values[key] = value;
      }
    }
    if (raw.inputs.options !== undefined) {
      if (!isPlainObject(raw.inputs.options)) throw new PlanValidationError('"inputs.options" must be an object');
      for (const [key, list] of Object.entries(raw.inputs.options)) {
        if (!INPUT_KEY_RE.test(key)) throw new PlanValidationError(`Invalid input option key "${key}"`);
        if (!Array.isArray(list) || list.some((item) => typeof item !== "string" || item.includes("\0"))) {
          throw new PlanValidationError(`inputs.options.${key} must be an array of strings`);
        }
        inputs.options[key] = [...list];
      }
    }
  }

  // Validate overrides declaration
  const overrides = { allowed: [], required: [], defaults: {} };
  if (raw.overrides !== undefined) {
    if (!isPlainObject(raw.overrides)) throw new PlanValidationError('Plan "overrides" must be an object');
    assertAllowedKeys(raw.overrides, OVERRIDES_KEYS, "overrides");
    for (const field of ["allowed", "required"]) {
      if (raw.overrides[field] !== undefined) {
        if (!Array.isArray(raw.overrides[field])) {
          throw new PlanValidationError(`overrides.${field} must be an array of keys`);
        }
        for (const key of raw.overrides[field]) {
          if (typeof key !== "string" || !INPUT_KEY_RE.test(key)) {
            throw new PlanValidationError(`Invalid override key "${String(key)}" in overrides.${field}`);
          }
          overrides[field].push(key);
        }
      }
    }
    if (raw.overrides.defaults !== undefined) {
      if (!isPlainObject(raw.overrides.defaults)) {
        throw new PlanValidationError("overrides.defaults must be an object");
      }
      for (const [key, value] of Object.entries(raw.overrides.defaults)) {
        if (!INPUT_KEY_RE.test(key)) throw new PlanValidationError(`Invalid override default key "${key}"`);
        assertSafePathValue(value, `overrides.defaults.${key}`);
        overrides.defaults[key] = value;
      }
    }
    const allowedSet = new Set(overrides.allowed.length ? overrides.allowed : Object.keys(inputs.values));
    for (const reqKey of overrides.required) {
      if (!allowedSet.has(reqKey)) {
        throw new PlanValidationError(
          `Required override "${reqKey}" must be declared in overrides.allowed (or inputs.values when no allowlist is set)`
        );
      }
    }
  }

  // Validate steps
  if (!Array.isArray(raw.steps) || raw.steps.length === 0) {
    throw new PlanValidationError('Plan "steps" must be a non-empty array');
  }
  const seenIds = new Set();
  const steps = raw.steps.map((rawStep, index) => {
    const context = `steps[${index}]`;
    if (!isPlainObject(rawStep)) throw new PlanValidationError(`${context} must be an object`);
    assertAllowedKeys(rawStep, STEP_KEYS, context);
    if (typeof rawStep.id !== "string" || !KEBAB_ID_RE.test(rawStep.id)) {
      throw new PlanValidationError(`${context}.id must be a kebab-case identifier (got "${String(rawStep.id)}")`);
    }
    if (seenIds.has(rawStep.id)) {
      throw new PlanValidationError(`Duplicate step id "${rawStep.id}"`);
    }
    seenIds.add(rawStep.id);

    const stepContext = `step "${rawStep.id}"`;
    if (typeof rawStep.kind !== "string" || !VALID_STEP_KINDS.includes(rawStep.kind)) {
      throw new PlanValidationError(`${stepContext} has unknown kind "${String(rawStep.kind)}"`, {
        code: "ERR_UNKNOWN_STEP_KIND",
      });
    }
    if (rawStep.title !== undefined && (typeof rawStep.title !== "string" || rawStep.title.trim().length === 0)) {
      throw new PlanValidationError(`${stepContext}.title must be a non-empty string`);
    }
    assertSafeInternalRoute(rawStep.route, stepContext);

    if (rawStep.kind === "task" && typeof rawStep.op !== "string") {
      throw new PlanValidationError(`${stepContext} of kind "task" requires an "op" field`);
    }
    if (rawStep.op !== undefined && (typeof rawStep.op !== "string" || !OP_NAME_RE.test(rawStep.op))) {
      throw new PlanValidationError(`${stepContext}.op is not a valid operation name: "${String(rawStep.op)}"`);
    }
    if (rawStep.requiresNetwork !== undefined && typeof rawStep.requiresNetwork !== "boolean") {
      throw new PlanValidationError(`${stepContext}.requiresNetwork must be a boolean`);
    }
    let dependsOn = [];
    if (rawStep.dependsOn !== undefined) {
      if (!Array.isArray(rawStep.dependsOn) || rawStep.dependsOn.some((dep) => typeof dep !== "string")) {
        throw new PlanValidationError(`${stepContext}.dependsOn must be an array of step IDs`);
      }
      dependsOn = [...rawStep.dependsOn];
    }
    const consent = validateConsent(rawStep.consent, stepContext);
    let params = {};
    if (rawStep.params !== undefined) {
      if (!isPlainObject(rawStep.params)) throw new PlanValidationError(`${stepContext}.params must be an object`);
      validateParamValue(rawStep.params, `${stepContext}.params`);
      params = JSON.parse(JSON.stringify(rawStep.params));
    }
    const presetParams = rawStep.presetParams === undefined ? [] : rawStep.presetParams;
    if (
      !Array.isArray(presetParams) ||
      presetParams.some((key) => typeof key !== "string" || !Object.hasOwn(params, key))
    ) {
      throw new PlanValidationError(`${stepContext}.presetParams must list keys declared in params`);
    }
    const actions = Array.isArray(rawStep.actions)
      ? rawStep.actions.map((action, actionIndex) => validateAction(action, `${stepContext}.actions[${actionIndex}]`))
      : rawStep.actions === undefined
        ? []
        : (() => {
            throw new PlanValidationError(`${stepContext}.actions must be an array`);
          })();
    if (Object.keys(params).length > 0 && !actions.some((action) => PARAM_CONSUMING_ACTION_TYPES.has(action.type))) {
      throw new PlanValidationError(
        `${stepContext} declares params but no check-inputs or submit-task action applies or verifies them`,
        { code: "ERR_UNUSED_PARAMS" }
      );
    }
    const declaresDownload =
      consent?.kind === "download" ||
      actions.some((action) => action.request?.path === "/api/next/references/download");
    if (declaresDownload && (rawStep.requiresNetwork !== true || raw.requiresNetwork !== true)) {
      throw new PlanValidationError(
        `${stepContext} declares a download and requires requiresNetwork: true on both step and plan`,
        { code: "ERR_DOWNLOAD_NETWORK_DECLARATION" }
      );
    }
    const assertions = Array.isArray(rawStep.assertions)
      ? rawStep.assertions.map((item, itemIndex) => validateAssertion(item, `${stepContext}.assertions[${itemIndex}]`))
      : rawStep.assertions === undefined
        ? []
        : (() => {
            throw new PlanValidationError(`${stepContext}.assertions must be an array`);
          })();

    let timeoutMs = 30_000;
    if (rawStep.timeoutMs !== undefined) {
      if (!Number.isInteger(rawStep.timeoutMs) || rawStep.timeoutMs < 1_000 || rawStep.timeoutMs > 14_400_000) {
        throw new PlanValidationError(`${stepContext}.timeoutMs must be an integer between 1000 and 14400000`);
      }
      timeoutMs = rawStep.timeoutMs;
    }

    return {
      id: rawStep.id,
      title: rawStep.title ?? rawStep.id,
      kind: rawStep.kind,
      route: rawStep.route,
      op: rawStep.op ?? null,
      dependsOn,
      requiresNetwork: rawStep.requiresNetwork === true,
      consent,
      params,
      presetParams: [...presetParams],
      actions,
      assertions,
      timeoutMs,
    };
  });

  const executionOrder = validateStepGraph(steps);
  const networkSteps = steps.filter((step) => step.requiresNetwork).map((step) => step.id);
  const consentSteps = steps
    .filter((step) => step.consent !== null)
    .map((step) => ({ stepId: step.id, ...step.consent }));
  const requiresNetwork = (raw.requiresNetwork ?? false) || networkSteps.length > 0;

  return {
    schemaVersion: PLAN_SCHEMA_VERSION,
    id: raw.id,
    title: raw.title.trim(),
    description: raw.description ?? "",
    classicSource: raw.classicSource ?? null,
    requiresNetwork,
    networkSteps,
    consentSteps,
    executionOrder,
    inputs,
    overrides,
    steps,
  };
}

/**
 * Parses a global (`key`) or plan-scoped (`<plan-id>:<key>`) override key.
 * Rejects malformed keys with `PlanValidationError` (`ERR_INVALID_OVERRIDE`).
 */
export function parseOverrideKey(rawKey) {
  if (typeof rawKey !== "string" || rawKey.trim().length === 0) {
    throw new PlanValidationError(`Invalid override key "${String(rawKey)}"`, { code: "ERR_INVALID_OVERRIDE" });
  }
  const trimmed = rawKey.trim();
  const colonIndex = trimmed.indexOf(":");
  if (colonIndex === -1) {
    if (!INPUT_KEY_RE.test(trimmed)) {
      throw new PlanValidationError(`Invalid override key "${trimmed}"`, { code: "ERR_INVALID_OVERRIDE" });
    }
    return { planId: null, key: trimmed };
  }
  if (trimmed.indexOf(":", colonIndex + 1) !== -1) {
    throw new PlanValidationError(`Invalid scoped override key "${trimmed}"; expected <plan-id>:<key>`, {
      code: "ERR_INVALID_OVERRIDE",
    });
  }
  const planId = trimmed.slice(0, colonIndex).trim();
  const key = trimmed.slice(colonIndex + 1).trim();
  if (!KEBAB_ID_RE.test(planId) || !INPUT_KEY_RE.test(key)) {
    throw new PlanValidationError(`Invalid scoped override key "${trimmed}"; expected <kebab-plan-id>:<input-key>`, {
      code: "ERR_INVALID_OVERRIDE",
    });
  }
  return { planId, key };
}

/**
 * Extracts effective overrides for a single plan from global (`key`) and
 * plan-scoped (`<plan-id>:<key>`) entries. Plan-scoped entries take precedence
 * over global entries for the same key.
 */
export function selectPlanOverrides(planId, rawOverrides = {}, { knownPlanIds } = {}) {
  if (!isPlainObject(rawOverrides)) {
    throw new PlanValidationError("Overrides must be a plain key/value object", { code: "ERR_INVALID_OVERRIDE" });
  }
  const knownSet = knownPlanIds ? new Set(knownPlanIds) : new Set([planId]);
  const globalEntries = {};
  const scopedEntries = {};
  for (const [rawKey, value] of Object.entries(rawOverrides)) {
    const parsed = parseOverrideKey(rawKey);
    assertSafePathValue(value, `override.${rawKey}`);
    if (parsed.planId === null) {
      globalEntries[parsed.key] = value;
    } else {
      if (!knownSet.has(parsed.planId)) {
        throw new PlanValidationError(
          `Scoped override "${rawKey}" targets unknown plan "${parsed.planId}" (known: ${[...knownSet].sort().join(", ")})`,
          { code: "ERR_INVALID_OVERRIDE" }
        );
      }
      if (parsed.planId === planId) {
        scopedEntries[parsed.key] = value;
      }
    }
  }
  return { ...globalEntries, ...scopedEntries };
}

/** Parses and validates CLI `--override [plan-id:]key=value` entries against a validated plan. */
export function resolvePlanInputs(
  plan,
  rawOverrides = {},
  { workspace = "/workspace", outDir = "/workspace/out", mode = "mock", knownPlanIds } = {}
) {
  const effectiveOverrides = selectPlanOverrides(plan.id, rawOverrides, { knownPlanIds });
  const allowedKeys = new Set(
    plan.overrides.allowed.length > 0 ? plan.overrides.allowed : Object.keys(plan.inputs.values)
  );
  for (const [key, value] of Object.entries(effectiveOverrides)) {
    if (!allowedKeys.has(key)) {
      throw new PlanValidationError(
        `Override "${key}" is not allowed by plan "${plan.id}" (allowed: ${[...allowedKeys].join(", ") || "none"}; use --override <plan-id>:${key}=<value> to scope to a specific plan)`,
        { code: "ERR_INVALID_OVERRIDE" }
      );
    }
    assertSafePathValue(value, `override.${key}`);
  }

  const merged = { ...plan.inputs.values };
  for (const [key, fallback] of Object.entries(plan.overrides.defaults)) {
    if (!merged[key] && mode !== "real") merged[key] = fallback;
  }
  for (const [key, value] of Object.entries(effectiveOverrides)) {
    merged[key] = value;
  }

  const resolveTemplate = (text) =>
    text
      .replaceAll("{{workspace}}", workspace)
      .replaceAll("{{outDir}}", outDir)
      .replace(/\{\{input\.([a-zA-Z][a-zA-Z0-9_.-]*)\}\}/g, (_match, key) => merged[key] ?? "");

  const resolvedValues = {};
  for (const [key, value] of Object.entries(merged)) {
    resolvedValues[key] = resolveTemplate(value);
  }

  if (mode === "real") {
    const missing = plan.overrides.required.filter((key) => !resolvedValues[key] || resolvedValues[key].trim() === "");
    if (missing.length > 0) {
      throw new PlanValidationError(
        `Plan "${plan.id}" requires non-empty overrides in --real mode: ${missing.join(", ")}`,
        { code: "ERR_MISSING_OVERRIDE" }
      );
    }
  }

  return {
    values: resolvedValues,
    options: JSON.parse(JSON.stringify(plan.inputs.options)),
  };
}

/** Enforces offline-by-default: refuses plans requiring network unless `allowNetwork` is true. */
export function assertNetworkPolicy(plan, { allowNetwork = false } = {}) {
  if (plan.requiresNetwork && !allowNetwork) {
    throw new NetworkPolicyError(plan.id, plan.networkSteps);
  }
}

/** Loads, parses, and validates a JSON plan file from disk. */
export function loadPlanFile(planPath, options = {}) {
  const resolved = resolvePlanPath(planPath, options);
  let text;
  try {
    text = readFileSync(resolved, "utf8");
  } catch (error) {
    throw new PlanValidationError(
      `Could not read plan file ${resolved}: ${error instanceof Error ? error.message : String(error)}`,
      {
        code: "ERR_PLAN_READ",
      }
    );
  }
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (error) {
    throw new PlanValidationError(
      `Invalid JSON in plan file ${resolved}: ${error instanceof Error ? error.message : String(error)}`,
      {
        code: "ERR_PLAN_JSON",
      }
    );
  }
  const plan = validatePlan(parsed);
  return { plan, planPath: resolved };
}

/** Lists all shipped scenario plan JSON files in deterministic sorted order. */
export function listShippedPlanPaths(plansDir = SHIPPED_PLANS_DIR) {
  return readdirSync(plansDir)
    .filter((entry) => entry.endsWith(".json"))
    .sort()
    .map((entry) => path.join(plansDir, entry))
    .filter((candidate) => statSync(candidate).isFile());
}
