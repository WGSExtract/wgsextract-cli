// Maps `wgsextract --json library list | show | scan` to the My Genomes page's
// tables. The CLI owns the library: which files belong to whom, what each is,
// and what is proposed when folders are scanned. Only how the app shows it is
// here.
//
// Rows are returned whole (`rows`), so their values carry what the page's row
// actions use but the table doesn't show: an entry's default files, which
// Select copies into the input fields of every page.

const SINGLETS = "Microarray Singlets";
const ROLE_LABELS = {
    fastq: "FASTQ",
    alignment: "BAM/CRAM",
    vcf: "VCF",
    microarray: "RAW",
    fasta: "FASTA",
    other: "",
};

/** The kinds of file an entry holds, as the small text under its sample ID: "FASTQ · BAM/CRAM · VCF". */
function fileTypes(roles) {
    return Object.entries(ROLE_LABELS)
        .filter(([role, label]) => label && roles[role])
        .map(([, label]) => label)
        .join(" · ");
}

/** A byte count as people read it: 1.2 GB, 640 MB. */
export function formatSize(bytes) {
    let value = Number(bytes) || 0;
    for (const unit of ["B", "KB", "MB", "GB"]) {
        if (value < 1000) {
            return unit === "B" ? `${value.toFixed(0)} ${unit}` : `${value.toFixed(1)} ${unit}`;
        }
        value /= 1000;
    }
    return `${value.toFixed(1)} TB`;
}

// A build as its major build: the assembly whose chromosome lengths it shares, as Reference Data's Build column
// shows it. hg19 (the Yoruba mitochondrion) is a 37 model, not a build of its own. The T2T builds are T1, T2
// and T3, their full names in the label's tooltip.
const MAJOR_BUILDS = [
    { label: "T3", name: "T2T-PR1", match: /^(t2t[ -]?)?pr1$|^thg1243v3$|^hg01243v3$/ },
    { label: "T2", name: "T2T-HG002", match: /^(t2t[ -]?)?hg002|^thgv\d+|^thgyseqp$/ },
    { label: "T1", name: "T2T-CHM13 (aka T2T-HS1)", match: /^t2t|^chm13|^hs1$|^hppv\d+/ },
    { label: "36", name: "NCBI36", match: /^36$|^ncbi36|^hg18|^b36$|^build\s*36$/ },
    { label: "37", name: "GRCh37", match: /^37$|^grch37|^hg19|^hg37|^hs37/ },
    { label: "38", name: "GRCh38", match: /^38$|^grch38|^hg38|^hs38/ },
];

/** A build's major build label and full name; an unknown build is shown as given. */
export function majorBuild(build) {
    const value = String(build ?? "").trim();
    const found = MAJOR_BUILDS.find((major) => major.match.test(value.toLowerCase()));
    return found ? { label: found.label, name: found.name } : { label: value, name: "" };
}

/**
 * Mean read depth as measured by `info`: 31.5x; empty when not measured. An exome (WES) alignment shows its
 * depth over the exome regions, 120x WES, as its genome-wide depth is low by design.
 */
function depth(value, sequencingType, wesDepth) {
    if (sequencingType === "WES" && wesDepth !== undefined && wesDepth !== null && wesDepth !== "") {
        return `${wesDepth}x WES`;
    }
    return value === undefined || value === null || value === "" ? "" : `${value}x`;
}

function details(document, command) {
    const found = document?.details;
    if (!found || typeof found !== "object") {
        throw new Error(document?.error?.message ?? `wgsextract library ${command} printed no details.`);
    }
    return found;
}

function fileName(path) {
    return String(path ?? "").split(/[\\/]/).pop() ?? "";
}

// Other files a lab or WGS Extract leaves beside the data: stats tables, charts, web pages, PDFs.
// (The CLI has already looked into each .txt, .csv and .zip and found it is not microarray raw data.)
const REPORT = /\.(txt|csv|tsv|jpe?g|png|gif|svg|html?|pdf|zip)$/;

/**
 * A file's kind in the files table: an alignment says which it is (BAM, CRAM or SAM), to keep the column
 * narrow, and a report, chart or page beside the data is a Report.
 */
