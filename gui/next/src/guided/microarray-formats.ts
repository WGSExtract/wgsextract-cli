import { formatList, message } from "../locale.ts";

export type MicroarrayCategoryId = "combined" | "consumer" | "reich";
export type MicroarrayFootnote = "build36" | "build38";
export type FormatPreset = "recommended" | "all" | "none";
export type MicroarrayOutputKind = "combined" | "kit" | "aadr_panel";

/** Each AADR panel writes six files: .bed, .bim, .fam, .geno, .snp, .ind. */
export const AADR_FILES_PER_PANEL = 6;

/** Matches `validate_aadr_sample_id` in `src/wgsextract_cli/core/microarray/aadr.py`. */
export const AADR_SAMPLE_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,38}$/;

export function aadrSampleIdError(value: string | undefined): string | undefined {
  const trimmed = value?.trim() ?? "";
  if (!trimmed || AADR_SAMPLE_ID_PATTERN.test(trimmed)) return undefined;
  return message("next.ui.guided.dnaTest.aadr-sample-label-invalid");
}

export interface MicroarrayFormatSpec {
  readonly id: MicroarrayFormatId;
  readonly version: string;
  readonly groupId: string;
  readonly categoryId: MicroarrayCategoryId;
  readonly vendorLabel: string;
  readonly outputKind: MicroarrayOutputKind;
  readonly outputFiles: number;
  readonly recommended?: boolean;
  readonly research?: boolean;
  readonly requiresAadr2m?: boolean;
  readonly footnote?: MicroarrayFootnote;
}

export interface MicroarrayOutputPreview {
  readonly kitFiles: readonly string[];
  readonly researchPanels: readonly string[];
  readonly kitCount: number;
  readonly researchPanelCount: number;
  readonly researchFileCount: number;
  readonly totalFiles: number;
  readonly retainsCombinedKit: boolean;
  readonly items: readonly string[];
}

export interface MicroarrayGroupSpec {
  readonly id: string;
  readonly categoryId: MicroarrayCategoryId;
  readonly labelKey?: string;
  readonly literalLabel?: string;
  readonly tooltipKey?: string;
}

export interface MicroarrayCategorySpec {
  readonly id: MicroarrayCategoryId;
  readonly labelKey: string;
  readonly descriptionKey?: string;
}

