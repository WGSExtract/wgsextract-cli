// Maps `wgsextract --json ref status` into rows for the Reference Data table.
// Each row carries its status, version, target build,
// purpose, and either its on-disk size (when installed) or download size.
import { readdirSync, statSync } from "node:fs";
import path from "node:path";

import { formatDiskBytes, recursiveDirectoryBytes } from "./disk-usage.mjs";
import { formatProvenanceTooltip } from "./tooltip-format.mjs";

const PROVENANCE = {
    bootstrap: {
        summary: "Required core reference support files: liftover chains, exome BEDs, N-count tables, cytobands, and gene maps.",
        source: "https://github.com/WGSExtract/wgsextract-cli",
        organization: "WGS Extract (compiling Ensembl and T2T liftOver chains and vendor chip templates)",
        license: "Mixed component terms: Ensembl chains have no restrictions on use and the T2T chains are CC0; vendor templates remain subject to their original sources.",
    },
    "gene-map": {
        summary: "RefSeq gene-to-coordinate maps (GRCh37 & GRCh38) for VCF/BAM gene filtering and Genome Viewer gene search.",
        source: "https://www.ncbi.nlm.nih.gov/refseq/ (via https://genome.ucsc.edu/)",
        organization: "NCBI / UCSC Genomics Institute",
        license: "Public domain / unrestricted data use (NCBI molecular data & UCSC database terms); credit NCBI RefSeq and UCSC.",
    },
    dbsnp: {
        summary: "Common human rsIDs from NCBI dbSNP 157 (~43M variants per build), with a SQLite index for offline rsID search.",
        source: "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-1",
        organization: "National Center for Biotechnology Information (NCBI / NIH); subset built by WGS Extract",
        license: "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
    },
    "dbsnp-hg38": {
        summary: "Common human rsIDs from NCBI dbSNP 157 for GRCh38 (~44M variants), with a SQLite index for offline rsID search.",
        source: "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-1",
        organization: "National Center for Biotechnology Information (NCBI / NIH); subset built by WGS Extract",
        license: "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
    },
    "dbsnp-hg19": {
        summary: "Common human rsIDs from NCBI dbSNP 157 for GRCh37 (~43M variants), with a SQLite index for offline rsID search.",
        source: "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-1",
        organization: "National Center for Biotechnology Information (NCBI / NIH); subset built by WGS Extract",
        license: "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
    },
    "dbsnp-t2t": {
        summary: "Common human rsIDs from NCBI dbSNP 157 for T2T-CHM13 (~42M variants), with a SQLite index for offline rsID search. Converted from GRCh38 by WGS Extract; not an NCBI release.",
        source: "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-3",
        organization: "National Center for Biotechnology Information (NCBI / NIH); subset built by WGS Extract",
        license: "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
    },
    "cytobands-hg38": {
        summary: "UCSC GRCh38 chromosome banding table for the Genome Viewer ideogram.",
        source: "https://genome.ucsc.edu/",
        organization: "UCSC Genomics Institute",
        license: "Free for any purpose under UCSC download terms (data only, not Genome Browser software); credit UCSC.",
    },
    "cytobands-hg19": {
        summary: "UCSC GRCh37 chromosome banding table for the Genome Viewer ideogram.",
        source: "https://genome.ucsc.edu/",
        organization: "UCSC Genomics Institute",
        license: "Free for any purpose under UCSC download terms (data only, not Genome Browser software); credit UCSC.",
    },
    "annotation-vcf": {
        summary: "Genome-wide GRCh37 and GRCh38 SNP target files built locally from the bootstrap chip templates.",
        source: "https://github.com/WGSExtract/wgsextract-cli",
        organization: "WGS Extract",
        license: "Built locally from the Library Bootstrap chip templates; subject to the underlying template terms.",
    },
    "aadr-2m": {
        summary: "Allen Ancient DNA Resource (AADR) v66.p1 SNP marker metadata package (HO, 1240K, and 2M panels) for ancient DNA export.",
        source: "https://github.com/WGSExtract/wgsextract-cli/releases/tag/aadr-v66.p1-1",
        organization: "David Reich Lab, Harvard Medical School",
        license: "CC0 1.0 (Public Domain Dedication); free for any use, citation of AADR recommended.",
    },
    "ancestry-reference": {
        summary: "Ancestral Roots (admixture calculator) reference from HGDP + 1000 Genomes: 187,417 LD-pruned SNPs with component allele frequencies at K=7 and K=12, and a reference PCA.",
        source: "https://doi.org/10.1101/gr.278378.123",
        organization: "gnomAD v3.1 HGDP + 1KG (Broad Institute); components trained by WGS Extract",
        license: "CC0 1.0 (Public Domain Dedication); free for any use.",
    },
    "pgs-reference": {
        summary: "Polygenic Score (PGS / PRS) ancestry-adjusted percentile calibration reference (HGDP + 1000 Genomes) and pre-fetched GRCh38 PGS Catalog weight files for the 11 curated traits.",
        source: "https://www.pgscatalog.org/",
        organization: "PGS Catalog (EMBL-EBI / University of Cambridge) & gnomAD v3.1 HGDP + 1KG",
        license: "Calibration reference is CC0 1.0; individual PGS Catalog weight files carry their respective authors' licenses.",
    },
    "yleaf-tables": {
        summary: "Every built-in Yleaf Y-DNA tree — YFull YTree, FamilyTreeDNA and ISOGG — with Yleaf's prediction tables and marker positions for all builds, so Y haplogroups can be called on any or all trees.",
        source: "https://github.com/WGSExtract/wgsextract-cli/releases/tag/yleaf-data-v4.1.9",
        organization: "Yleaf (Erasmus MC), YFull YTree, YBrowse / YSEQ, FamilyTreeDNA and ISOGG",
        license: "Mixed upstream terms: YFull YTree 14.06.0 (CC-BY-4.0), YBrowse positions (CC-BY-SA); FamilyTreeDNA and ISOGG trees have no published licence (non-commercial use only).",
    },
    "haplogrep-trees": {
        summary: "Every pinned Haplogrep 3 mitochondrial tree — PhyloTree 17 Forensic Update, PhyloTree 17 and FamilyTreeDNA Mitotree — so mtDNA haplogroups can be called on any or all trees.",
        source: "https://github.com/genepi/haplogrep3",
        organization: "Institute of Genetic Epidemiology (Innsbruck), PhyloTree, and FamilyTreeDNA",
        license: "Tree-dependent upstream terms: PhyloTree modules (MIT + bundled annotation terms); FamilyTreeDNA Mitotree (CC-BY-NC-ND-4.0, non-commercial use only).",
    },
    ybrowse: {
        summary: "Sites-only GRCh38 Y-chromosome SNP names and haplogroup marker annotations (updated daily upstream).",
        source: "https://ybrowse.org/",
        organization: "Thomas Krahn / YSEQ",
        license: "CC BY-SA (Thomas Krahn, YSEQ); attribution required, share-alike if adapted or redistributed.",
    },
    vep: {
        summary: "Local Ensembl VEP / vep-rs transcript cache for offline variant consequence annotation.",
        source: "https://www.ensembl.org/info/docs/tools/vep/",
        organization: "EMBL-EBI / Ensembl",
        license: "Open data without restriction under Ensembl's data disclaimer (VEP software is Apache-2.0); credit Ensembl.",
    },
    spliceai: {
        summary: "Precomputed SpliceAI splicing impact scores for GRCh38 MANE Select SNVs.",
        source: "https://github.com/Illumina/SpliceAI",
        organization: "Illumina, Inc.",
        license: "CC BY-NC (academic, personal, and non-profit use only); commercial use requires an Illumina license.",
    },
    alphamissense: {
        summary: "AlphaMissense missense variant pathogenicity scores for GRCh37 and GRCh38 (not validated for clinical use).",
        source: "https://github.com/google-deepmind/alphamissense",
        organization: "Google DeepMind",
        license: "CC BY 4.0 (relicensed from CC BY-NC-SA 4.0 in Mar 2024); free to use with attribution to DeepMind / Cheng et al.",
    },
    pharmgkb: {
        summary: "Clinical pharmacogenomic variant-drug annotations.",
        source: "https://www.clinpgx.org/ (formerly https://www.pharmgkb.org/)",
        organization: "ClinPGx / PharmGKB (Stanford University / NIH)",
        license: "CC BY-SA 4.0 with research/no-sale restrictions (no commercial resale without permission); attribution required.",
    },
    clinvar: {
        summary: "ClinVar clinical significance and disease assertions (GRCh37 & GRCh38).",
        source: "https://www.ncbi.nlm.nih.gov/clinvar/",
        organization: "National Center for Biotechnology Information (NCBI / NIH)",
        license: "Public domain / no restrictions on use or distribution; credit NCBI ClinVar.",
    },
    revel: {
        summary: "REVEL v1.3 ensemble missense pathogenicity scores (GRCh37 & GRCh38).",
        source: "https://sites.google.com/site/revelgenomics/",
        organization: "Stanford University (Ioannidis et al.)",
        license: "Free for non-commercial / academic use; commercial users must contact the authors for a license.",
    },
    gnomad: {
        summary: "gnomAD population allele frequencies (v2.1.1 / v4.1) and Genome Viewer track.",
        source: "https://gnomad.broadinstitute.org/",
        organization: "Broad Institute of MIT and Harvard (gnomAD Consortium)",
        license: "CC0 (primary allele frequency data); acknowledge gnomAD and do not attempt to reidentify participants.",
    },
    cadd: {
        summary: "CADD v1.7 whole-genome deleteriousness scores for SNVs and indels (GRCh37 & GRCh38).",
        source: "https://cadd.gs.washington.edu/",
        organization: "University of Washington / Berlin Institute of Health (BIH)",
        license: "Free for non-commercial / academic use; commercial use requires a license from the University of Washington.",
    },
    gerp: {
        summary: "GERP++ evolutionary conservation Rejected Substitution (RS) scores (bigWig).",
        source: "https://www.ensembl.org/ (GRCh38) & https://genome.ucsc.edu/ (GRCh37)",
        organization: "EMBL-EBI Ensembl Compara (GRCh38) / Stanford Sidow Lab via UCSC (GRCh37)",
        license: "GRCh38: open Ensembl data with attribution; GRCh37: academic/research track via UCSC (check original terms for commercial use).",
    },
    phylop: {
        summary: "PhyloP 100-way vertebrate evolutionary conservation scores (bigWig).",
        source: "https://genome.ucsc.edu/",
        organization: "UCSC Genomics Institute / Cornell Siepel Lab & Gladstone Pollard Lab",
        license: "Free for public use under UCSC download terms; credit UCSC, Pollard, and Siepel.",
    },
};

