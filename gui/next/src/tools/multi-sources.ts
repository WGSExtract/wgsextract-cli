import { localPath } from "../guided/operations.ts";
import { message } from "../locale.ts";
import { orderPeople, type GenomeFile, type Library, type Person } from "../library.ts";
import { fileLinkSlug, replaceUrl } from "../router.ts";
import { fieldType, type InputSchema } from "./schema.ts";

export interface SourceRule {
  field: string;
  title: string;
  accepts: string;
  formats: readonly string[];
  minimum: number;
  primary?: string;
  onePerson?: boolean;
  priorityOrder?: boolean;
  oneFilePerPerson?: boolean;
  folders?: boolean;
  indexedReads?: boolean;
  sortedReads?: boolean;
  excludeGvcf?: boolean;
  anyFile?: boolean;
  guidance?: string;
}

const reads = ["CRAM", "BAM"];
const variants = ["VCF", "GVCF", "BCF"];

const rules: Readonly<Record<string, SourceRule | undefined>> = {
  "ancestry/relate": {
    field: "inputs",
    get title() {
      return message("next.tools.multiSources.relate.title");
    },
    get accepts() {
      return message("next.tools.multiSources.relate.accepts");
    },
    formats: [...reads, "VCF", "BCF", "CFASTA", "SOMALIER"],
    minimum: 2,
    oneFilePerPerson: true,
    indexedReads: true,
    excludeGvcf: true,
    get guidance() {
      return message("next.tools.multiSources.relate.guidance");
    },
  },
  "reads/merge": {
    field: "inputs",
    get title() {
      return message("next.tools.multiSources.readsMerge.title");
    },
    get accepts() {
      return message("next.tools.multiSources.readsMerge.accepts");
    },
    formats: reads,
    minimum: 2,
    sortedReads: true,
    onePerson: true,
    get guidance() {
      return message("next.tools.multiSources.readsMerge.guidance");
    },
  },
  "vcf/merge": {
    field: "extra_vcf",
    primary: "vcf_input",
    get title() {
      return message("next.tools.multiSources.vcfMerge.title");
    },
    get accepts() {
      return message("next.tools.multiSources.vcfMerge.accepts");
    },
    formats: variants,
    minimum: 2,
    onePerson: true,
    get guidance() {
      return message("next.tools.multiSources.vcfMerge.guidance");
    },
  },
  "qc/vcf": {
    field: "extra_vcf",
    primary: "vcf_input",
    get title() {
      return message("next.tools.multiSources.qcVcf.title");
    },
    get accepts() {
      return message("next.tools.multiSources.qcVcf.accepts");
    },
    formats: ["VCF", "GVCF"],
    minimum: 1,
    get guidance() {
      return message("next.tools.multiSources.qcVcf.guidance");
    },
  },
  "microarray/merge": {
    field: "inputs",
    get title() {
      return message("next.tools.multiSources.microarrayMerge.title");
    },
    get accepts() {
      return message("next.tools.multiSources.microarrayMerge.accepts");
    },
    formats: ["RAW", "KIT"],
    minimum: 2,
    onePerson: true,
    priorityOrder: true,
    get guidance() {
      return message("next.tools.multiSources.microarrayMerge.guidance");
    },
  },
  "workflow/run": {
    field: "vcf_inputs",
    get title() {
      return message("next.tools.multiSources.workflowRun.title");
    },
    get accepts() {
      return message("next.tools.multiSources.workflowRun.accepts");
    },
    formats: variants,
    minimum: 0,
    onePerson: true,
    get guidance() {
      return message("next.tools.multiSources.workflowRun.guidance");
    },
  },
  "health/pgx": {
    field: "outside_call",
    get title() {
      return message("next.tools.multiSources.healthPgx.title");
    },
    get accepts() {
      return message("next.tools.multiSources.healthPgx.accepts");
    },
    formats: [],
    minimum: 0,
    anyFile: true,
    get guidance() {
      return message("next.tools.multiSources.healthPgx.guidance");
    },
  },
  "sign/create": {
    field: "paths",
    get title() {
      return message("next.tools.multiSources.signCreate.title");
    },
    get accepts() {
      return message("next.tools.multiSources.signCreate.accepts");
    },
    formats: [...reads, ...variants, "CFASTA", "RAW", "FASTQ", "OTHER"],
    minimum: 1,
    folders: true,
    anyFile: true,
  },
};

export function sourceRule(op: string, schema: InputSchema) {
  const rule = Object.hasOwn(rules, op) ? rules[op] : undefined;
  const field = rule && schema.properties[rule.field];
  return field &&
    fieldType(field) === "array" &&
    field.items?.format === "path" &&
    (!rule.primary || schema.properties[rule.primary])
    ? rule
    : undefined;
}

export interface PickedSource {
  path: string;
  name: string;
  file?: GenomeFile;
  person?: Person;
}
export interface PeopleSourceRow {
  person: Person;
  files: PickedSource[];
  reason: string;
  reasonIsAbsence?: boolean;
  warning?: string;
}

