import { findLibrarySourceByPath } from "../components/library-source-picker.ts";
import type { GenomeFile, Library, Person } from "../library.ts";
import type { PresentedField } from "./recipes.ts";
import { fieldType, type Draft, type FieldSchema, type InputSchema } from "./schema.ts";

export type CanonicalBuild = "grch37" | "grch38" | "t2t";
export type CanonicalSex = "male" | "female";

const BUILD_FIELD_NAMES = new Set(["build", "genome_build", "assembly", "vep_assembly"]);
const SEX_FIELD_NAMES = new Set(["sex", "proband_sex", "aadr_sex"]);
const SKIP_OPERATIONS = new Set([
  "library/facts/set",
  "library/facts/unset",
  "library/facts/detect-sex",
  "library/set",
  "dev/fake-data",
  "vep/download",
  "vep/delete",
  "vep/verify",
]);

const EXACT_GRCH38 = new Set([
  "grch38",
  "hg38",
  "b38",
  "38",
  "hs38",
  "hs38dh",
  "hs38d1",
  "hs38d1v0",
  "ncbi38",
  "gca_000001405.15",
]);
const EXACT_GRCH37 = new Set(["grch37", "hg19", "hg37", "b37", "37", "hs37", "hs37d5", "g1k_v37", "human_g1k_v37"]);
const EXACT_T2T = new Set([
  "t2t",
  "t2t-chm13",
  "t2t-chm13v2",
  "t2t-chm13v2.0",
  "t2t chm13",
  "t2t chm13 v2.0",
  "t2tv2",
  "t2tv20",
  "t2tv2.0",
  "chm13",
  "chm13v2",
  "chm13v2.0",
  "hs1",
]);

const FILENAME_BUILD_TOKEN_RE =
  /(?:^|[._\-\s])(grch38|hg38|hs38(?:dh|d1(?:v0)?)?|b38|grch37|hg19|hg37|hs37(?:d5)?|b37|t2t(?:[-_.\s]?chm13)?(?:[-_.\s]?v?\d+(?:\.\d+)?)?|chm13(?:[-_.\s]?v?\d+(?:\.\d+)?)?)(?=$|[._\-\s])/gi;

const INCOMPATIBLE_T2T_VERSION_RE =
  /(?:(?:t2t|chm13)[\s._-]*(?:chm13[\s._-]*)?(?:v(?:0(?:\.\d+|\d+)?|1(?:\.\d+|\d+)?)(?![0-9])|draft(?![a-z0-9]))|(?:^|[\s._-])(?:t2t|chm13)(?:$|[\s._-]).*(?:^|[\s._-])(?:v(?:0(?:\.\d+|\d+)?|1(?:\.\d+|\d+)?)(?![0-9])|draft(?![a-z0-9])))/i;

const UNSUPPORTED_BUILD36_RE = /^(?:36|b36|build[\s_-]*36|hg18h?|ncbi[\s_-]*36)$/i;

