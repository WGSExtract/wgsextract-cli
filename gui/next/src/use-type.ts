import {
  parseUseType,
  pgsCatalogPolicy,
  resourceLicense,
  resourceLicenseSummary,
  toolLicensesPolicy,
  usePolicyDecision,
  useRestriction,
  useTypesPolicy,
  type PolicyUseType,
} from "../../app/shared/policy.ts";
import { activeLocale, message } from "./locale.ts";
import type { Draft } from "./tools/schema.ts";

export interface UseTypeRestrictionInfo {
  readonly id: string;
  readonly useType: PolicyUseType;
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

/** Localized headline explaining that an item is unavailable for the active use_type. */
export function unavailableForUseTypeLabel(useType: PolicyUseType): string {
  return message(UNAVAILABLE_KEYS[useType]);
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

function localizedSummaryForId(id: string, fallback: string, locale: string): string {
  if (resourceLicense(id)) {
    return resourceLicenseSummary(id, { locale });
  }
  return fallback;
}

/**
 * Return licence restriction metadata ONLY when central policy marks
 * `resourceOrFeatureId` as `"disallowed"` for `useType`.
 * Unrestricted and unverified entries return `undefined`.
 */
export function disallowedUse(
  resourceOrFeatureId: string,
  useType: PolicyUseType,
  locale = activeLocale()
): UseTypeRestrictionInfo | undefined {
  const trimmed = resourceOrFeatureId.trim();
  if (!trimmed) return undefined;
  const restriction = useRestriction(trimmed);
  if (!restriction) return undefined;
  if (usePolicyDecision(trimmed, useType) !== "disallowed") return undefined;
  return {
    id: restriction.id,
    useType,
    allowedUse: restriction.allowed_use,
    licenseName: licenseNameForId(restriction.id),
    summary: localizedSummaryForId(restriction.id, restriction.summary, locale),
    licenseUrl: restriction.license_url,
  };
}

/** Return all central-policy restrictions blocking `op` under `useType`. */
export function disallowedForOperation(
  op: string,
  useType: PolicyUseType,
  locale = activeLocale()
): readonly UseTypeRestrictionInfo[] {
  const ids = OPERATION_POLICY_IDS[op];
  if (!ids) return [];
  const seen = new Set<string>();
  const blocked: UseTypeRestrictionInfo[] = [];
  for (const id of ids) {
    const info = disallowedUse(id, useType, locale);
    if (info && !seen.has(info.id)) {
      seen.add(info.id);
      blocked.push(info);
    }
  }
  return blocked;
}

/** Return the central-policy restriction blocking one option choice, if any. */
export function disallowedForChoice(
  op: string | undefined,
  fieldName: string,
  value: string,
  useType: PolicyUseType,
  locale = activeLocale()
): UseTypeRestrictionInfo | undefined {
  const trimmed = value.trim();
  if (!op || !trimmed) return undefined;
  if (op === "annotate/chain" && fieldName === "annotations") {
    return disallowedUse(trimmed, useType, locale);
  }
  if (op === "lineage/mt" && fieldName === "tree") {
    return disallowedUse(trimmed, useType, locale);
  }
  if (op === "health/pgs" && fieldName === "trait") {
    const curated = pgsCatalogPolicy().curated_scores;
    const pgsId = Object.hasOwn(curated, trimmed) ? curated[trimmed] : undefined;
    return pgsId ? disallowedUse(pgsId, useType, locale) : undefined;
  }
  if (op === "health/pgs" && (fieldName === "pgs_id" || fieldName === "pgs_ids")) {
    return disallowedUse(trimmed.toUpperCase(), useType, locale);
  }
  return undefined;
}

/** Check active form drafts for any option values disallowed under `useType`. */
export function disallowedForDrafts(
  op: string,
  drafts: Readonly<Record<string, Draft | undefined>>,
  useType: PolicyUseType,
  locale = activeLocale()
): Readonly<Record<string, UseTypeRestrictionInfo>> {
  const blocked: Record<string, UseTypeRestrictionInfo> = {};
  if (op === "annotate/chain" && typeof drafts.annotations === "string") {
    for (const step of drafts.annotations.split(/[,\r\n]+/)) {
      const info = disallowedForChoice(op, "annotations", step, useType, locale);
      if (info) {
        blocked.annotations = info;
        break;
      }
    }
  }
  if (op === "lineage/mt" && typeof drafts.tree === "string") {
    for (const treeId of drafts.tree.split(/[,;\s]+/)) {
      const info = disallowedForChoice(op, "tree", treeId, useType, locale);
      if (info) {
        blocked.tree = info;
        break;
      }
    }
  }
  if (op === "health/pgs") {
    if (typeof drafts.trait === "string") {
      const info = disallowedForChoice(op, "trait", drafts.trait, useType, locale);
      if (info) blocked.trait = info;
    }
    if (typeof drafts.pgs_id === "string") {
      const info = disallowedForChoice(op, "pgs_id", drafts.pgs_id, useType, locale);
      if (info) blocked.pgs_id = info;
    }
    if (typeof drafts.pgs_ids === "string") {
      for (const line of drafts.pgs_ids.split(/[,\r\n]+/)) {
        const info = disallowedForChoice(op, "pgs_ids", line, useType, locale);
        if (info) {
          blocked.pgs_ids = info;
          break;
        }
      }
    }
  }
  return blocked;
}

/** True when every operation in `ops` is disallowed for `useType`. */
export function allOperationsDisallowed(ops: readonly string[], useType: PolicyUseType): boolean {
  return ops.length > 0 && ops.every((op) => disallowedForOperation(op, useType).length > 0);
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