function fileKind(file) {
    if (file.role === "other") {
        if (file.online_only) return "";
        return REPORT.test(fileName(file.path).toLowerCase()) ? "Report" : "";
    }
    if (file.role !== "alignment") {
        return ROLE_LABELS[file.role] ?? "";
    }
    const name = fileName(file.path).toLowerCase();
    return /\.cram(\.|$)/.test(name) ? "CRAM" : /\.sam(\.|$)/.test(name) ? "SAM" : "BAM";
}

function tag(id, title, style = "secondary") {
    return { id, title, style };
}

/** `library list`: a row per entry, then one for the Microarray Singlets. */
export function entries(document) {
    const library = details(document, "list");
    const rows = (library.entries ?? []).map((entry) => {
        const roles = entry.roles ?? {};
        const primary = entry.primary ?? {};
        return {
            id: entry.id,
            title: entry.name || entry.id,
            tooltip: entry.folder,
            tags: entry.missing ? [tag("missing", "Missing files", "warning")] : [],
            values: {
                kind: "genome",
                sample_id: entry.sample_id ?? "",
                sex: entry.sex ?? "",
                first_tested: entry.first_tested ?? "",
                build: majorBuild(entry.build).label,
                build_name: majorBuild(entry.build).name,
                depth: depth(entry.depth, entry.sequencing_type, entry.wes_depth),
                files: String(entry.files ?? 0),
                size: formatSize(entry.size),
                file_types: fileTypes(roles),
                outputs: String(entry.outputs ?? 0),
                folder: entry.folder ?? "",
                bam_path: primary.alignment ?? "",
                vcf_path: primary.vcf ?? "",
                fastq_r1: primary.fastq_r1 ?? "",
                fastq_r2: primary.fastq_r2 ?? "",
                chip_file: entry.microarray ?? "",
                cfasta_info_file: primary.fasta_cfasta ?? "",
            },
        };
    });
    const singlets = library.singlets;
    if (singlets && singlets.testers) {
        rows.push({
            id: singlets.id ?? SINGLETS,
            title: singlets.id ?? SINGLETS,
            tags: [tag("singlets", "Microarray singlets")],
            values: {
                kind: "singlets",
                testers: String(singlets.testers),
                files: String(singlets.files ?? 0),
                size: formatSize(singlets.size),
                file_types: fileTypes({ microarray: true }),
            },
        });
    }
    return { rows };
}

/**
 * `library show`: a row per file, lab originals first. For the Microarray
 * Singlets, each row names its tester's entry, which Select picks.
 */
const SUBTYPE_KIND_LABELS = {
    vcf_snp: "SNP VCF",
    vcf_indel: "InDel VCF",
    vcf_cnv: "CNV VCF",
    vcf_sv: "SV VCF",
    vcf_gvcf: "gVCF",
    vcf_chry: "chrY VCF",
    vcf_chrm: "chrM VCF",
    vcf_chry_annotated: "chrY Ann. VCF",
    fasta_mtdna: "mtDNA FASTA",
    fasta_cfasta: "cFASTA",
    fasta_hfasta: "hFASTA",
    microarray_generated: "Generated RAW",
};

const PRIMARY_SLOT_LABELS = {
    alignment: "Default",
    alignment_chry: "Default chrY",
    alignment_chrm: "Default chrM",
    vcf: "Default",
    vcf_snp: "Default SNP",
    vcf_indel: "Default InDel",
    vcf_cnv: "Default CNV",
    vcf_sv: "Default SV",
    vcf_chry: "Default chrY",
    vcf_chrm: "Default chrM",
    vcf_chry_annotated: "Default chrY ann.",
    fasta_mtdna: "Default mtDNA",
    fasta_cfasta: "Default cFASTA",
    microarray: "Default RAW",
    fastq_r1: "Default",
    fastq_r2: "Default",
};

