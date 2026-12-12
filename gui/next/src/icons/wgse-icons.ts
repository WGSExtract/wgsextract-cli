export const WGSE_ICON_NAMES = [
  "ancestry",
  "chromosome",
  "coverage",
  "dfasta",
  "genome",
  "haplogroup",
  "microarray",
  "mtdna",
  "person-genome",
  "reference-genome",
  "relatives",
  "vcf",
  "y-chromosome",
  "yfull-upload",
] as const;

export type WgseIconName = (typeof WGSE_ICON_NAMES)[number];

export type SvgPrimitiveTag = "path" | "rect" | "circle" | "ellipse";

export interface SvgPrimitive {
  tag: SvgPrimitiveTag;
  attrs: Readonly<Record<string, string>>;
}

const ELEMENT_RE = /<(path|rect|circle|ellipse)\s+([^>]*?)\s*\/>/g;
const ATTR_RE = /([a-zA-Z][a-zA-Z0-9-]*)\s*=\s*"([^"]*)"/g;

function isPrimitiveTag(tag: string): tag is SvgPrimitiveTag {
  return tag === "path" || tag === "rect" || tag === "circle" || tag === "ellipse";
}

export function parseWgseSvg(raw: string): readonly SvgPrimitive[] {
  const nodes: SvgPrimitive[] = [];
  for (const match of raw.matchAll(ELEMENT_RE)) {
    const [, tag, attrText] = match;
    if (!tag || !isPrimitiveTag(tag) || attrText === undefined) continue;
    const attrs: Record<string, string> = {};
    for (const attr of attrText.matchAll(ATTR_RE)) {
      const [, name, value] = attr;
      if (name !== undefined && value !== undefined) attrs[name] = value;
    }
    nodes.push({ tag, attrs });
  }
  return nodes;
}

export function fileTagIcon(tag: string): WgseIconName | undefined {
  switch (tag.trim().toUpperCase()) {
    case "BAM":
    case "CRAM":
      return "genome";
    case "VCF":
    case "GVCF":
    case "BCF":
      return "vcf";
    case "RAW":
    case "KIT":
      return "microarray";
    case "DFASTA":
    case "DFNA":
      return "dfasta";
    default:
      return undefined;
  }
}

const groupIcons: Readonly<Record<string, WgseIconName>> = {
  Align: "reference-genome",
  "Long reads": "genome",
  "Call variants": "vcf",
  Quality: "coverage",
  Annotate: "vcf",
  Extract: "chromosome",
  Lineage: "haplogroup",
};

export function toolGroupIcon(group: string): WgseIconName | undefined {
  return groupIcons[group];
}

const slugIcons: Readonly<Record<string, WgseIconName>> = {
  // Files
  "merge-reads": "genome",
  "merge-vcf": "vcf",
  "gvcf-to-vcf": "vcf",
  "unindex-vcf": "vcf",
  "liftover-raw": "microarray",
  "merge-raw": "microarray",
  "sample-facts": "person-genome",
  // Align
  realign: "reference-genome",
  align: "reference-genome",
  "pet-align": "genome",
  // Long reads
  basecall: "genome",
  "panel-bed": "chromosome",
  // Call variants
  "call-variants": "vcf",
  deepvariant: "vcf",
  gatk: "vcf",
  freebayes: "vcf",
  clair3: "vcf",
  "structural-variants": "vcf",
  cnv: "chromosome",
  phase: "chromosome",
  trio: "relatives",
  impute: "vcf",
  // Quality
  coverage: "coverage",
  "coverage-sample": "coverage",
  relatedness: "relatives",
  "vcf-quality": "vcf",
  "compare-raw": "microarray",
  "dfasta-compare": "dfasta",
  "reference-n-counts": "reference-genome",
  gene: "chromosome",
  "file-info": "genome",
  "chip-info": "microarray",
  callability: "vcf",
  // Annotate
  vep: "vcf",
  scores: "vcf",
  typing: "chromosome",
  "filter-vcf": "vcf",
  "annotate-vcf": "vcf",
  "annotation-chain": "vcf",
  "research-acmg": "vcf",
  "sv-frequency": "vcf",
  // Reports
  report: "person-genome",
  pgs: "genome",
  methylation: "genome",
  comprehensive: "genome",
  // Extract
  region: "chromosome",
  mtdna: "mtdna",
  "y-chromosome": "y-chromosome",
  microarray: "microarray",
  "read-subset": "genome",
  "chromosome-set": "chromosome",
  consensus: "genome",
  "diploid-consensus": "dfasta",
  "dfasta-phase": "dfasta",
  yfull: "yfull-upload",
  // Lineage
  "y-haplogroup": "haplogroup",
  "mt-haplogroup": "haplogroup",
  "y-str": "y-chromosome",
  "ancestry-proportions": "ancestry",
};

export function toolIcon(slug: string): WgseIconName | undefined {
  return slugIcons[slug];
}
