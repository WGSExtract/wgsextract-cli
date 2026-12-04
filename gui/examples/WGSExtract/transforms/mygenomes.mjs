// Maps `wgsextract --json mygenomes list | show | scan` to the My Genomes page's
// tables. The CLI owns the library: which files belong to whom, what each is,
// and what is proposed when folders are scanned. Only how the app shows it is
// here.
//
// Rows are returned whole (`rows`), so their values carry what the page's row
// actions use but the table doesn't show: an entry's default files, which
// Select copies into the input fields of every page.

const CHECK = "✓";
const SINGLETS = "Microarray Singlets";
const ROLE_LABELS = {
    fastq: "FASTQ",
    alignment: "BAM/CRAM",
    vcf: "VCF",
    microarray: "RAW",
    fasta: "FASTA",
    other: "",
};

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

/** Mean read depth as measured by `info`: 31.5x; empty when not measured. */
function depth(value) {
    return value === undefined || value === null || value === "" ? "" : `${value}x`;
}

function details(document, command) {
    const found = document?.details;
    if (!found || typeof found !== "object") {
        throw new Error(document?.error?.message ?? `wgsextract mygenomes ${command} printed no details.`);
    }
    return found;
}

function fileName(path) {
    return String(path ?? "").split(/[\\/]/).pop() ?? "";
}

function tag(id, title, style = "secondary") {
    return { id, title, style };
}

/** `mygenomes list`: a row per entry, then one for the Microarray Singlets. */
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
                build: entry.build ?? "",
                depth: depth(entry.depth),
                files: String(entry.files ?? 0),
                size: formatSize(entry.size),
                fastq: roles.fastq ? CHECK : "",
                alignment: roles.alignment ? CHECK : "",
                vcf: roles.vcf ? CHECK : "",
                microarray: roles.microarray ? CHECK : "",
                fasta: roles.fasta ? CHECK : "",
                outputs: String(entry.outputs ?? 0),
                folder: entry.folder ?? "",
                bam_path: primary.alignment ?? "",
                vcf_path: primary.vcf ?? "",
                fastq_r1: primary.fastq_r1 ?? "",
                fastq_r2: primary.fastq_r2 ?? "",
                chip_file: entry.microarray ?? "",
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
                microarray: CHECK,
            },
        });
    }
    return { rows };
}

/**
 * `mygenomes show`: a row per file, lab originals first. For the Microarray
 * Singlets, each row names its tester's entry, which Select picks.
 */
export function files(document) {
    const shown = details(document, "show");
    const primary = new Set(Object.values(shown.primary ?? {}).map(String));
    const rows = (shown.file_list ?? []).map((file) => {
        const tags = [
            file.origin === "lab" ? tag("lab", "Lab original", "success") : tag("generated", "Generated"),
            ...(primary.has(file.path) ? [tag("default", "Default", "primary")] : []),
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
                kind: ROLE_LABELS[file.role] ?? "",
                tester: file.tester ?? "",
                entry: file.entry ?? shown.id ?? "",
                build: file.stats?.build ?? "",
                depth: depth(file.stats?.depth),
                reads: file.stats?.reads_m ? `${file.stats.reads_m} M` : "",
                vendor: file.stats?.vendor ?? "",
                size: formatSize(file.size),
                folder: String(file.path ?? "").slice(0, -fileName(file.path).length - 1),
            },
        };
    });
    return { rows, facts: entryFacts(shown) };
}

/** What the files table is of, shown above it (labels in English, as the Tools page's are). */
function entryFacts(shown) {
    const facts = shown.kind === "singlets"
        ? [["Entry", shown.id], ["Testers", String((shown.testers ?? []).length)]]
        : [["Entry", shown.name], ["Sample ID", shown.sample_id], ["Sex", shown.sex], ["Build", shown.build],
            ["Files", `${shown.files ?? 0}, ${formatSize(shown.size)}`], ["Folder", shown.folder]];
    return facts.filter(([, value]) => value).map(([label, value]) => ({ label, value: String(value) }));
}

/** `mygenomes scan`: a row per proposed entry or Microarray Singlet; Add adds it by its key. */
export function proposals(document) {
    const plan = details(document, "scan");
    const proposed = [...(plan.entries ?? []), ...(plan.singlets ?? [])];
    const rows = proposed.map((item) => {
        const kinds = [...new Set((item.files ?? []).map((f) => ROLE_LABELS[f.role]).filter(Boolean))];
        const size = (item.files ?? []).reduce((sum, f) => sum + (Number(f.size) || 0), 0);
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
                files: String((item.files ?? []).length),
                kinds: kinds.join(", "),
                size: formatSize(size),
                folder: item.folder ?? "",
            },
        };
    });
    return { rows };
}