export const microarrayFormatSpecs = [
  {
    id: "combined_v3",
    version: "v3",
    groupId: "combined",
    categoryId: "combined",
    vendorLabel: "CombinedKit",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "all",
    version: "v5",
    groupId: "combined",
    categoryId: "combined",
    vendorLabel: "CombinedKit",
    outputKind: "combined",
    outputFiles: 1,
    recommended: true,
  },
  {
    id: "23andme_v2",
    version: "v1/v2",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "23andme_v3",
    version: "v3",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "23andme_v4",
    version: "v4",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "23andme_v5",
    version: "v5",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    outputKind: "kit",
    outputFiles: 1,
    recommended: true,
  },
  {
    id: "23andme_v35",
    version: "v3+v5",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    outputKind: "kit",
    outputFiles: 1,
    recommended: true,
  },
  {
    id: "23andme_api",
    version: "API",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ancestry_v1",
    version: "v1",
    groupId: "ancestry",
    categoryId: "consumer",
    vendorLabel: "AncestryDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ancestry_v2ab",
    version: "v2ab",
    groupId: "ancestry",
    categoryId: "consumer",
    vendorLabel: "AncestryDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ancestry_v2cd",
    version: "v2cd",
    groupId: "ancestry",
    categoryId: "consumer",
    vendorLabel: "AncestryDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ancestry_v2e",
    version: "v2e",
    groupId: "ancestry",
    categoryId: "consumer",
    vendorLabel: "AncestryDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ftdna_v1_affy",
    version: "v1",
    groupId: "ftdna",
    categoryId: "consumer",
    vendorLabel: "FamilyTreeDNA",
    outputKind: "kit",
    outputFiles: 1,
    footnote: "build36",
  },
  {
    id: "ftdna_v2",
    version: "v2",
    groupId: "ftdna",
    categoryId: "consumer",
    vendorLabel: "FamilyTreeDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ftdna_v3",
    version: "v3",
    groupId: "ftdna",
    categoryId: "consumer",
    vendorLabel: "FamilyTreeDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ftdna_v4",
    version: "v4",
    groupId: "ftdna",
    categoryId: "consumer",
    vendorLabel: "FamilyTreeDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ftdna_v2y",
    version: "v2y",
    groupId: "ftdna_y",
    categoryId: "consumer",
    vendorLabel: "FTDNA (Y only)",
    outputKind: "kit",
    outputFiles: 1,
    footnote: "build38",
  },
  {
    id: "ftdna_v3y",
    version: "v3y",
    groupId: "ftdna_y",
    categoryId: "consumer",
    vendorLabel: "FTDNA (Y only)",
    outputKind: "kit",
    outputFiles: 1,
    footnote: "build38",
  },
  {
    id: "ftdna_v4y",
    version: "v4y",
    groupId: "ftdna_y",
    categoryId: "consumer",
    vendorLabel: "FTDNA (Y only)",
    outputKind: "kit",
    outputFiles: 1,
    footnote: "build38",
  },
  {
    id: "ldna_v1",
    version: "v1",
    groupId: "ldna",
    categoryId: "consumer",
    vendorLabel: "Living DNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "ldna_v2",
    version: "v2",
    groupId: "ldna",
    categoryId: "consumer",
    vendorLabel: "Living DNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "myheritage_v1",
    version: "v1",
    groupId: "myheritage",
    categoryId: "consumer",
    vendorLabel: "MyHeritage",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "myheritage_v2",
    version: "v2",
    groupId: "myheritage",
    categoryId: "consumer",
    vendorLabel: "MyHeritage",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "myheritage_v3",
    version: "v3",
    groupId: "myheritage",
    categoryId: "consumer",
    vendorLabel: "MyHeritage",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "tellmegen",
    version: "v1",
    groupId: "tellmegen",
    categoryId: "consumer",
    vendorLabel: "tellmeGen",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "genera",
    version: "v1",
    groupId: "genera",
    categoryId: "consumer",
    vendorLabel: "Genera",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "mthfr",
    version: "v1",
    groupId: "mthfr",
    categoryId: "consumer",
    vendorLabel: "MTHFR Genetics",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "meudna_v1",
    version: "v1",
    groupId: "meudna",
    categoryId: "consumer",
    vendorLabel: "meuDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "meudna_v2",
    version: "v2",
    groupId: "meudna",
    categoryId: "consumer",
    vendorLabel: "meuDNA",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "selfdecode",
    version: "v1",
    groupId: "selfdecode",
    categoryId: "consumer",
    vendorLabel: "SelfDecode",
    outputKind: "kit",
    outputFiles: 1,
    footnote: "build38",
  },
  {
    id: "nucleus",
    version: "v1",
    groupId: "nucleus",
    categoryId: "consumer",
    vendorLabel: "Nucleus Genomics",
    outputKind: "kit",
    outputFiles: 1,
  },
  {
    id: "aadr_ho",
    version: "HOv1",
    groupId: "aadr",
    categoryId: "reich",
    vendorLabel: "AADR",
    outputKind: "aadr_panel",
    outputFiles: AADR_FILES_PER_PANEL,
    research: true,
  },
  {
    id: "aadr_1240k",
    version: "1240K",
    groupId: "aadr",
    categoryId: "reich",
    vendorLabel: "AADR",
    outputKind: "aadr_panel",
    outputFiles: AADR_FILES_PER_PANEL,
    research: true,
  },
  {
    id: "aadr_2m",
    version: "2M",
    groupId: "aadr",
    categoryId: "reich",
    vendorLabel: "AADR",
    outputKind: "aadr_panel",
    outputFiles: AADR_FILES_PER_PANEL,
    research: true,
    requiresAadr2m: true,
  },
] as const;

export type MicroarrayFormatId = (typeof microarrayFormatSpecs)[number]["id"];

export const microarrayCategories: readonly MicroarrayCategorySpec[] = [
  { id: "combined", labelKey: "next.data.dna-test.category.wgse" },
  {
    id: "consumer",
    labelKey: "next.data.dna-test.category.consumer",
    descriptionKey: "next.data.dna-test.category.consumer.help",
  },
  {
    id: "reich",
    labelKey: "next.data.dna-test.category.reich",
    descriptionKey: "next.data.dna-test.category.reich.help",
  },
];

export const microarrayGroups: readonly MicroarrayGroupSpec[] = [
  {
    id: "combined",
    categoryId: "combined",
    labelKey: "next.data.dna-test.group.combined",
    tooltipKey: "next.data.dna-test.group.combined.help",
  },
  { id: "23andme", categoryId: "consumer", literalLabel: "23andMe" },
  { id: "ancestry", categoryId: "consumer", literalLabel: "AncestryDNA" },
  { id: "ftdna", categoryId: "consumer", literalLabel: "FamilyTreeDNA" },
  { id: "ftdna_y", categoryId: "consumer", labelKey: "next.data.dna-test.group.ftdna-y" },
  { id: "ldna", categoryId: "consumer", literalLabel: "Living DNA" },
  { id: "myheritage", categoryId: "consumer", literalLabel: "MyHeritage" },
  { id: "tellmegen", categoryId: "consumer", literalLabel: "tellmeGen" },
  { id: "genera", categoryId: "consumer", literalLabel: "Genera" },
  { id: "mthfr", categoryId: "consumer", literalLabel: "MTHFR Genetics" },
  { id: "meudna", categoryId: "consumer", literalLabel: "meuDNA" },
  { id: "selfdecode", categoryId: "consumer", literalLabel: "SelfDecode" },
  {
    id: "nucleus",
    categoryId: "consumer",
    literalLabel: "Nucleus Genomics",
    tooltipKey: "next.data.dna-test.group.nucleus.help",
  },
  {
    id: "aadr",
    categoryId: "reich",
    labelKey: "next.data.dna-test.group.aadr",
    tooltipKey: "next.data.dna-test.group.aadr.help",
  },
];