const alignment = /\.(?:bam|cram)$/i;
const rawKit = /\.(?:raw|txt|tsv|csv)(?:\.(?:gz|zip))?$|\.(?:zip|gz)$/i;
const pathFormats = {
  BAM: /\.bam$/i,
  CRAM: /\.cram$/i,
  VCF: /\.vcf(?:\.(?:gz|bgz))?$/i,
  GVCF: /(?:\.g\.vcf|\.gvcf)(?:\.(?:gz|bgz))?$|\.g\.bcf$/i,
  BCF: /\.bcf$/i,
  CFASTA: /\.(?:cfa|bfa)(?:\.(?:gz|bgz))?$/i,
  SOMALIER: /\.somalier$/i,
  RAW: rawKit,
  KIT: rawKit,
};
const formatMatchers: Readonly<Record<string, RegExp>> = pathFormats;

export const isVariantInput = (path: string) => pathFormats.VCF.test(path) || pathFormats.BCF.test(path);

export function acceptsPath(rule: SourceRule, path: string) {
  return (
    localPath(path) &&
    !/[\r\n]/.test(path) &&
    (!rule.excludeGvcf || !pathFormats.GVCF.test(path)) &&
    (rule.anyFile || rule.formats.some((format) => formatMatchers[format]?.test(path)))
  );
}

function librarySource(rule: SourceRule, file: GenomeFile, person?: Person): PickedSource | undefined {
  const path = file.location ?? file.path;
  if (
    !path ||
    file.status === "being_made" ||
    !acceptsPath(rule, path) ||
    !rule.formats.length ||
    (rule.excludeGvcf && file.tag.toUpperCase() === "GVCF") ||
    (rule.indexedReads && alignment.test(path) && file.readiness?.index === "missing") ||
    (rule.sortedReads && file.readiness?.coordinate_sorted === false)
  )
    return;
  return { path, name: file.name, file, person };
}

function rank(entry: PickedSource) {
  const file = entry.file;
  if (!file) return 0;
  if (alignment.test(entry.path) && file.readiness?.index === "present") return 0;
  if (file.status === "ready") return alignment.test(entry.path) ? 2 : 1;
  return 3;
}

export function peopleFor(rule: SourceRule, library?: Library): PeopleSourceRow[] {
  return orderPeople((library?.people ?? []).filter(({ removed }) => !removed)).map((person) => {
    const files = person.files
      .flatMap((file) => librarySource(rule, file, person) ?? [])
      .sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name));
    const needsIndex =
      rule.indexedReads &&
      person.files.some(
        (file) => file.readiness?.index === "missing" && alignment.test(file.location ?? file.path ?? "")
      );
    const onlyMicroarray =
      rule.indexedReads && person.files.every(({ tag }) => ["RAW", "KIT"].includes(tag.toUpperCase()));
    const reasonIsAbsence = !person.files.length || (!needsIndex && !onlyMicroarray);
    const reason = !person.files.length
      ? "No files in the Library."
      : needsIndex
        ? "Create an index for this person’s BAM or CRAM first."
        : onlyMicroarray
          ? "Only microarray files. Relatedness needs a genome, VCF or sketch."
          : `No compatible file. This tool needs ${rule.accepts}.`;
    return { person, files, reason, reasonIsAbsence };
  });
}

export function unassignedFor(rule: SourceRule, library?: Library) {
  return (library?.unassigned ?? []).flatMap((file) => librarySource(rule, file) ?? []);
}

export function addSources(rule: SourceRule, current: PickedSource[], more: PickedSource[]) {
  return more.reduce((selected, entry) => {
    const owner = selected.find(({ person }) => person)?.person;
    if (
      selected.some(
        ({ path, person }) => path === entry.path || (rule.oneFilePerPerson && person && person.id === entry.person?.id)
      ) ||
      (rule.onePerson && owner && entry.person && owner.id !== entry.person.id)
    )
      return selected;
    return [...selected, entry];
  }, current);
}

export function linkedSources(
  rule: SourceRule,
  library: Library,
  ids: string[] | undefined,
  personId: string | null,
  fileId: string | null
) {
  const people = peopleFor(rule, library);
  const scoped = people.find(({ person }) => person.id === personId)?.files ?? [];
  const eligible =
    ids === undefined && personId ? scoped : [...people.flatMap(({ files }) => files), ...unassignedFor(rule, library)];
  const linked = ids ?? (fileId ? [fileId] : []);
  const picks = addSources(
    rule,
    [],
    linked.flatMap((id) => eligible.find(({ file }) => file?.id === id) ?? [])
  );
  if (ids !== undefined || fileId) return picks;
  // Don't enable optional inputs unless the link identifies those files.
  if (!rule.minimum) return [];
  return scoped.slice(0, 1);
}

export function syncSourcesUrl(selected: PickedSource[]) {
  const url = new URL(location.href);
  url.searchParams.delete("source");
  const slugs = selected.flatMap(({ file }) => (file ? [fileLinkSlug(file)] : []));
  for (const slug of slugs.length ? slugs : [""]) url.searchParams.append("source", slug);
  replaceUrl(`${url.pathname}${url.search}`);
}
