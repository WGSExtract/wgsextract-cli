import { message } from "../locale.ts";

export type DatasetMetadata = {
  purpose: string;
  source: string;
  license: string;
  version: string;
  estimatedSize: string;
  note?: string;
};

type StaticMeta = {
  purposeKey: string;
  licenseKey: string;
  noteKey?: string;
  source: string;
  version: string;
  estimatedSize: string;
};

const CATALOG: Record<string, StaticMeta> = {
  bootstrap: {
    purposeKey: "next.references.meta.bootstrap.purpose",
    licenseKey: "next.references.meta.bootstrap.license",
    source: "WGS Extract (github.com/WGSExtract/wgsextract-cli)",
    version: "",
    estimatedSize: "~193 MB",
  },
  "gene-map": {
    purposeKey: "next.references.meta.geneMap.purpose",
    licenseKey: "next.references.meta.geneMap.license",
    source: "NCBI RefSeq / UCSC (genome.ucsc.edu)",
    version: "RefSeq",
    estimatedSize: "~2 MB",
  },
  dbsnp: {
    purposeKey: "next.references.meta.dbsnp.purpose",
    licenseKey: "next.references.meta.dbsnp.license",
    source: "NCBI / NIH (ncbi.nlm.nih.gov/snp)",
    version: "b151 (~37M SNPs)",
    estimatedSize: "~1.5 GB",
  },
  cytobands: {
    purposeKey: "next.references.meta.cytobands.purpose",
    licenseKey: "next.references.meta.cytobands.license",
    source: "UCSC Genomics Institute (genome.ucsc.edu)",
    version: "UCSC",
    estimatedSize: "~40 KB",
  },
  "microarray-targets": {
    purposeKey: "next.references.meta.microarray.purpose",
    licenseKey: "next.references.meta.microarray.license",
    source: "WGS Extract · UCSC liftOver",
    version: "Chip targets",
    estimatedSize: "~25 MB",
  },
  aadr: {
    purposeKey: "next.references.meta.aadr.purpose",
    licenseKey: "next.references.meta.aadr.license",
    source: "David Reich Lab, Harvard Dataverse",
    version: "v66.p1 (2M SNPs)",
    estimatedSize: "~105 MB",
  },
  ancestry: {
    purposeKey: "next.references.meta.ancestry.purpose",
    licenseKey: "next.references.meta.ancestry.license",
    source: "gnomAD v3.1 HGDP + 1KG (Broad Institute)",
    version: "v1 (K=7, K=12)",
    estimatedSize: "~16 MB",
  },
  ybrowse: {
    purposeKey: "next.references.meta.ybrowse.purpose",
    licenseKey: "next.references.meta.ybrowse.license",
    source: "Thomas Krahn / YSEQ (ybrowse.org)",
    version: "GRCh38 snapshot",
    estimatedSize: "~25 MB",
  },
  vep: {
    purposeKey: "next.references.meta.vep.purpose",
    licenseKey: "next.references.meta.vep.license",
    source: "EMBL-EBI / Ensembl (ensembl.org)",
    version: "v116",
    estimatedSize: "~12–20 GB",
  },
  clinvar: {
    purposeKey: "next.references.meta.clinvar.purpose",
    licenseKey: "next.references.meta.clinvar.license",
    source: "NCBI / NIH (ncbi.nlm.nih.gov/clinvar)",
    version: "Latest (NCBI)",
    estimatedSize: "~403 MB",
  },
  revel: {
    purposeKey: "next.references.meta.revel.purpose",
    licenseKey: "next.references.meta.revel.license",
    source: "Stanford University / ANNOVAR (Ioannidis et al.)",
    version: "v1.3",
    estimatedSize: "~830 MB",
  },
  gnomad: {
    purposeKey: "next.references.meta.gnomad.purpose",
    licenseKey: "next.references.meta.gnomad.license",
    source: "Broad Institute / gnomAD Consortium (gnomad.broadinstitute.org)",
    version: "v2.1.1 / v4.1",
    estimatedSize: "~155 GB / ~900 GB",
  },
  cadd: {
    purposeKey: "next.references.meta.cadd.purpose",
    licenseKey: "next.references.meta.cadd.license",
    source: "University of Washington / BIH (cadd.gs.washington.edu)",
    version: "v1.7",
    estimatedSize: "~88 GB / build",
  },
  gerp: {
    purposeKey: "next.references.meta.gerp.purpose",
    licenseKey: "next.references.meta.gerp.license",
    source: "EMBL-EBI Ensembl (GRCh38) · UCSC / Sidow Lab (GRCh37)",
    version: "RS (bigWig)",
    estimatedSize: "~8–10 GB / build",
  },
  phylop: {
    purposeKey: "next.references.meta.phylop.purpose",
    licenseKey: "next.references.meta.phylop.license",
    source: "UCSC Genomics Institute · Pollard & Siepel Labs",
    version: "100-way (bigWig)",
    estimatedSize: "~10 GB / build",
  },
  spliceai: {
    purposeKey: "next.references.meta.spliceai.purpose",
    licenseKey: "next.references.meta.spliceai.license",
    noteKey: "next.references.meta.spliceai.note",
    source: "Illumina / Ensembl MANE (ftp.ensembl.org)",
    version: "v1.4 MANE",
    estimatedSize: "~29 GB",
  },
  alphamissense: {
    purposeKey: "next.references.meta.alphamissense.purpose",
    licenseKey: "next.references.meta.alphamissense.license",
    source: "Google DeepMind (github.com/google-deepmind/alphamissense)",
    version: "v1",
    estimatedSize: "~1.3 GB",
  },
  pharmgkb: {
    purposeKey: "next.references.meta.pharmgkb.purpose",
    licenseKey: "next.references.meta.pharmgkb.license",
    source: "ClinPGx / PharmGKB (clinpgx.org)",
    version: "Latest",
    estimatedSize: "~15 MB",
  },
};

export function datasetMetadata(id: string): DatasetMetadata {
  const entry = CATALOG[id];
  if (!entry) {
    return { purpose: "", source: "", license: "", version: "", estimatedSize: "" };
  }
  return {
    purpose: message(entry.purposeKey),
    source: entry.source,
    license: message(entry.licenseKey),
    version: entry.version,
    estimatedSize: entry.estimatedSize,
    ...(entry.noteKey ? { note: message(entry.noteKey) } : {}),
  };
}