function referenceDataTooltip(id, fallbackSummary) {
    const meta = PROVENANCE[id];
    if (!meta) {
        return formatProvenanceTooltip({ summary: fallbackSummary });
    }
    return formatProvenanceTooltip(meta);
}

/** Build the Reference Data table rows from `wgsextract --json ref status`. */
export async function items(document) {
    const details = document?.details;
    if (!details || typeof details !== "object" || typeof details.referenceLibrary?.path !== "string") {
        throw new Error("wgsextract ref status returned no reference library details.");
    }
    const refRoot = details.referenceLibrary.path;
    const annotations = details.annotations ?? {};
    const vep = details.vepCache ?? {};
    const dbsnp = details.dbsnp ?? {};
    const vepVersions = Array.isArray(vep.versions) ? vep.versions : [];
    const bootstrap = details.bootstrap ?? {};
    const installedVersion = bootstrap.installedVersion ? `v${bootstrap.installedVersion}` : "";
    const availableVersion = bootstrap.availableVersion ? `v${bootstrap.availableVersion}` : "";
    const bootstrapVersion = bootstrap.installed && availableVersion && installedVersion !== availableVersion
        ? `${installedVersion || "—"} / ${availableVersion}`
        : installedVersion || availableVersion || "—";

    const rows = [
        row({
            id: "bootstrap",
            name: "Library Bootstrap",
            installed: Boolean(bootstrap.installed),
            updateAvailable: bootstrap.updateAvailable === true,
            version: bootstrapVersion,
            build: "All",
            usedFor: "Liftover chains, exome BEDs, N-counts, cytobands, gene maps",
            downloadSize: Number.isFinite(bootstrap.downloadBytes) && bootstrap.downloadBytes > 0
                ? `${(bootstrap.downloadBytes / (1024 ** 2)).toFixed(1)} MiB`
                : "—",
            tooltip: "Required core reference support files: liftover chains, exome BEDs, N-count tables, cytobands, and gene maps.",
        }),
        row({
            id: "dbsnp",
            name: "dbSNP Common rsIDs",
            installed: Boolean(dbsnp.hg38?.installed || dbsnp.hg19?.installed || dbsnp.t2t?.installed),
            updateAvailable: Boolean(
                (dbsnp.hg38?.installed && dbsnp.hg38?.updateAvailable === true)
                || (dbsnp.hg19?.installed && dbsnp.hg19?.updateAvailable === true)
                || (dbsnp.t2t?.installed && dbsnp.t2t?.updateAvailable === true),
            ),
            tags: [{ id: "viewer", title: "Viewer", style: "secondary" }],
            version: dbsnp.hg38?.updateAvailable === true && dbsnp.hg38?.installedRelease
                ? `${dbsnp.hg38.installedRelease} / ${dbsnp.hg38.availableRelease || "b157"}`
                : dbsnp.hg38?.installedRelease
                    ? `${dbsnp.hg38.installedRelease} (~43M SNPs)`
                    : "b157 (~43M SNPs)",
            build: "37 / 38 / T2T",
            usedFor: "IGV dbSNP track & offline rsID search",
            downloadSize: "~450 MB / build",
            installedBytes: sumPaths([
                dbsnp.hg38?.vcf, dbsnp.hg38?.vcf ? `${dbsnp.hg38.vcf}.tbi` : "", dbsnp.hg38?.rsidIndex,
                dbsnp.hg19?.vcf, dbsnp.hg19?.vcf ? `${dbsnp.hg19.vcf}.tbi` : "", dbsnp.hg19?.rsidIndex,
                dbsnp.t2t?.vcf, dbsnp.t2t?.vcf ? `${dbsnp.t2t.vcf}.tbi` : "", dbsnp.t2t?.rsidIndex,
            ]),
            extraValues: {
                status_hg38: dbsnp.hg38?.installed ? (dbsnp.hg38?.updateAvailable === true ? "update-available" : "installed") : "missing",
                status_hg19: dbsnp.hg19?.installed ? (dbsnp.hg19?.updateAvailable === true ? "update-available" : "installed") : "missing",
                status_t2t: dbsnp.t2t?.installed ? (dbsnp.t2t?.updateAvailable === true ? "update-available" : "installed") : "missing",
                size_hg38: dbsnp.hg38?.installed
                    ? (formatDiskBytes(sumPaths([dbsnp.hg38?.vcf, dbsnp.hg38?.vcf ? `${dbsnp.hg38.vcf}.tbi` : "", dbsnp.hg38?.rsidIndex])) || "~450 MB")
                    : "~450 MB",
                size_hg19: dbsnp.hg19?.installed
                    ? (formatDiskBytes(sumPaths([dbsnp.hg19?.vcf, dbsnp.hg19?.vcf ? `${dbsnp.hg19.vcf}.tbi` : "", dbsnp.hg19?.rsidIndex])) || "~450 MB")
                    : "~450 MB",
                size_t2t: dbsnp.t2t?.installed
                    ? (formatDiskBytes(sumPaths([dbsnp.t2t?.vcf, dbsnp.t2t?.vcf ? `${dbsnp.t2t.vcf}.tbi` : "", dbsnp.t2t?.rsidIndex])) || "~450 MB")
                    : "~450 MB",
            },
            tooltip: "NCBI dbSNP b157 common human SNPs (~43M rsIDs per build) plus offline SQLite lookup index for the Genome Viewer.",
        }),
        row({
            id: "annotation-vcf",
            name: "Microarray Templates & Targets",
            installed: Boolean(details.annotationVcf?.installed) && (details.aadr === undefined || Boolean(details.aadr?.installed)),
            updateAvailable: details.annotationVcf?.updateAvailable === true || details.aadr?.updateAvailable === true,
            version: "Chip templates, targets & AADR v66.p1",
            build: "37 / 38 / T2T",
            usedFor: "Microarray RAW export, AADR (HO/1240K/2M), & VCF annotation (pre-installed; removable)",
            downloadSize: "~315 MB",
            installedBytes: (refRoot ? recursiveDirectoryBytes(path.join(refRoot, "microarray")) : 0) + sumPaths(
                Array.isArray(details.aadr?.files) && details.aadr.files.length > 0
                    ? details.aadr.files
                    : [details.aadr?.file],
            ),
            tooltip: "Vendor microarray chip templates, genome-wide SNP targets, and AADR ancient DNA panels (HO, 1240K, 2M); pre-installed with bootstrap and removable to save ~570 MB.",
        }),
        row({
            id: "ancestry-reference",
            name: "Ancestral Roots Reference (HGDP + 1KG)",
            installed: Boolean(details.ancestry?.installed),
            updateAvailable: details.ancestry?.updateAvailable === true,
            version: packVersion(details.ancestry, "v1 (K=7, K=12)"),
            build: "37 / 38 / T2T",
            usedFor: "Ancestral Roots & polygenic score percentiles",
            downloadSize: "~16 MB",
            installedBytes: sumPaths([details.ancestry?.file]),
            tooltip: "Hash-pinned HGDP + 1000 Genomes reference that Ancestral Roots, an admixture calculator (ancestry admixture), needs.",
        }),
        row({
            id: "pgs-reference",
            name: "Polygenic Score Reference & Curated Traits",
            installed: Boolean(details.pgs?.installed),
            version: "v2 (11 curated traits)",
            build: "38",
            usedFor: "Polygenic scores (PGS / PRS) & ancestry-adjusted percentiles",
            downloadSize: "~50 MB",
            installedBytes: details.pgs?.file ? recursiveDirectoryBytes(details.pgs.file) : 0,
            tooltip: "HGDP + 1000 Genomes percentile calibration reference and pre-fetched GRCh38 PGS Catalog weights for the 11 curated traits.",
        }),
        row({
            id: "yleaf-tables",
            name: "Yleaf Y-DNA Trees",
            installed: Boolean(details.yleaf?.installed),
            updateAvailable: details.yleaf?.updateAvailable === true,
            version: packVersion(details.yleaf, "YFull 14.06, FTDNA, ISOGG"),
            build: "37 / 38 / T2T",
            usedFor: "Y-DNA haplogroups (all trees)",
            downloadSize: "~170 MB",
            installedBytes: directoryBytes(details.yleaf?.file),
            tooltip: "Every built-in Yleaf Y-DNA tree (YFull, FamilyTreeDNA, ISOGG) with its prediction and marker tables for all builds.",
        }),
        row({
            id: "haplogrep-trees",
            name: "Haplogrep Mito Trees",
            installed: Boolean(details.haplogrep?.installed),
            updateAvailable: details.haplogrep?.updateAvailable === true,
            version: packVersion(details.haplogrep, "PhyloTree 17 FU, PhyloTree 17, FTDNA Mitotree"),
            build: "mtDNA",
            usedFor: "mtDNA haplogroups (all trees)",
            downloadSize: "~25 MB",
            installedBytes: directoryBytes(details.haplogrep?.file),
            tooltip: "Every pinned Haplogrep 3 mitochondrial tree (PhyloTree 17 Forensic Update, PhyloTree 17, FamilyTreeDNA Mitotree).",
        }),
        row({
            id: "ybrowse",
            name: "yBrowse Y-SNPs",
            installed: Boolean(details.ybrowse?.installed),
            updateAvailable: details.ybrowse?.updateAvailable === true,
            version: packVersion(details.ybrowse, "GRCh38 snapshot"),
            build: "38",
            usedFor: "Y-chromosome SNP names & extraction",
            downloadSize: "~25 MB",
            installedBytes: directoryBytes(details.ybrowse?.file),
            tooltip: "Verified sites-only GRCh38 yBrowse Y-SNP reference snapshot.",
        }),
        row({
            id: "vep",
            name: "VEP Cache",
            installed: vepVersions.length > 0,
            version: vepVersions.length > 0 ? vepVersions.join(", ") : "v116",
            build: "37 / 38",
            usedFor: "Variant effect prediction (VEP)",
            downloadSize: "~12–20 GB",
            installedBytes: 0,
            tooltip: "Local Ensembl VEP / vep-rs transcript cache for offline variant consequence annotation.",
        }),
        row({
            id: "spliceai",
            name: "SpliceAI Scores",
            installed: Boolean(details.spliceai?.installed),
            updateAvailable: details.spliceai?.updateAvailable === true,
            version: packVersion(details.spliceai, "v1.4 MANE"),
            build: "38",
            usedFor: "Splicing impact annotation",
            downloadSize: "~1.4 GB",
            installedBytes: sumWithIndex(details.spliceai?.file),
            tooltip: "Precomputed SpliceAI scores for GRCh38 MANE Select SNVs (academic/non-profit terms).",
        }),
        row({
            id: "alphamissense",
            name: "AlphaMissense Scores",
            installed: Boolean(details.alphamissense?.installed),
            updateAvailable: details.alphamissense?.updateAvailable === true,
            version: packVersion(details.alphamissense, "v1"),
            build: "37 / 38",
            usedFor: "Missense pathogenicity scores",
            downloadSize: "~1.2 GB",
            installedBytes: sumWithIndex(details.alphamissense?.file),
            tooltip: "AlphaMissense missense variant pathogenicity scores for GRCh37 and GRCh38.",
        }),
        row({
            id: "pharmgkb",
            name: "PharmGKB Annotations",
            installed: Boolean(details.pharmgkb?.installed),
            updateAvailable: details.pharmgkb?.updateAvailable === true,
            version: packVersion(details.pharmgkb, "Latest"),
            build: "38",
            usedFor: "Pharmacogenomic variant annotation",
            downloadSize: "~15 MB",
            installedBytes: sumWithIndex(details.pharmgkb?.file),
            tooltip: "PharmGKB clinical pharmacogenomic annotations.",
        }),
        // Advanced annotation resources
        annotationRow("clinvar", "ClinVar", annotations.clinvar, "Latest (NCBI)", "37 / 38", "Clinical significance & IGV track", "~200 MB"),
        annotationRow("revel", "REVEL", annotations.revel, "v1.3", "37 / 38", "Missense pathogenicity scores", "~2.5 GB"),
        annotationRow("gnomad", "gnomAD", annotations.gnomad, "v2.1.1 / v4.1", "37 / 38", "Population allele frequencies & IGV track", "~155 GB / ~900 GB", details.gnomadReleases),
        annotationRow("cadd", "CADD", annotations.cadd, "v1.7", "37 / 38", "Whole-genome deleteriousness scores", "~85 GB / build"),
        annotationRow("gerp", "GERP++", annotations.gerp, "RS (bigWig)", "37 / 38", "Evolutionary conservation & IGV track", "~10 GB / build"),
        annotationRow("phylop", "PhyloP", annotations.phylop, "100-way (bigWig)", "37 / 38", "Evolutionary conservation & IGV track", "~10 GB / build"),
    ];
    rows.sort((a, b) => Number(a.status === "missing") - Number(b.status === "missing")
        || a.title.localeCompare(b.title, "en", { sensitivity: "base" }));
    const genomesRoot = typeof details.referenceGenomeLibrary?.path === "string" && details.referenceGenomeLibrary.path.trim()
        ? details.referenceGenomeLibrary.path
        : path.join(refRoot, "genomes");
    const storageBytes = await recursiveDirectoryBytes(refRoot, {
        excludePaths: [genomesRoot, path.join(refRoot, "jartools")],
    });
    const facts = [{ label: "Storage used", value: formatDiskBytes(storageBytes, { showZero: true }) }];
    return { items: rows, facts, displayPaths: { ref_path: refRoot } };
}

