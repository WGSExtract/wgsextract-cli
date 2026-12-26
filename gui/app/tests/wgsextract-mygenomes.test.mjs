import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { disabledReason, hydrateRows, interpolate, isActionVisible, renderedCommand, rowContext } from "../dist/shared/rendering.js";

// The WGSExtract bundle's My Genomes page: `wgsextract --json library list | show | scan` mapped to its tables.
const { entries, files, formatSize, majorBuild, proposals } = await import("../../examples/WGSExtract/transforms/mygenomes.mjs");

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

test("builds show as their major build, 37, 38, T1, T2 or T3, with the full name on hover", () => {
    // Owner request: as Reference Data's Build column; hg19 (the Yoruba mitochondrion) is a 37 model, not a build.
    const builds = ["hg19", "hs37d5", "GRCh37", "hg38", "hs38DH", "GRCh38", "t2t", "chm13v2.0", "T2Tv20", "hg002", "THGv27", "pr1", "THG1243v3", "dog"];
    assert.deepEqual(builds.map((build) => majorBuild(build).label),
        ["37", "37", "37", "38", "38", "38", "T1", "T1", "T1", "T2", "T2", "T3", "T3", "dog"]);
    assert.deepEqual(["T1", "T2", "T3"].map((label) => MAJOR_NAMES[label]),
        ["T2T-CHM13 (aka T2T-HS1)", "T2T-HG002", "T2T-PR1"]);
    assert.equal(majorBuild("").label, "");
    const { rows } = entries(result({ entries: [{ id: "A", build: "hg19", roles: {}, primary: {} }, { id: "B", build: "t2t", roles: {}, primary: {} }] }));
    assert.deepEqual(rows.map((row) => [row.values.build, row.values.build_name]), [["37", "GRCh37"], ["T1", "T2T-CHM13 (aka T2T-HS1)"]]);
    for (const id of ["mygenomes_entries", "mygenomes_entry_files"]) {
        assert.equal(control(id).columns.find((column) => column.id === "build").valueTooltip, "build_name", id);
    }
    const shown = files(result({ id: "A", kind: "genome", build: "hg38", file_list: [] }));
    assert.equal(shown.facts.find((fact) => fact.label === "Build").value, "38: GRCh38");
});

const MAJOR_NAMES = { T1: majorBuild("t2t").name, T2: majorBuild("hg002").name, T3: majorBuild("pr1").name };

test("the library lists each entry with the kinds of file it holds, then the Microarray Singlets", () => {
    const { rows } = entries(library);
    assert.deepEqual(rows.map((row) => [row.id, row.title]), [
        ["AB12345", "Joe Bloggs"], ["CD67890", "CD67890"], ["Microarray Singlets", "Microarray Singlets"],
    ]);
    const [joe, unnamed, singlets] = rows;
    // Listed in small text under the sample ID, in the order the pages take them.
    assert.deepEqual([joe.values.file_types, unnamed.values.file_types, singlets.values.file_types], ["BAM/CRAM · VCF · RAW", "", "RAW"]);
    assert.equal(control("mygenomes_entries").columns.find((column) => column.id === "sample_id").detail, "file_types");
    // Select sits before the entry's name, not with the other actions at the end of the row.
    assert.deepEqual(control("mygenomes_entries").rowActions.filter((action) => action.placement === "leading").map((action) => action.id), ["mygenomes-select"]);
    assert.deepEqual([joe.values.size, joe.values.depth, unnamed.values.depth], ["1.5 GB", "31.5x", ""]);
    // Select copies an entry's default files into every page's inputs.
    assert.deepEqual([joe.values.bam_path, joe.values.vcf_path, joe.values.chip_file, joe.values.fastq_r1],
        ["/lab/AB12345.bam", "/lab/AB12345.vcf.gz", "/lab/AB12345_23andMe.txt", ""]);
    assert.deepEqual(unnamed.tags.map((tag) => tag.id), ["missing"]);
    assert.deepEqual([singlets.values.kind, singlets.values.testers], ["singlets", "2"]);
    // Removing an entry with outputs in its folder says it deletes them; the singlets open, never get selected.
    assert.deepEqual(offered("mygenomes_entries", rows), {
        AB12345: ["mygenomes-select", "mygenomes-open-entry", "mygenomes-edit-entry", "mygenomes-remove-entry-outputs"],
        CD67890: ["mygenomes-select", "mygenomes-open-entry", "mygenomes-edit-entry", "mygenomes-remove-entry"],
        "Microarray Singlets": ["mygenomes-open-singlets"],
    });
});

