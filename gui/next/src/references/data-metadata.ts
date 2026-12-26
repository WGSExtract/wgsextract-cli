import { resourceLicenseSummary } from "../../../app/shared/policy.ts";
import { activeLocale, message } from "../locale.ts";

export type DatasetMetadata = {
  purpose: string;
  source: string;
  license: string;
  version: string;
  estimatedSize: string;
  estimatedBytes?: number;
  note?: string;
};

type StaticMeta = {
  purposeKey: string;
  policyLicenseId: string;
  noteKey?: string;
  source: string;
  version: string;
  /** Localized label that replaces `version` for datasets without a release number. */
  versionKey?: string;
  estimatedSize: string;
  estimatedBytes: number;
};

const CATALOG: Record<string, StaticMeta> = {
  bootstrap: {
    purposeKey: "next.references.meta.bootstrap.purpose",
    policyLicenseId: "bootstrap",
    source: "WGS Extract (github.com/WGSExtract/wgsextract-cli)",
    version: "",
    estimatedSize: "~193 MB",
    estimatedBytes: 193_000_000,
  },
  "gene-map": {
    purposeKey: "next.references.meta.geneMap.purpose",
    policyLicenseId: "gene_map",
    source: "NCBI RefSeq / UCSC (genome.ucsc.edu)",
    version: "RefSeq",
    estimatedSize: "~2 MB",
    estimatedBytes: 2_000_000,
  },
  dbsnp: {
    purposeKey: "next.references.meta.dbsnp.purpose",
    policyLicenseId: "dbsnp",
    source: "NCBI / NIH (ncbi.nlm.nih.gov/snp)",
    version: "157",
    estimatedSize: "~450 MB / build",
    estimatedBytes: 450_000_000,
  },
  cytobands: {
    purposeKey: "next.references.meta.cytobands.purpose",
    policyLicenseId: "cytobands",
    source: "UCSC Genomics Institute (genome.ucsc.edu)",
    version: "UCSC",
    estimatedSize: "~40 KB",
    estimatedBytes: 40_000,
  },
  "microarray-targets": {
    purposeKey: "next.references.meta.microarray.purpose",
    policyLicenseId: "microarray",
    source: "WGS Extract reference bootstrap",
    version: "",
    versionKey: "next.references.meta.versionChipTargets",
    estimatedSize: "~25 MB",
    estimatedBytes: 25_000_000,
  },
  aadr: {
    purposeKey: "next.references.meta.aadr.purpose",
    policyLicenseId: "aadr",
    source: "WGS Extract (David Reich Lab AADR v66.p1)",
    version: "v66.p1 (HO, 1240K, 2M)",
    estimatedSize: "~38 MB",
    estimatedBytes: 38_200_000,
  },
  ancestry: {
    purposeKey: "next.references.meta.ancestry.purpose",
    policyLicenseId: "ancestry",
    source: "gnomAD v3.1 HGDP + 1KG (Broad Institute)",
    version: "v1 (K=7, K=12)",
    estimatedSize: "~16 MB",
    estimatedBytes: 16_000_000,
  },
  ybrowse: {
    purposeKey: "next.references.meta.ybrowse.purpose",
    policyLicenseId: "ybrowse",
    source: "Thomas Krahn / YSEQ (ybrowse.org)",
    version: "",
    versionKey: "next.references.meta.versionGrch38Snapshot",
    estimatedSize: "~25 MB",
    estimatedBytes: 25_000_000,
  },
  vep: {
    purposeKey: "next.references.meta.vep.purpose",
    policyLicenseId: "vep",
    source: "EMBL-EBI / Ensembl (ensembl.org)",
    version: "v116",
    estimatedSize: "~12–20 GB",
    estimatedBytes: 12_000_000_000,
  },
  clinvar: {
    purposeKey: "next.references.meta.clinvar.purpose",
    policyLicenseId: "clinvar",
    source: "NCBI / NIH (ncbi.nlm.nih.gov/clinvar)",
    version: "",
    versionKey: "next.references.meta.versionLatestNcbi",
    estimatedSize: "~403 MB",
    estimatedBytes: 403_000_000,
  },
  revel: {
    purposeKey: "next.references.meta.revel.purpose",
    policyLicenseId: "revel",
    source: "Stanford University / ANNOVAR (Ioannidis et al.)",
    version: "v1.3",
    estimatedSize: "~830 MB",
    estimatedBytes: 830_000_000,
  },
  gnomad: {
    purposeKey: "next.references.meta.gnomad.purpose",
    policyLicenseId: "gnomad",
    source: "Broad Institute / gnomAD Consortium (gnomad.broadinstitute.org)",
    version: "v2.1.1 / v4.1",
    estimatedSize: "~155 GB / ~900 GB",
    estimatedBytes: 155_000_000_000,
  },
  cadd: {
    purposeKey: "next.references.meta.cadd.purpose",
    policyLicenseId: "cadd",
    source: "University of Washington / BIH (cadd.gs.washington.edu)",
    version: "v1.7",
    estimatedSize: "~88 GB / build",
    estimatedBytes: 88_000_000_000,
  },
  gerp: {
    purposeKey: "next.references.meta.gerp.purpose",
    policyLicenseId: "gerp",
    source: "EMBL-EBI Ensembl (GRCh38) · UCSC / Sidow Lab (GRCh37)",
    version: "RS (bigWig)",
    estimatedSize: "~8–10 GB / build",
    estimatedBytes: 8_000_000_000,
  },
  phylop: {
    purposeKey: "next.references.meta.phylop.purpose",
    policyLicenseId: "phylop",
    source: "UCSC Genomics Institute · Pollard & Siepel Labs",
    version: "100-way (bigWig)",
    estimatedSize: "~10 GB / build",
    estimatedBytes: 10_000_000_000,
  },
  spliceai: {
    purposeKey: "next.references.meta.spliceai.purpose",
    policyLicenseId: "spliceai",
    noteKey: "next.references.meta.spliceai.note",
    source: "Illumina / Ensembl MANE (ftp.ensembl.org)",
    version: "v1.4 MANE",
    estimatedSize: "~29 GB",
    estimatedBytes: 29_000_000_000,
  },
  alphamissense: {
    purposeKey: "next.references.meta.alphamissense.purpose",
    policyLicenseId: "alphamissense",
    source: "Google DeepMind (github.com/google-deepmind/alphamissense)",
    version: "v1",
    estimatedSize: "~1.3 GB",
    estimatedBytes: 1_300_000_000,
  },
  pharmgkb: {
    purposeKey: "next.references.meta.pharmgkb.purpose",
    policyLicenseId: "pharmgkb",
    source: "ClinPGx / PharmGKB (clinpgx.org)",
    version: "",
    versionKey: "next.references.meta.versionLatest",
    estimatedSize: "~15 MB",
    estimatedBytes: 15_000_000,
  },
};