function packVersion(entry, fallback) {
    if (entry?.updateAvailable === true && entry.installedVersion && entry.availableVersion) {
        return `${entry.installedVersion} / ${entry.availableVersion}`;
    }
    return fallback;
}

function annotationRow(id, name, buildsMap, version, build, usedFor, downloadSize, gnomadReleases) {
    const entries = Object.values(buildsMap ?? {});
    const installed = entries.some((entry) => entry?.installed);
    const updateAvailable = entries.some((entry) => entry?.installed && entry?.updateAvailable === true);
    const bytes = entries.reduce((sum, entry) => sum + sumWithIndex(entry?.file), 0);
    const extraValues = {};
    if (id === "cadd" || id === "gerp" || id === "phylop") {
        for (const b of ["hg38", "hg19"]) {
            const entry = buildsMap?.[b];
            const bInstalled = Boolean(entry?.installed);
            extraValues[`status_${b}`] = bInstalled ? "installed" : "missing";
            const bBytes = bInstalled ? sumWithIndex(entry?.file) : 0;
            extraValues[`size_${b}`] = bInstalled ? (formatDiskBytes(bBytes) || downloadSize) : downloadSize;
        }
    }
    if (id === "gnomad") {
        extraValues["size_2.1.1"] = "~155 GB";
        extraValues["size_4.1"] = "~900 GB";
        const relInstalled = (rel) => ["hg38", "hg19"].some((b) => Boolean(gnomadReleases?.[rel]?.[b]?.installed));
        const r211 = relInstalled("2.1.1") || (!relInstalled("4.1") && installed);
        const r41 = relInstalled("4.1");
        extraValues["status_2.1.1"] = r211 ? "installed" : "missing";
        extraValues["status_4.1"] = r41 ? "installed" : "missing";
    }
    return row({
        id,
        name,
        installed,
        updateAvailable,
        version,
        build,
        usedFor,
        downloadSize,
        installedBytes: bytes,
        extraValues,
        tooltip: referenceDataTooltip(id, `${name} (${version}) — ${usedFor}.`),
        advancedOnly: true,
    });
}