test("an exome (WES) alignment shows its depth over the exome regions, not its low genome-wide depth", () => {
    const exome = {
        id: "EF24680", name: "", files: 1, size: 1, folder: "/lib/EF24680", outputs: 0, roles: { alignment: true }, primary: {},
        depth: "2.4", sequencing_type: "WES", wes_depth: "121.3",
    };
    const wgs = { ...exome, id: "GH13579", depth: "3.1", sequencing_type: "WGS", wes_depth: "3.4" };
    const [wesRow, wgsRow] = entries(result({ entries: [exome, wgs] })).rows;
    assert.deepEqual([wesRow.values.depth, wgsRow.values.depth], ["121.3x WES", "3.1x"]);
    const { rows } = files(result({
        id: "EF24680", kind: "genome", file_list: [{
            path: "/lab/EF24680.bam", role: "alignment", origin: "lab", size: 1,
            stats: { depth: 2.4, sequencing_type: "WES", wes_depth: 121.3 },
        }],
    }));
    assert.equal(rows[0].values.depth, "121.3x WES");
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
    assert.deepEqual([rows[0].values.kind, rows[0].values.folder, rows[0].values.entry], ["BAM", "/lab", "AB12345"]);
    // An alignment says which it is, to keep the Kind column narrow; other kinds keep their names.
    const kinds = files(result({
        id: "AB12345", kind: "genome", file_list: ["a.cram", "b.CRAM.zip", "c.sam", "d.bam"]
            .map((name) => ({ path: `/lab/${name}`, role: "alignment", origin: "lab", size: 1 }))
            .concat([{ path: "/lab/e.vcf.gz", role: "vcf", origin: "lab", size: 1 }])
            // A .txt, .csv or .zip that isn't microarray raw data, a chart or a page is a Report.
            .concat(["f_stats.csv", "g_binstats.jpg", "h.report.pdf", "i.HTML", "j.zip", "k.txt", "l.dat"]
                .map((name) => ({ path: `/lab/${name}`, role: "other", origin: "lab", size: 1 }))),
    })).rows.map((row) => row.values.kind);
    assert.deepEqual(kinds, ["CRAM", "CRAM", "SAM", "BAM", "VCF", "Report", "Report", "Report", "Report", "Report", "Report", ""]);
    // What `info` measured for a file is shown with it.
    assert.deepEqual([rows[0].values.depth, rows[0].values.reads, rows[1].values.depth], ["31.5x", "702.3 M", ""]);
    assert.deepEqual(facts.map((fact) => fact.label), ["Genome", "Sample ID", "Build", "Files", "Folder"]);
    // Lab Originals / Generated / All tabs split origin cleanly; auto-grouping collapses 3+ of a role.
    const filesControl = control("mygenomes_entry_files");
    assert.deepEqual(filesControl.tabs.map((tab) => [tab.id, tab.tag ?? null]), [
        ["lab", "lab"],
        ["generated", "generated"],
        ["all", null],
    ]);
    assert.deepEqual(filesControl.groupBy.value, "role");
    assert.equal(filesControl.groupBy.minCount, 3);
    assert.equal(filesControl.groupBy.sizeValue, "size_bytes");
    assert.equal(rows[0].values.size_bytes, "800");
    assert.deepEqual(offered("mygenomes_entry_files", rows), {
        "/lab/AB12345.bam": ["mygenomes-set-default"],
        "/lib/AB12345/AB12345_chrY.vcf": ["mygenomes-set-default"],
    });

    const singlets = files(result({
        id: "Microarray Singlets", kind: "singlets", testers: ["Ann Smith"],
        file_list: [{ path: "/micro/23andMe_Ann_Smith.txt", role: "microarray", origin: "lab", tester: "Ann Smith", entry: "Ann Smith", size: 10 }],
    }));
    assert.deepEqual(singlets.facts, [{ label: "Genome", value: "Microarray Singlets" }, { label: "Testers", value: "1" }]);
    assert.deepEqual(offered("mygenomes_entry_files", singlets.rows)["/micro/23andMe_Ann_Smith.txt"],
        ["mygenomes-select-singlet"]);
});

