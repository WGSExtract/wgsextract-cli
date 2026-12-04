import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { hydrateRows, isActionVisible, rowContext } from "../dist/shared/rendering.js";

// The WGSExtract bundle's My Genomes page: `wgsextract --json mygenomes list | show | scan` mapped to its tables.
const { entries, files, formatSize, proposals } = await import("../../examples/WGSExtract/transforms/mygenomes.mjs");

const bundleRoot = path.resolve(fileURLToPath(new URL("../../examples/WGSExtract", import.meta.url)));
const page = JSON.parse(readFileSync(path.join(bundleRoot, "pages", "datasets.json"), "utf8"));
const control = (id) => page.sections.flatMap((section) => section.controls ?? []).find((found) => found.id === id);

const result = (details) => ({ schema: "wgsextract.result/1", details });
const library = result({
    entries: [
        {
            id: "AB12345", name: "Joe Bloggs", sample_id: "AB12345", sex: "Male", build: "hg38", depth: "31.5", files: 3, size: 1_500_000_000,
            folder: "/lib/AB12345", outputs: 2, missing: false, microarray: "/lab/AB12345_23andMe.txt",
            roles: { alignment: true, vcf: true, fastq: false, microarray: true, fasta: false },
            primary: { alignment: "/lab/AB12345.bam", vcf: "/lab/AB12345.vcf.gz" },
        },
        { id: "CD67890", name: "", files: 1, size: 640_000_000, folder: "/lib/CD67890", outputs: 0, missing: true, roles: {}, primary: {} },
    ],
    singlets: { id: "Microarray Singlets", testers: 2, files: 3, size: 45_000_000 },
});

/** Which of a table's row actions each row offers. */
function offered(controlId, rows) {
    const spec = control(controlId);
    return Object.fromEntries(hydrateRows({ ...spec, rows }).map((row) => [
        row.id, spec.rowActions.filter((action) => isActionVisible(action, rowContext({}, row))).map((action) => action.id),
    ]));
}

test("sizes read as people read them", () => {
    assert.deepEqual([0, 999, 1500, 640_000_000, 1_500_000_000, 2e12].map(formatSize),
        ["0 B", "999 B", "1.5 KB", "640.0 MB", "1.5 GB", "2.0 TB"]);
});

test("the library lists each entry with its kinds checked, then the Microarray Singlets", () => {
    const { rows } = entries(library);
    assert.deepEqual(rows.map((row) => [row.id, row.title]), [
        ["AB12345", "Joe Bloggs"], ["CD67890", "CD67890"], ["Microarray Singlets", "Microarray Singlets"],
    ]);
    const [joe, unnamed, singlets] = rows;
    assert.deepEqual([joe.values.alignment, joe.values.vcf, joe.values.fastq, joe.values.microarray], ["✓", "✓", "", "✓"]);
    assert.deepEqual([joe.values.size, joe.values.depth, unnamed.values.depth], ["1.5 GB", "31.5x", ""]);
    // Select copies an entry's default files into every page's inputs.
    assert.deepEqual([joe.values.bam_path, joe.values.vcf_path, joe.values.chip_file, joe.values.fastq_r1],
        ["/lab/AB12345.bam", "/lab/AB12345.vcf.gz", "/lab/AB12345_23andMe.txt", ""]);
    assert.deepEqual(unnamed.tags.map((tag) => tag.id), ["missing"]);
    assert.deepEqual([singlets.values.kind, singlets.values.testers], ["singlets", "2"]);
    // Removing an entry with outputs in its folder says it deletes them; the singlets open, never get selected.
    assert.deepEqual(offered("mygenomes_entries", rows), {
        AB12345: ["mygenomes-select", "mygenomes-remove-entry-outputs"],
        CD67890: ["mygenomes-select", "mygenomes-remove-entry"],
        "Microarray Singlets": ["mygenomes-open-singlets"],
    });
});