function dbsnpRow(entry, build, name, shortBuild, count, downloadSize) {
    const updateAvailable = entry?.updateAvailable === true;
    const availableRelease = entry?.availableRelease || "157";
    return row({
        id: `dbsnp-${build}`,
        name: `dbSNP Common rsIDs (${name})`,
        installed: Boolean(entry?.installed),
        updateAvailable,
        tags: [{ id: "viewer", title: "Viewer", style: "secondary" }],
        version: updateAvailable && entry.installedRelease ? `${entry.installedRelease} / ${availableRelease}` : `${availableRelease} (${count} variants)`,
        build: shortBuild,
        usedFor: `IGV dbSNP track & offline rsID search (${name})`,
        downloadSize,
        installedBytes: sumPaths([entry?.vcf, entry?.vcf ? `${entry.vcf}.tbi` : "", entry?.rsidIndex]),
    });
}

function row({ id, name, installed, updateAvailable = false, tags = [], version, build, usedFor, downloadSize, installedBytes = 0, tooltip = "", advancedOnly = false, extraValues = {} }) {
    const diskSize = installed ? formatDiskBytes(installedBytes) : "";
    return {
        id,
        title: name,
        status: installed ? (updateAvailable ? "update-available" : "installed") : "missing",
        tags,
        tooltip: referenceDataTooltip(id, tooltip),
        values: {
            name,
            version,
            build,
            usedFor,
            size: diskSize || downloadSize,
            ...extraValues,
        },
        ...(advancedOnly ? { advancedOnly: true } : {}),
    };
}