test("checked genome files show contextual Remove from Genome, Mark Generated, and Mark Lab actions", () => {
    const { selectable } = control("mygenomes_entry_files");
    assert.deepEqual(selectable, { field: "mygenomes_entry_files_selected", value: "path" });
    const entry = page.sections.find((found) => found.id === "mygenomes-entry");
    const bulkActions = entry.actions.filter((action) => !action.inSectionHeader);
    assert.deepEqual(bulkActions.map((action) => action.id),
        ["mygenomes-remove-files", "mygenomes-mark-generated", "mygenomes-mark-lab"]);
    const headerActions = entry.actions.filter((action) => action.inSectionHeader);
    assert.deepEqual(headerActions.map((action) => action.id),
        ["mygenomes-close-entry", "mygenomes-edit-current", "mygenomes-open-add-file"]);
    const context = (checked) => ({
        fieldValues: { mygenomes_view: "AB12345", mygenomes_entry_files_selected: checked.join("\n"), mygenomes_library: "/lib" },
        checkedOptions: {}, configValues: {}, rowValues: {},
    });
    const command = (id, checked) => {
        const { executable, arguments: args } = renderedCommand(bulkActions.find((action) => action.id === id).command, context(checked));
        return [path.basename(executable), ...args];
    };
    const two = ["/lab/AB12345.bam", "/lib/AB12345/AB12345_chrY.vcf"];
    assert.deepEqual(command("mygenomes-remove-files", two),
        ["run-wgsextract.sh", "library", "remove", "AB12345", "--file", ...two, "--mygenomes-library", "/lib"]);
    assert.deepEqual(command("mygenomes-mark-generated", two).slice(1, -2), ["library", "set", "AB12345", "--generated", ...two]);
    assert.deepEqual(command("mygenomes-mark-lab", two).slice(1, -2), ["library", "set", "AB12345", "--lab", ...two]);
    // Nothing checked: the bulk actions stay hidden and disabled, never running bare `library remove AB12345`.
    for (const action of bulkActions) {
        assert.equal(isActionVisible(action, context([])), false, action.id);
        assert.ok(disabledReason(action, context([])), action.id);
        assert.equal(isActionVisible(action, context(two)), true, action.id);
    }
    assert.deepEqual(command("mygenomes-remove-files", []).slice(1, 5), ["library", "remove", "AB12345", "--file"]);
    // Opening another genome, or returning to All Genomes, clears the checked files.
    for (const action of [...control("mygenomes_entries").rowActions, ...entry.actions]) {
        if (action.setFields && "mygenomes_view" in action.setFields) {
            assert.equal(action.setFields.mygenomes_entry_files_selected, "", action.id);
        }
    }
});

test("drill-in view and popup dialogs keep Edit Genome, Add File, Add Folder, Library Folder, and Test Genomes out of the main scroll", () => {
    const librarySection = page.sections.find((found) => found.id === "mygenomes-library");
    const entrySection = page.sections.find((found) => found.id === "mygenomes-entry");
    assert.deepEqual(librarySection.visibleWhen, [{ placeholder: "mygenomes_view", exists: false }]);
    assert.deepEqual(entrySection.visibleWhen, [{ placeholder: "mygenomes_view", exists: true }]);
    for (const id of ["mygenomes-edit", "mygenomes-add-file-dialog", "mygenomes-add", "dataset-paths", "test-dataset"]) {
        const dialogSection = page.sections.find((found) => found.id === id);
        assert.ok(dialogSection?.dialog, `${id} should render in a dialog`);
        assert.ok(dialogSection.dialog.closeFields && "mygenomes_dialog" in dialogSection.dialog.closeFields, id);
    }
    const singlets = { fieldValues: { mygenomes_view: "Microarray Singlets" }, checkedOptions: {}, configValues: {}, rowValues: {} };
    const genome = { ...singlets, fieldValues: { mygenomes_view: "AB12345" } };
    for (const id of ["mygenomes-edit-current", "mygenomes-open-add-file"]) {
        const action = entrySection.actions.find((found) => found.id === id);
        assert.deepEqual([isActionVisible(action, genome), isActionVisible(action, singlets)], [true, false], id);
    }
});

