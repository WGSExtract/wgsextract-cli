import {
  clair3ModelPolicyId,
  parseUseType,
  pgsCatalogPolicy,
  resourceLicense,
  toolLicensesPolicy,
  usePolicyDecision,
  useRestriction,
  useRestrictionSummary,
  useTypesPolicy,
  type PolicyUseType,
} from "../../app/shared/policy.ts";
import { activeLocale, message } from "./locale.ts";
import type { DesktopSettings } from "./settings/api.ts";
import type { Draft, InputSchema } from "./tools/schema.ts";

export type UseTypeState =
  | { readonly status: "loading" }
  | { readonly status: "error" }
  | { readonly status: "ready"; readonly useType: PolicyUseType };

export type UseTypeInput = PolicyUseType | UseTypeState;

export interface UseTypeRestrictionInfo {
  readonly status: "disallowed" | "loading" | "error";
  readonly id: string;
  readonly useType?: PolicyUseType;
  readonly allowedUse: readonly PolicyUseType[];
  readonly licenseName: string;
  readonly summary: string;
  readonly licenseUrl: string;
}

/** Structural mapping of New UI operations to central policy resource/tool IDs. */
const OPERATION_POLICY_IDS: Readonly<Record<string, readonly string[]>> = {
  "annotate/cadd": ["cadd"],
  "annotate/pharmgkb": ["pharmgkb"],
  "annotate/revel": ["revel"],
  "annotate/spliceai": ["spliceai"],
  "health/acmg": ["revel", "spliceai"],
  "health/cyp2d6": ["cyrius"],
  "reads/basecall": ["dorado"],
};

const UNAVAILABLE_KEYS: Readonly<Record<PolicyUseType, string>> = {
  personal: "next.policy.unavailablePersonal",
  academic: "next.policy.unavailableAcademic",
  commercial: "next.policy.unavailableCommercial",
};

/** Normalize a raw setting value to a canonical PolicyUseType via central policy. */
export function activeUseType(raw?: string | null): PolicyUseType {
  return parseUseType(raw) ?? useTypesPolicy().default_use_type;
}

/**
 * Parse a `values.use_type` value strictly matching daemon semantics:
 * - Absent (`undefined` or `null`) defaults to central policy default (`personal`).
 * - Explicitly present blank/whitespace, unknown, or non-string values return `undefined`.
 */
export function parseSettingsUseType(raw: unknown): PolicyUseType | undefined {
  if (raw === undefined || raw === null) {
    return useTypesPolicy().default_use_type;
  }
  if (typeof raw !== "string" || raw.trim() === "") {
    return undefined;
  }
  return parseUseType(raw);
}

/**
 * Resolve desktop settings into a tri-state UseTypeState.
 * Defaults to `personal` ONLY once settings have loaded with an absent `use_type`
 * (or in offline demo mode without a desktop host). Never defaults to `personal`
 * while settings are loading, after a failed initial load or refresh, or when
 * `use_type` is explicitly present as a blank, unknown, or non-string value.
 */
export function resolveUseTypeState({
  installed,
  settings,
  settingsStatus,
  settingsError = false,
}: {
  installed: boolean;
  settings?: Pick<DesktopSettings, "values">;
  settingsStatus?: "loading" | "ready" | "error";
  settingsError?: boolean;
}): UseTypeState {
  if (!installed) {
    return { status: "ready", useType: useTypesPolicy().default_use_type };
  }
  if (settingsStatus === "error" || settingsError) {
    return { status: "error" };
  }
  if (settingsStatus === "loading" || !settings) {
    return { status: "loading" };
  }
  const parsed = parseSettingsUseType(settings.values?.use_type);
  if (!parsed) {
    return { status: "error" };
  }
  return { status: "ready", useType: parsed };
}

function normalizeState(input: UseTypeInput): UseTypeState {
  return typeof input === "string" ? { status: "ready", useType: input } : input;
}

/** Localized headline explaining that an item is unavailable for the active use_type. */
export function unavailableForUseTypeLabel(useType: PolicyUseType): string {
  return message(UNAVAILABLE_KEYS[useType]);
}