test("an entry's files show lab originals and defaults, and singlets name their tester to select", () => {
    const shown = result({
        id: "AB12345", kind: "genome", name: "Joe Bloggs", sample_id: "AB12345", build: "hg38", files: 2, size: 900, folder: "/lib/AB12345",
        primary: { alignment: "/lab/AB12345.bam" },
        file_list: [
            { path: "/lab/AB12345.bam", role: "alignment", origin: "lab", size: 800, stats: { build: "hg38", depth: 31.5, reads_m: 702.3 } },
            { path: "/lib/AB12345/AB12345_chrY.vcf", role: "vcf", origin: "generated", size: 100, exists: false },
        ],
    });
    const { rows, facts } = files(shown);
    assert.deepEqual(rows.map((row) => [row.title, row.tags.map((tag) => tag.id)]), [
        ["AB12345.bam", ["lab", "default"]], ["AB12345_chrY.vcf", ["generated", "missing"]],
    ]);
    assert.deepEqual([rows[0].values.kind, rows[0].values.folder, rows[0].values.entry], ["BAM/CRAM", "/lab", "AB12345"]);
    // What `info` measured for a file is shown with it.
    assert.deepEqual([rows[0].values.depth, rows[0].values.reads, rows[1].values.depth], ["31.5x", "702.3 M", ""]);
    assert.deepEqual(facts.map((fact) => fact.label), ["Entry", "Sample ID", "Build", "Files", "Folder"]);
    // "Hide generated files", beside the keyword filter, starts unchecked and hides the generated rows when checked.
    const hide = control("mygenomes_entry_files").hideRows;
    assert.deepEqual([hide.tags, hide.checked], [["generated"], false]);
    assert.deepEqual(rows.filter((row) => !row.tags.some((t) => hide.tags.includes(t.id))).map((row) => row.title), ["AB12345.bam"]);
    assert.deepEqual(offered("mygenomes_entry_files", rows), {
        "/lab/AB12345.bam": ["mygenomes-set-default", "mygenomes-remove-file"],
        "/lib/AB12345/AB12345_chrY.vcf": ["mygenomes-set-default", "mygenomes-remove-file"],
    });

    const singlets = files(result({
        id: "Microarray Singlets", kind: "singlets", testers: ["Ann Smith"],
        file_list: [{ path: "/micro/23andMe_Ann_Smith.txt", role: "microarray", origin: "lab", tester: "Ann Smith", entry: "Ann Smith", size: 10 }],
    }));
    assert.deepEqual(singlets.facts, [{ label: "Entry", value: "Microarray Singlets" }, { label: "Testers", value: "1" }]);
    assert.deepEqual(offered("mygenomes_entry_files", singlets.rows)["/micro/23andMe_Ann_Smith.txt"],
        ["mygenomes-select-singlet", "mygenomes-remove-file"]);
});

test("a scan proposes genomes and singlets by key, and says which add to an entry", () => {
    const { rows } = proposals(result({
        entries: [{
            key: "ab12345", name: "AB12345", kind: "genome", sample_id: "AB12345", existing: "AB12345", folder: "/lab",
            files: [{ role: "alignment", size: 800 }, { role: "vcf", size: 100 }, { role: "other", size: 1 }],
        }],
        singlets: [{ key: "ann smith", name: "Ann Smith", kind: "microarray", folder: "/micro", files: [{ role: "microarray", size: 10 }] }],
    }));
    assert.deepEqual(rows.map((row) => [row.id, row.tags.map((tag) => tag.id), row.values.kinds, row.values.size]), [
        ["ab12345", ["genome", "existing"], "BAM/CRAM, VCF", "901 B"],
        ["ann smith", ["singlet"], "RAW", "10 B"],
    ]);
});

test("a CLI error reaches the page instead of an empty table", () => {
    assert.throws(() => entries({ error: { message: "No library here." } }), /No library here\./);
    assert.throws(() => proposals({}), /mygenomes scan printed no details/);
});