function referenceTargetName(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  // Preserve human build labels like "GRCh37 / hg19" (spaced slash separator).
  if (/\s\/\s/.test(trimmed) && !/^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)) return trimmed;
  // Parse URLs via URL.pathname so ?query and #fragment (e.g. file:///refs/hg18.fa.gz#GRCh38)
  // cannot leak into build detection.
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)) {
    try {
      const pathname = decodeURIComponent(new URL(trimmed).pathname).replace(/[/\\]+$/, "");
      return pathname.split(/[/\\]/).at(-1) ?? trimmed;
    } catch {
      const withoutQueryOrFrag = (trimmed.split(/[?#]/)[0] ?? trimmed).replace(/[/\\]+$/, "");
      return withoutQueryOrFrag.split(/[/\\]/).at(-1) ?? trimmed;
    }
  }
  // Inspect only the basename for POSIX/Windows paths (including relative paths with
  // spaces such as "refs/GRCh38/hg18 reference.fa.gz").
  const looksLikePath =
    trimmed.includes("\\") ||
    /^(?:\/|\.{1,2}\/|[a-z]:\/)/i.test(trimmed) ||
    (trimmed.includes("/") && (/\.[a-z0-9]{1,6}(?:\.(?:gz|bgz))?$/i.test(trimmed) || trimmed.split("/").length > 2));
  if (!looksLikePath) return trimmed;
  const withoutQueryOrFrag = (trimmed.split(/[?#]/)[0] ?? trimmed).replace(/[/\\]+$/, "");
  return withoutQueryOrFrag.split(/[/\\]/).at(-1) ?? trimmed;
}

export function hasIncompatibleT2tVersion(raw: string | null | undefined): boolean {
  if (!raw) return false;
  const key = referenceTargetName(raw).toLowerCase().replace(/\s+/g, " ");
  if (!key) return false;
  if (!/(?:t2t|chm13)/.test(key)) return false;
  return INCOMPATIBLE_T2T_VERSION_RE.test(key);
}

export function hasUnsupportedBuild(raw: string | null | undefined): boolean {
  if (!raw) return false;
  const key = referenceTargetName(raw).toLowerCase().replace(/\s+/g, " ");
  if (!key) return false;
  if (hasIncompatibleT2tVersion(key)) return true;
  if (UNSUPPORTED_BUILD36_RE.test(key)) return true;
  return (
    /(?:^|[^a-z0-9])(?:hg18h?|ncbi[\s_-]*36|build[\s_-]*36)(?:$|[^a-z0-9])/i.test(key) &&
    !/(?:^|[^a-z0-9])(?:grch37|hg19|hg37|hs37|b37|grch38|hg38|hs38|b38|t2t|chm13)(?:$|[^a-z0-9])/i.test(key)
  );
}

export function normalizeBuild(raw: string | null | undefined): CanonicalBuild | undefined {
  if (!raw) return undefined;
  const key = referenceTargetName(raw).toLowerCase().replace(/\s+/g, " ");
  if (!key || hasUnsupportedBuild(key)) return undefined;
  if (EXACT_GRCH38.has(key)) return "grch38";
  if (EXACT_GRCH37.has(key)) return "grch37";
  if (EXACT_T2T.has(key)) return "t2t";
  // Handle patch/variant labels such as "GRCh38.p14" or "T2T-CHM13v2.0" cleanly.
  const matches = new Set<CanonicalBuild>();
  if (/\b(?:grch38|hg38|hs38|b38)\b/.test(key) || /^grch38[._-]/.test(key)) matches.add("grch38");
  if (/\b(?:grch37|hg19|hg37|hs37|b37)\b/.test(key) || /^grch37[._-]/.test(key)) matches.add("grch37");
  if (/\b(?:t2t|chm13)\b/.test(key) || /^(?:t2t|chm13)[._-]/.test(key)) matches.add("t2t");
  return matches.size === 1 ? [...matches][0] : undefined;
}

export function inferBuildFromFilename(path: string | null | undefined): CanonicalBuild | undefined {
  if (!path) return undefined;
  const trimmed = path.trim();
  if (!trimmed) return undefined;
  const basename = trimmed.split(/[/\\]/).at(-1) ?? trimmed;
  if (hasIncompatibleT2tVersion(basename)) return undefined;
  const matches = new Set<CanonicalBuild>();
  for (const match of basename.matchAll(FILENAME_BUILD_TOKEN_RE)) {
    if (hasIncompatibleT2tVersion(match[1])) return undefined;
    const normalized = normalizeBuild(match[1]);
    if (normalized) matches.add(normalized);
  }
  return matches.size === 1 ? [...matches][0] : undefined;
}

export function inferFileBuild(
  file?: Pick<GenomeFile, "build" | "ref" | "name" | "path" | "location">,
  path?: string
): CanonicalBuild | undefined {
  // Check specific reference metadata before mapping generic T2T labels to v2.0,
  // and treat explicit unsupported builds (such as Build 36 / hg18) as known-unsupported
  // without falling through to filename guessing.
  if (hasUnsupportedBuild(file?.ref) || hasUnsupportedBuild(file?.build)) return undefined;
  return (
    normalizeBuild(file?.ref) ??
    normalizeBuild(file?.build) ??
    inferBuildFromFilename(path ?? file?.location ?? file?.path ?? file?.name)
  );
}

export function normalizeSex(raw: string | null | undefined): CanonicalSex | undefined {
  if (!raw) return undefined;
  const key = raw.trim().toLowerCase();
  if (key === "male" || key === "m" || key === "xy") return "male";
  if (key === "female" || key === "f" || key === "xx") return "female";
  return undefined;
}

export function inferFileSex(file?: GenomeFile, person?: Person): CanonicalSex | undefined {
  return (
    normalizeSex(file?.sex) ??
    normalizeSex(file?.observed_sex?.value) ??
    normalizeSex(file?.sex_evidence?.value) ??
    normalizeSex(person?.sex_evidence?.value)
  );
}

export function matchBuildChoice(build: CanonicalBuild, choices: readonly string[]): string | undefined {
  const matches = choices.filter((choice) => normalizeBuild(choice) === build);
  return matches.length === 1 ? matches[0] : undefined;
}

export function matchSexChoice(sex: CanonicalSex, choices: readonly string[]): string | undefined {
  const matches = choices.filter((choice) => normalizeSex(choice) === sex);
  return matches.length === 1 ? matches[0] : undefined;
}

function validStringChoices(schema: FieldSchema, row?: PresentedField): string[] {
  if (fieldType(schema) !== "string") return [];
  const fromSchema = (schema.enum ?? []).filter((value): value is string => typeof value === "string");
  if (fromSchema.length > 0) return fromSchema;
  return (row?.presentation?.choices ?? []).map((choice) => choice.value);
}

export function inferredToolProperties(input: {
  op: string;
  schema: InputSchema;
  library?: Pick<Library, "people" | "unassigned">;
  file?: GenomeFile;
  person?: Person;
  path?: string;
  rows?: readonly PresentedField[];
}): Record<string, string> {
  const { op, schema, library, rows } = input;
  if (SKIP_OPERATIONS.has(op) || op.startsWith("ref/")) return {};

  const resolved =
    !input.file && input.path && library
      ? findLibrarySourceByPath(library.people, library.unassigned, input.path)
      : undefined;
  const file = input.file ?? resolved?.file;
  const person = input.person ?? resolved?.person;
  const path = input.path ?? resolved?.path;

  const build = inferFileBuild(file, path);
  const sex = inferFileSex(file, person);
  if (!build && !sex) return {};

  const rowByName = new Map(rows?.map((row) => [row.name, row]) ?? []);
  const inferred: Record<string, string> = {};

  for (const [name, property] of Object.entries(schema.properties)) {
    const choices = validStringChoices(property, rowByName.get(name));
    if (choices.length === 0) continue;
    if (build && BUILD_FIELD_NAMES.has(name)) {
      const matched = matchBuildChoice(build, choices);
      if (matched !== undefined) inferred[name] = matched;
    } else if (sex && SEX_FIELD_NAMES.has(name)) {
      const matched = matchSexChoice(sex, choices);
      if (matched !== undefined) inferred[name] = matched;
    }
  }
  return inferred;
}

export function applyInferredProperties(input: {
  inferred: Readonly<Record<string, string>>;
  drafts: Record<string, Draft>;
  errors: Record<string, string>;
  autoFilled: Set<string>;
  manualFields: ReadonlySet<string>;
}): string[] {
  const { inferred, drafts, errors, autoFilled, manualFields } = input;
  const changed: string[] = [];

  for (const field of [...autoFilled]) {
    if (manualFields.has(field)) {
      autoFilled.delete(field);
      continue;
    }
    if (!Object.hasOwn(inferred, field)) {
      if (drafts[field] !== "") {
        drafts[field] = "";
        delete errors[field];
        changed.push(field);
      }
      autoFilled.delete(field);
    }
  }

  for (const [field, value] of Object.entries(inferred)) {
    if (manualFields.has(field)) continue;
    const current = drafts[field];
    const empty = current === undefined || current === "";
    if (!empty && !autoFilled.has(field)) continue;
    if (current !== value) {
      drafts[field] = value;
      delete errors[field];
      changed.push(field);
    }
    autoFilled.add(field);
  }

  return changed;
}