/** Localized headline for a disallowed, loading, or failed use_type restriction notice. */
export function restrictionHeadline(info: Pick<UseTypeRestrictionInfo, "status" | "useType">): string {
  if (info.status === "loading") return message("next.policy.useTypeLoading");
  if (info.status === "error") return message("next.policy.useTypeLoadFailed");
  return unavailableForUseTypeLabel(info.useType ?? useTypesPolicy().default_use_type);
}

/** True when central policy disallows `resourceOrFeatureId` for at least one use_type. */
export function isUseTypeGated(resourceOrFeatureId: string): boolean {
  const trimmed = resourceOrFeatureId.trim();
  if (!trimmed || !useRestriction(trimmed)) return false;
  return useTypesPolicy().ordered_use_types.some((candidate) => usePolicyDecision(trimmed, candidate) === "disallowed");
}

function licenseNameForId(id: string): string {
  const res = resourceLicense(id);
  if (res) return res.license;
  const tools = toolLicensesPolicy();
  if (id === "cyrius") return tools.cyrius.license_name;
  if (id === "dorado") return tools.dorado.name;
  if (id === "paraphase") return tools.paraphase.bsd_license;
  return "";
}

/**
 * Return restriction metadata when central policy disallows `resourceOrFeatureId`
 * for the active `use_type`, OR when settings are pending/failed on a use-type-gated
 * resource/feature (fail closed). Unrestricted and unverified items return `undefined`.
 */
export function disallowedUse(
  resourceOrFeatureId: string,
  input: UseTypeInput,
  locale = activeLocale()
): UseTypeRestrictionInfo | undefined {
  const trimmed = resourceOrFeatureId.trim();
  if (!trimmed) return undefined;
  const restriction = useRestriction(trimmed);
  if (!restriction) return undefined;
  const state = normalizeState(input);
  if (state.status !== "ready") {
    if (!isUseTypeGated(trimmed)) return undefined;
    return {
      status: state.status,
      id: restriction.id,
      allowedUse: restriction.allowed_use,
      licenseName: "",
      summary: "",
      licenseUrl: "",
    };
  }
  if (usePolicyDecision(trimmed, state.useType) !== "disallowed") return undefined;
  return {
    status: "disallowed",
    id: restriction.id,
    useType: state.useType,
    allowedUse: restriction.allowed_use,
    licenseName: licenseNameForId(restriction.id),
    summary: useRestrictionSummary(restriction.id, { locale }),
    licenseUrl: restriction.license_url,
  };
}

/** Return all central-policy restrictions blocking `op` under `input`. */
export function disallowedForOperation(
  op: string,
  input: UseTypeInput,
  locale = activeLocale()
): readonly UseTypeRestrictionInfo[] {
  const ids = OPERATION_POLICY_IDS[op];
  if (!ids) return [];
  return uniqueRestrictions(ids.map((id) => disallowedUse(id, input, locale)));
}

/**
 * Overlay schema defaults onto untouched draft fields so central policy evaluates
 * the effective values that will actually be submitted when a field is left untouched.
 */
export function effectiveToolDrafts(
  schema: InputSchema | undefined,
  activeDrafts: Readonly<Record<string, Draft | undefined>>
): Record<string, Draft | undefined> {
  const effective: Record<string, Draft | undefined> = { ...activeDrafts };
  if (!schema) return effective;
  for (const [name, fieldSchema] of Object.entries(schema.properties)) {
    if (Object.hasOwn(effective, name) && effective[name] !== undefined) continue;
    const def = fieldSchema.default;
    if (typeof def === "string" || typeof def === "boolean") {
      effective[name] = def;
    } else if (Array.isArray(def)) {
      const items = def.filter((item): item is string => typeof item === "string");
      if (items.length) effective[name] = items.join("\n");
    }
  }
  return effective;
}