const specById = new Map<string, MicroarrayFormatSpec>(microarrayFormatSpecs.map((spec) => [spec.id, spec]));
const groupById = new Map<string, MicroarrayGroupSpec>(microarrayGroups.map((group) => [group.id, group]));
const combinedV5Aliases = new Set(["all", "combined_all", "combined_v5", "combinedkit_v5"]);
const extraAadrAliases = new Set(["aadr_1240k+ho", "aadr_1240k_ho"]);
// Matches is_t2t_build in wgsextract_cli/core/builds.py (not other T2T assemblies).
const chm13Builds = new Set([
  "t2t",
  "t2tv20",
  "t2tv2",
  "t2tv2.0",
  "chm13",
  "chm13v2",
  "chm13v2.0",
  "t2t chm13",
  "t2t-chm13",
  "t2t-chm13v2.0",
  "t2tv20a",
  "t2tv11",
  "t2tv10",
  "t2tv09",
  "hppv11",
  "hppv1",
]);

export function normalizeFormatKey(id: string): string {
  return id.trim().toLowerCase().replaceAll("-", "_");
}

export const recommendedMicroarrayFormats: readonly MicroarrayFormatId[] = microarrayFormatSpecs
  .filter((spec) => "recommended" in spec && spec.recommended)
  .map((spec) => spec.id);

export const aadrFormatIds: readonly MicroarrayFormatId[] = microarrayFormatSpecs
  .filter((spec) => "research" in spec && spec.research)
  .map((spec) => spec.id);

export function groupLabel(group: MicroarrayGroupSpec): string {
  return group.labelKey ? message(group.labelKey) : (group.literalLabel ?? group.id);
}

export function formatDisplayName(id: string): string {
  const norm = normalizeFormatKey(id);
  const spec = specById.get(norm);
  if (!spec) return combinedV5Aliases.has(norm) ? formatDisplayName("all") : id;
  if (spec.groupId === "combined") return `CombinedKit ${spec.version}`;
  const group = groupById.get(spec.groupId);
  const vendor = group ? groupLabel(group) : spec.vendorLabel;
  return `${vendor} · ${spec.version}`;
}

export function recommendedMicroarraySummary(): string {
  return message("next.ui.guided.dnaTest.recommended-summary", {
    formats: formatList(recommendedMicroarrayFormats.map(formatDisplayName)),
  });
}

export function isFormatEnabled(id: string, opts: { aadr2mInstalled: boolean }): boolean {
  const spec = specById.get(normalizeFormatKey(id));
  return !(spec?.requiresAadr2m && !opts.aadr2mInstalled);
}

export function presetSelection(preset: FormatPreset, opts: { aadr2mInstalled: boolean }): MicroarrayFormatId[] {
  if (preset === "none") return [];
  if (preset === "recommended") return [...recommendedMicroarrayFormats];
  return microarrayFormatSpecs.filter((spec) => isFormatEnabled(spec.id, opts)).map((spec) => spec.id);
}

export function canonicalizeFormats(selected: readonly string[]): string[] {
  const known = new Set<string>();
  const extras: string[] = [];
  const seenExtras = new Set<string>();
  for (const raw of selected) {
    const trimmed = raw.trim();
    if (!trimmed) continue;
    const norm = normalizeFormatKey(trimmed);
    if (specById.has(norm)) {
      known.add(norm);
    } else if (!seenExtras.has(trimmed)) {
      seenExtras.add(trimmed);
      extras.push(trimmed);
    }
  }
  const ordered = microarrayFormatSpecs.filter((spec) => known.has(spec.id)).map((spec) => spec.id);
  return [...ordered, ...extras];
}

export function filterEnabledFormats(selected: readonly string[], opts: { aadr2mInstalled: boolean }): string[] {
  return canonicalizeFormats(selected).filter((id) => isFormatEnabled(id, opts));
}