function cytobandFile(refRoot, build) {
    for (const sub of ["downloads", "ref"]) {
        const candidate = path.join(refRoot, sub, `cytobands_${build}.tsv`);
        if (fileBytes(candidate) > 0) return candidate;
    }
    return "";
}

function fileBytes(filePath) {
    if (!filePath || typeof filePath !== "string") return 0;
    try {
        const info = statSync(filePath);
        return info.isFile() ? info.size : 0;
    } catch {
        return 0;
    }
}

function sumPaths(paths) {
    let total = 0;
    for (const item of paths) total += fileBytes(item);
    return total;
}

function sumWithIndex(filePath) {
    if (!filePath) return 0;
    return fileBytes(filePath) + fileBytes(`${filePath}.tbi`) + fileBytes(`${filePath}.csi`);
}

function findNamedBytes(refRoot, names) {
    let total = 0;
    for (const name of names) {
        for (const sub of ["downloads", "ref", "microarray", "."]) {
            const bytes = fileBytes(path.join(refRoot, sub, name));
            if (bytes > 0) {
                total += bytes;
                break;
            }
        }
    }
    return total;
}

function directoryBytes(dirPath) {
    if (!dirPath || typeof dirPath !== "string") return 0;
    try {
        const info = statSync(dirPath);
        if (info.isFile()) return info.size;
        if (!info.isDirectory()) return 0;
        let total = 0;
        for (const entry of readdirSync(dirPath, { withFileTypes: true })) {
            const child = path.join(dirPath, entry.name);
            if (entry.isFile()) total += fileBytes(child);
        }
        return total;
    } catch {
        return 0;
    }
}
