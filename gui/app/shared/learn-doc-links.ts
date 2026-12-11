// Exact public destinations opened by Next on request.
export const PROJECT_REPOSITORY_URL = "https://github.com/WGSExtract/wgsextract-cli";
export const HIRISPLEX_CALCULATOR_URL = "https://hirisplex.erasmusmc.nl/";

const allowed = new Set([
    PROJECT_REPOSITORY_URL,
    HIRISPLEX_CALCULATOR_URL,
    "https://github.com/marbl/CHM13",
    "https://gnomad.broadinstitute.org/",
    "https://h600.org/wiki/Dante+Labs",
    "https://h600.org/wiki/Full+Genomes",
    "https://h600.org/wiki/Genome+Build",
    "https://h600.org/wiki/HomePage",
    "https://h600.org/wiki/Microarray+Test+Companies",
    "https://h600.org/wiki/Nebula+Genomics",
    "https://h600.org/wiki/Sequencing+File+Formats",
    "https://h600.org/wiki/WGS+Extract",
    "https://h600.org/wiki/Waves",
    "https://isogg.org/wiki/Haplogroup",
    "https://samtools.github.io/hts-specs/CRAMv3.pdf",
    "https://samtools.github.io/hts-specs/VCFv4.5.pdf",
    "https://wgse.bio/wgsextract-cli/app/docs/advanced-analysis.html",
    "https://wgse.bio/wgsextract-cli/app/docs/genome-viewer.html",
    "https://wgse.bio/wgsextract-cli/app/docs/genome-viewer.html#add-panels-regions-or-coverage",
    "https://wgse.bio/wgsextract-cli/app/docs/privacy.html",
    "https://wgse.bio/wgsextract-cli/app/docs/reference-data.html",
    "https://wgse.bio/wgsextract-cli/docs/ancestry.html",
    "https://wgse.bio/wgsextract-cli/docs/fastq-archive.html",
    "https://wgse.bio/wgsextract-cli/docs/personal-report.html",
    "https://wgse.bio/wgsextract-cli/docs/variant-confidence.html",
    "https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#clinvar-review-evidence-is-not-sequencing-confidence",
    "https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#inspect-the-reads",
    "https://wgse.bio/wgsextract-cli/docs/variant-table.html",
    "https://wgse.bio/wgsextract-cli/docs/variants.html",
    "https://wgse.bio/wgsextract-cli/docs/variants.html#one-gene",
    "https://wgsextract.github.io/wgsextract-cli/installation.html",
    "https://wiki.h600.org/STR+Extraction+from+BAM+files",
    "https://wiki.h600.org/WGS+Test+Companies",
    "https://www.ensembl.org/info/docs/tools/vep/index.html",
    "https://www.h600.org/wiki/Characterizing+an+FTDNA+BigY+file",
    "https://www.ncbi.nlm.nih.gov/clinvar/",
    "https://www.ncbi.nlm.nih.gov/grc/human",
    "https://www.yfull.com/faq/",
]);

export function learnDocUrl(value: unknown): URL | undefined {
    return typeof value === "string" && allowed.has(value) ? new URL(value) : undefined;
}