export function unavailableFormats(selected: readonly string[], opts: { aadr2mInstalled: boolean }): string[] {
  return selected.map((id) => id.trim()).filter((id) => Boolean(id) && !isFormatEnabled(id, opts));
}

export function microarrayResourceError(
  formats: unknown,
  opts: { aadr2mInstalled: boolean; checkFailed?: boolean }
): string | undefined {
  const list = Array.isArray(formats)
    ? formats.filter((item): item is string => typeof item === "string")
    : typeof formats === "string"
      ? formats.split(",")
      : [];
  if (!unavailableFormats(list, { aadr2mInstalled: false }).length) return undefined;
  if (opts.checkFailed) return message("next.data.dna-test.aadr-2m-check-failed");
  return opts.aadr2mInstalled ? undefined : message("next.data.dna-test.aadr-2m-needs-panel");
}

export function hasAadrFormat(selected: readonly string[]): boolean {
  return selected.some((id) => {
    const norm = normalizeFormatKey(id);
    return specById.get(norm)?.outputKind === "aadr_panel" || extraAadrAliases.has(norm);
  });
}

export function showCombinedKitOmission(selected: readonly string[], sourceBuild?: string | null): boolean {
  return (
    selected.some((id) => normalizeFormatKey(id) === "all") &&
    hasAadrFormat(selected) &&
    !chm13Builds.has(sourceBuild?.trim().toLowerCase() ?? "")
  );
}

function classifyFormatOutput(id: string): { kind: MicroarrayOutputKind; key: string; files: number } {
  const norm = normalizeFormatKey(id);
  const spec = specById.get(norm);
  if (spec) return { kind: spec.outputKind, key: spec.id, files: spec.outputFiles };
  if (extraAadrAliases.has(norm)) return { kind: "aadr_panel", key: "aadr_1240k_ho", files: AADR_FILES_PER_PANEL };
  if (combinedV5Aliases.has(norm)) return { kind: "combined", key: "all", files: 1 };
  return { kind: "kit", key: id, files: 1 };
}

/**
 * Derive the retained output preview from the same rule as
 * `src/wgsextract_cli/commands/microarray.py:_output_units`:
 * - CombinedKit v5 is retained only when no AADR panel is requested (or a genotype table is requested).
 * - Each consumer kit (including CombinedKit v3) writes 1 kit file.
 * - Each AADR research panel writes 6 PLINK/EIGENSTRAT files (.bed/.bim/.fam/.geno/.snp/.ind).
 */
export function microarrayOutputPreview(
  selected: readonly string[],
  opts?: { tableFormat?: boolean }
): MicroarrayOutputPreview {
  const formats = canonicalizeFormats(selected);
  const retainsCombinedKit = formats.length > 0 && (!hasAadrFormat(formats) || opts?.tableFormat === true);
  const kitFiles: string[] = [];
  const researchPanels: string[] = [];
  const seenPanels = new Set<string>();
  let researchFileCount = 0;
  let combinedIncluded = false;

  for (const id of formats) {
    const entry = classifyFormatOutput(id);
    if (entry.kind === "aadr_panel") {
      if (seenPanels.has(entry.key)) continue;
      seenPanels.add(entry.key);
      researchPanels.push(formatDisplayName(id));
      researchFileCount += entry.files;
    } else if (entry.kind === "combined") {
      if (retainsCombinedKit && !combinedIncluded) {
        kitFiles.push(formatDisplayName("all"));
        combinedIncluded = true;
      }
    } else {
      kitFiles.push(formatDisplayName(id));
    }
  }

  if (retainsCombinedKit && !combinedIncluded) kitFiles.push(formatDisplayName("all"));

  return {
    kitFiles,
    researchPanels,
    kitCount: kitFiles.length,
    researchPanelCount: researchPanels.length,
    researchFileCount,
    totalFiles: kitFiles.length + researchFileCount,
    retainsCombinedKit,
    items: [...kitFiles, ...researchPanels],
  };
}

export function microarrayMatrixSections() {
  return microarrayCategories.map((category) => ({
    id: category.id,
    label: message(category.labelKey),
    description: category.descriptionKey ? message(category.descriptionKey) : undefined,
    groups: microarrayGroups
      .filter((group) => group.categoryId === category.id)
      .map((group) => ({
        id: group.id,
        label: groupLabel(group),
        tooltip: group.tooltipKey ? message(group.tooltipKey) : undefined,
        formats: microarrayFormatSpecs
          .filter((spec) => spec.groupId === group.id)
          .map((spec) => ({
            ...spec,
            fullLabel: formatDisplayName(spec.id),
          })),
      })),
  }));
}

export const microarrayFormatChoices = microarrayFormatSpecs.map((spec) => ({
  value: spec.id,
  get label() {
    return formatDisplayName(spec.id);
  },
}));