/** Return the central-policy restriction blocking one option choice, if any. */
export function disallowedForChoice(
  op: string | undefined,
  fieldName: string,
  value: string,
  input: UseTypeInput,
  locale = activeLocale()
): UseTypeRestrictionInfo | undefined {
  const trimmed = value.trim();
  if (!op || !trimmed) return undefined;
  if (op === "annotate/chain" && fieldName === "annotations") {
    return disallowedUse(trimmed, input, locale);
  }
  if (op === "lineage/mt" && fieldName === "tree") {
    return disallowedUse(trimmed, input, locale);
  }
  if (op === "health/pgs" && fieldName === "trait") {
    const curated = pgsCatalogPolicy().curated_scores;
    const pgsId = Object.hasOwn(curated, trimmed) ? curated[trimmed] : undefined;
    return pgsId ? disallowedUse(pgsId, input, locale) : undefined;
  }
  if (op === "health/pgs" && (fieldName === "pgs_id" || fieldName === "pgs_ids")) {
    return disallowedUse(trimmed.toUpperCase(), input, locale);
  }
  if ((op === "call/small" || op === "call/all") && (fieldName === "model" || fieldName === "clair3_model")) {
    const policyId = clair3ModelPolicyId(trimmed);
    return policyId ? disallowedUse(policyId, input, locale) : undefined;
  }
  return undefined;
}

/** Check effective form drafts for any option values disallowed under `input`. */
export function disallowedForDrafts(
  op: string,
  drafts: Readonly<Record<string, Draft | undefined>>,
  input: UseTypeInput,
  locale = activeLocale()
): Readonly<Record<string, UseTypeRestrictionInfo>> {
  const blocked: Record<string, UseTypeRestrictionInfo> = {};
  if (op === "annotate/chain" && typeof drafts.annotations === "string") {
    for (const step of drafts.annotations.split(/[,\r\n]+/)) {
      const info = disallowedForChoice(op, "annotations", step, input, locale);
      if (info) {
        blocked.annotations = info;
        break;
      }
    }
  }
  if (op === "lineage/mt" && typeof drafts.tree === "string") {
    for (const treeId of drafts.tree.split(/[,;\s]+/)) {
      const info = disallowedForChoice(op, "tree", treeId, input, locale);
      if (info) {
        blocked.tree = info;
        break;
      }
    }
  }
  if (op === "health/pgs") {
    if (typeof drafts.trait === "string") {
      const info = disallowedForChoice(op, "trait", drafts.trait, input, locale);
      if (info) blocked.trait = info;
    }
    if (typeof drafts.pgs_id === "string") {
      const info = disallowedForChoice(op, "pgs_id", drafts.pgs_id, input, locale);
      if (info) blocked.pgs_id = info;
    }
    if (typeof drafts.pgs_ids === "string") {
      for (const line of drafts.pgs_ids.split(/[,\r\n]+/)) {
        const info = disallowedForChoice(op, "pgs_ids", line, input, locale);
        if (info) {
          blocked.pgs_ids = info;
          break;
        }
      }
    }
  }
  if (op === "call/small" || op === "call/all") {
    const caller = typeof drafts.caller === "string" ? drafts.caller.trim() : "";
    if (typeof drafts.model === "string" && (!caller || caller === "clair3")) {
      const info = disallowedForChoice(op, "model", drafts.model, input, locale);
      if (info) blocked.model = info;
    }
    if (typeof drafts.clair3_model === "string") {
      const info = disallowedForChoice(op, "clair3_model", drafts.clair3_model, input, locale);
      if (info) blocked.clair3_model = info;
    }
  }
  return blocked;
}

/** True when every operation in `ops` is disallowed (not merely pending) for `input`. */
export function allOperationsDisallowed(ops: readonly string[], input: UseTypeInput): boolean {
  const state = normalizeState(input);
  if (state.status !== "ready") return false;
  return ops.length > 0 && ops.every((op) => disallowedForOperation(op, state).length > 0);
}

/** Deduplicate restriction notices by canonical policy ID while preserving order. */
export function uniqueRestrictions(
  items: Iterable<UseTypeRestrictionInfo | undefined>
): readonly UseTypeRestrictionInfo[] {
  const seen = new Set<string>();
  const result: UseTypeRestrictionInfo[] = [];
  for (const item of items) {
    if (item && !seen.has(item.id)) {
      seen.add(item.id);
      result.push(item);
    }
  }
  return result;
}

/** Whether `licenseName` adds distinct information not already starting `summary`. */
export function distinctLicenseName(info: Pick<UseTypeRestrictionInfo, "licenseName" | "summary">): string {
  const name = info.licenseName.trim();
  if (!name) return "";
  const normalizedSummary = info.summary.trim().toLowerCase();
  if (normalizedSummary.startsWith(name.toLowerCase())) return "";
  return name;
}