export type DatasetPolicyOptions = {
  release?: string;
  build?: string;
};

/** Resolve the central policy resource_licenses key for a desktop dataset and optional release/build. */
export function datasetPolicyLicenseId(id: string, options?: DatasetPolicyOptions): string {
  if (id === "gnomad") {
    if (options?.release === "4.1") return "gnomad_v4";
    if (options?.release === "2.1.1") return "gnomad_v2";
  }
  if (id === "gerp") {
    if (options?.build === "hg38") return "gerp_hg38";
    if (options?.build === "hg19") return "gerp_hg19";
  }
  return CATALOG[id]?.policyLicenseId ?? id;
}

export function datasetMetadata(id: string, options?: DatasetPolicyOptions): DatasetMetadata {
  const entry = CATALOG[id];
  if (!entry) {
    return { purpose: "", source: "", license: "", version: "", estimatedSize: "" };
  }
  const policyId = datasetPolicyLicenseId(id, options);
  return {
    purpose: message(entry.purposeKey),
    source: entry.source,
    license: resourceLicenseSummary(policyId, { locale: activeLocale() }),
    version: entry.versionKey ? message(entry.versionKey) : entry.version,
    estimatedSize: entry.estimatedSize,
    estimatedBytes: entry.estimatedBytes,
    ...(entry.noteKey ? { note: message(entry.noteKey) } : {}),
  };
}