test("Proposed Entries continue Add Library Entry: checked proposals are added or removed from the list together", () => {
    // Owner request: the proposals a subsection of the add pane, a checkbox on each (the heading's checks them
    // all), and Add Selected and Remove from Proposed below the list, in place of Add All Proposed.
    const add = page.sections.find((found) => found.id === "mygenomes-add");
    const index = page.sections.indexOf(add);
    const section = page.sections[index + 1];
    assert.deepEqual([section.id, section.subsection], ["mygenomes-proposals", true]);
    assert.deepEqual(add.actions.map((action) => action.id), ["mygenomes-new-entry"]);
    assert.deepEqual(control("mygenomes_proposals").selectable,
        { field: "mygenomes_proposals_selected", value: "key", removedField: "mygenomes_proposals_removed" });
    assert.deepEqual(
        ["mygenomes_scan_path", "mygenomes_proposals_selected", "mygenomes_proposals_removed"].map((id) => control(id).persist),
        [false, false, false],
    );
    assert.deepEqual(section.actions.map((action) => action.id),
        ["mygenomes-add-selected", "mygenomes-remove-proposed", "mygenomes-close-proposals"]);

    const context = (checked, removed = "") => ({
        fieldValues: { mygenomes_scan_path: "/lab", mygenomes_proposals_selected: checked.join("\n"), mygenomes_proposals_removed: removed },
        checkedOptions: {}, configValues: {}, rowValues: {},
    });
    const [addSelected, remove, close] = section.actions;
    const { arguments: args } = renderedCommand(addSelected.command, context(["ab12345", "ann smith"]));
    assert.deepEqual(args, ["library", "add", "/lab", "--only", "ab12345", "ann smith"]);
    // Remove from Proposed adds the checked keys to the removed list and unchecks them; files aren't touched.
    assert.equal(remove.command, undefined);
    assert.deepEqual(remove.setFields, {
        mygenomes_proposals_removed: "{{mygenomes_proposals_removed}}\n{{mygenomes_proposals_selected}}",
        mygenomes_proposals_selected: "",
    });
    assert.equal(interpolate(remove.setFields.mygenomes_proposals_removed, context(["cd67890"], "ab12345")).trim(), "ab12345\ncd67890");
    // Close clears the scan folder and proposal state so the Proposed Entries pane hides immediately.
    assert.equal(close.command, undefined);
    assert.deepEqual(close.setFields, {
        mygenomes_scan_path: "",
        mygenomes_proposals_selected: "",
        mygenomes_proposals_removed: "",
    });
    assert.equal(disabledReason(close, context([])), undefined);
    for (const action of [addSelected, remove]) {
        assert.ok(disabledReason(action, context([])), action.id);
        assert.equal(disabledReason(action, context(["ab12345"])), undefined, action.id);
    }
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
    assert.throws(() => proposals({}), /library scan printed no details/);
});

test("online-only files show the Online only tag and keep unknown .txt/.zip kinds blank", () => {
    const shown = files(result({
        id: "CLOUD",
        kind: "genome",
        file_list: [
            { path: "/cloud/sample.bam", role: "alignment", origin: "lab", size: 1000, exists: true, online_only: true },
            { path: "/cloud/mystery.txt", role: "other", origin: "lab", size: 50, exists: true, online_only: true },
        ],
    }));
    assert.deepEqual(
        shown.rows.map((row) => [row.title, row.values.kind, row.tags.map((t) => t.id)]),
        [
            ["sample.bam", "BAM", ["lab", "online_only"]],
            ["mystery.txt", "", ["lab", "online_only"]],
        ],
    );
});
