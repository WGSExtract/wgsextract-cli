import { message } from "../locale.ts";

export type MicroarrayCategoryId = "combined" | "consumer" | "reich";
export type MicroarrayFootnote = "build36" | "build38";
export type FormatPreset = "recommended" | "all" | "none";

export interface MicroarrayFormatSpec {
  readonly id: MicroarrayFormatId;
  readonly version: string;
  readonly groupId: string;
  readonly categoryId: MicroarrayCategoryId;
  readonly vendorLabel: string;
  readonly recommended?: boolean;
  readonly research?: boolean;
  readonly requiresAadr2m?: boolean;
  readonly footnote?: MicroarrayFootnote;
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
  },
  {
    id: "all",
    version: "v5",
    groupId: "combined",
    categoryId: "combined",
    vendorLabel: "CombinedKit",
    recommended: true,
  },
  { id: "23andme_v2", version: "v1/v2", groupId: "23andme", categoryId: "consumer", vendorLabel: "23andMe" },
  { id: "23andme_v3", version: "v3", groupId: "23andme", categoryId: "consumer", vendorLabel: "23andMe" },
  { id: "23andme_v4", version: "v4", groupId: "23andme", categoryId: "consumer", vendorLabel: "23andMe" },
  {
    id: "23andme_v5",
    version: "v5",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    recommended: true,
  },
  {
    id: "23andme_v35",
    version: "v3+v5",
    groupId: "23andme",
    categoryId: "consumer",
    vendorLabel: "23andMe",
    recommended: true,
  },
  { id: "23andme_api", version: "API", groupId: "23andme", categoryId: "consumer", vendorLabel: "23andMe" },
  { id: "ancestry_v1", version: "v1", groupId: "ancestry", categoryId: "consumer", vendorLabel: "AncestryDNA" },
  { id: "ancestry_v2ab", version: "v2ab", groupId: "ancestry", categoryId: "consumer", vendorLabel: "AncestryDNA" },
  { id: "ancestry_v2cd", version: "v2cd", groupId: "ancestry", categoryId: "consumer", vendorLabel: "AncestryDNA" },
  { id: "ancestry_v2e", version: "v2e", groupId: "ancestry", categoryId: "consumer", vendorLabel: "AncestryDNA" },
  {
    id: "ftdna_v1_affy",
    version: "v1",
    groupId: "ftdna",
    categoryId: "consumer",
    vendorLabel: "FamilyTreeDNA",
    footnote: "build36",
  },
  { id: "ftdna_v2", version: "v2", groupId: "ftdna", categoryId: "consumer", vendorLabel: "FamilyTreeDNA" },
  { id: "ftdna_v3", version: "v3", groupId: "ftdna", categoryId: "consumer", vendorLabel: "FamilyTreeDNA" },
  { id: "ftdna_v4", version: "v4", groupId: "ftdna", categoryId: "consumer", vendorLabel: "FamilyTreeDNA" },
  {
    id: "ftdna_v2y",
    version: "v2y",
    groupId: "ftdna_y",
    categoryId: "consumer",
    vendorLabel: "FTDNA (Y only)",
    footnote: "build38",
  },
  {
    id: "ftdna_v3y",
    version: "v3y",
    groupId: "ftdna_y",
    categoryId: "consumer",
    vendorLabel: "FTDNA (Y only)",
    footnote: "build38",
  },
  {
    id: "ftdna_v4y",
    version: "v4y",
    groupId: "ftdna_y",
    categoryId: "consumer",
    vendorLabel: "FTDNA (Y only)",
    footnote: "build38",
  },
  { id: "ldna_v1", version: "v1", groupId: "ldna", categoryId: "consumer", vendorLabel: "Living DNA" },
  { id: "ldna_v2", version: "v2", groupId: "ldna", categoryId: "consumer", vendorLabel: "Living DNA" },
  { id: "myheritage_v1", version: "v1", groupId: "myheritage", categoryId: "consumer", vendorLabel: "MyHeritage" },
  { id: "myheritage_v2", version: "v2", groupId: "myheritage", categoryId: "consumer", vendorLabel: "MyHeritage" },
  { id: "myheritage_v3", version: "v3", groupId: "myheritage", categoryId: "consumer", vendorLabel: "MyHeritage" },
  { id: "tellmegen", version: "v1", groupId: "tellmegen", categoryId: "consumer", vendorLabel: "tellmeGen" },
  { id: "genera", version: "v1", groupId: "genera", categoryId: "consumer", vendorLabel: "Genera" },
  { id: "mthfr", version: "v1", groupId: "mthfr", categoryId: "consumer", vendorLabel: "MTHFR Genetics" },
  { id: "meudna_v1", version: "v1", groupId: "meudna", categoryId: "consumer", vendorLabel: "meuDNA" },
  { id: "meudna_v2", version: "v2", groupId: "meudna", categoryId: "consumer", vendorLabel: "meuDNA" },
  {
    id: "selfdecode",
    version: "v1",
    groupId: "selfdecode",
    categoryId: "consumer",
    vendorLabel: "SelfDecode",
    footnote: "build38",
  },
  { id: "nucleus", version: "v1", groupId: "nucleus", categoryId: "consumer", vendorLabel: "Nucleus Genomics" },
  {
    id: "aadr_ho",
    version: "HOv1",
    groupId: "aadr",
    categoryId: "reich",
    vendorLabel: "AADR",
    research: true,
  },
  {
    id: "aadr_1240k",
    version: "1240K",
    groupId: "aadr",
    categoryId: "reich",
    vendorLabel: "AADR",
    research: true,
  },
  {
    id: "aadr_2m",
    version: "2M",
    groupId: "aadr",
    categoryId: "reich",
    vendorLabel: "AADR",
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
  const spec = specById.get(id);
  if (!spec) return id;
  if (spec.groupId === "combined") return `CombinedKit ${spec.version}`;
  const group = groupById.get(spec.groupId);
  const vendor = group ? groupLabel(group) : spec.vendorLabel;
  return `${vendor} · ${spec.version}`;
}

export function isFormatEnabled(id: string, opts: { aadr2mInstalled: boolean }): boolean {
  const spec = specById.get(id);
  return !(spec?.requiresAadr2m && !opts.aadr2mInstalled);
}

export function presetSelection(preset: FormatPreset, opts: { aadr2mInstalled: boolean }): MicroarrayFormatId[] {
  if (preset === "none") return [];
  if (preset === "recommended") return [...recommendedMicroarrayFormats];
  return microarrayFormatSpecs.filter((spec) => isFormatEnabled(spec.id, opts)).map((spec) => spec.id);
}

export function canonicalizeFormats(selected: readonly string[]): string[] {
  const unique = new Set(selected.map((id) => id.trim()).filter(Boolean));
  const ordered = microarrayFormatSpecs.filter((spec) => unique.has(spec.id)).map((spec) => spec.id);
  const extras = [...unique].filter((id) => !specById.has(id));
  return [...ordered, ...extras];
}

export function filterEnabledFormats(selected: readonly string[], opts: { aadr2mInstalled: boolean }): string[] {
  return canonicalizeFormats(selected).filter((id) => isFormatEnabled(id, opts));
}

export function hasAadrFormat(selected: readonly string[]): boolean {
  return selected.some((id) => specById.get(id)?.research === true);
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