export function files(document) {
    const shown = details(document, "show");
    const primarySlotsByPath = new Map();
    for (const [slot, value] of Object.entries(shown.primary ?? {})) {
        const key = String(value);
        if (key) {
            primarySlotsByPath.set(key, [...(primarySlotsByPath.get(key) ?? []), slot]);
        }
    }
    const rows = (shown.file_list ?? []).map((file) => {
        const slots = primarySlotsByPath.get(file.path) ?? [];
        const defaultLabel = slots.map((s) => PRIMARY_SLOT_LABELS[s]).find((l) => l && l !== "Default") ?? "Default";
        const kindLabel = SUBTYPE_KIND_LABELS[file.subtype]
            ?? (file.subtype === "alignment_chry" ? `chrY ${fileKind(file)}`
                : file.subtype === "alignment_chrm" ? `chrM ${fileKind(file)}`
                    : fileKind(file));
        const tags = [
            file.origin === "lab" ? tag("lab", "Lab original", "success") : tag("generated", "Generated"),
            ...(slots.length ? [tag("default", defaultLabel, "primary")] : []),
            ...(file.online_only ? [tag("online_only", "Online only", "warning")] : []),
            ...(file.exists === false ? [tag("missing", "Missing", "warning")] : []),
            ...(file.archive ? [tag("zipped", "Zipped")] : []),
        ];
        return {
            id: file.path,
            title: fileName(file.path),
            tooltip: file.path,
            tags,
            values: {
                path: file.path,
                role: file.role,
                kind: kindLabel,
                tester: file.tester ?? "",
                entry: file.entry ?? shown.id ?? "",
                build: majorBuild(file.stats?.build).label,
                build_name: majorBuild(file.stats?.build).name,
                depth: depth(file.stats?.depth, file.stats?.sequencing_type, file.stats?.wes_depth),
                reads: file.stats?.reads_m ? `${file.stats.reads_m} M` : "",
                vendor: file.stats?.vendor ?? "",
                size: formatSize(file.size),
                size_bytes: String(Number(file.size) || 0),
                folder: String(file.path ?? "").slice(0, -fileName(file.path).length - 1),
            },
        };
    });
    return { rows, facts: entryFacts(shown) };
}

/** A build as the facts above the files table give it: "37: GRCh37". */
function buildFact(build) {
    const { label, name } = majorBuild(build);
    return name ? `${label}: ${name}` : label;
}

/** What the files table is of, shown above it (labels in English, as the Tools page's are). */
function entryFacts(shown) {
    const facts = shown.kind === "singlets"
        ? [["Genome", shown.id], ["Testers", String((shown.testers ?? []).length)]]
        : [["Genome", shown.name], ["Sample ID", shown.sample_id], ["Sex", shown.sex], ["Build", buildFact(shown.build)],
            ["Files", `${shown.files ?? 0}, ${formatSize(shown.size)}`], ["Folder", shown.folder]];
    return facts.filter(([, value]) => value).map(([label, value]) => ({ label, value: String(value) }));
}

/** `library scan`: a row per proposed entry or Microarray Singlet; Add adds it by its key. */
export function proposals(document) {
    const plan = details(document, "scan");
    const proposed = [...(plan.entries ?? []), ...(plan.singlets ?? [])];
    const rows = proposed.map((item) => {
        const filesList = item.files ?? [];
        const kinds = [...new Set(filesList.map((f) => ROLE_LABELS[f.role]).filter(Boolean))];
        const size = filesList.reduce((sum, f) => sum + (Number(f.size) || 0), 0);
        const labCount = filesList.filter((f) => f.origin !== "generated").length;
        const genCount = filesList.length - labCount;
        const filesSummary = labCount && genCount
            ? `${filesList.length} (${labCount} lab, ${genCount} gen)`
            : genCount
                ? `${filesList.length} (gen)`
                : String(filesList.length);
        return {
            id: item.key,
            title: item.name,
            tooltip: (item.other_names ?? []).join(", "),
            tags: [
                item.kind === "microarray" ? tag("singlet", "Microarray singlet") : tag("genome", "Genome"),
                ...(item.existing ? [tag("existing", "Adds to an entry", "primary")] : []),
            ],
            values: {
                key: item.key,
                adds_to: item.existing ?? "",
                sample_id: item.sample_id ?? "",
                files: filesSummary,
                kinds: kinds.join(", "),
                size: formatSize(size),
                folder: item.folder ?? "",
            },
        };
    });
    return { rows };
}
