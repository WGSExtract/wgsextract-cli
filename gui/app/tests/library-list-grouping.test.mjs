import assert from "node:assert/strict";
import test from "node:test";

globalThis.window ??= {};
const {
    activeLibraryTab,
    filterRowsByTab,
    formatGroupBytes,
    groupLibraryRows,
} = await import("../dist/web/src/client/view/library-list.js");

test("activeLibraryTab respects tabsVisibleWhen and falls back to the first tab", () => {
    const control = {
        id: "files",
        kind: "libraryList",
        tabs: [
            { id: "lab", label: "Lab Originals", tag: "lab" },
            { id: "generated", label: "Generated", tag: "generated" },
            { id: "all", label: "All Files" },
        ],
        tabsVisibleWhen: [{ placeholder: "mygenomes_view", notEquals: "Microarray Singlets" }],
    };
    const genomeCtx = { fieldValues: { mygenomes_view: "AB12345" } };
    const singletsCtx = { fieldValues: { mygenomes_view: "Microarray Singlets" } };

    assert.equal(activeLibraryTab(control, genomeCtx)?.id, "lab");
    assert.equal(activeLibraryTab(control, genomeCtx, "generated")?.id, "generated");
    assert.equal(activeLibraryTab(control, genomeCtx, "unknown")?.id, "lab");
    assert.equal(activeLibraryTab(control, singletsCtx), undefined);
});

test("filterRowsByTab filters by tag id and keeps all rows when tab has no tag", () => {
    const rows = [
        { id: "a", tags: [{ id: "lab" }] },
        { id: "b", tags: [{ id: "generated" }] },
        { id: "c", tags: [{ id: "lab" }, { id: "default" }] },
    ];
    assert.deepEqual(filterRowsByTab(rows, { id: "lab", label: "Lab", tag: "lab" }).map((r) => r.id), ["a", "c"]);
    assert.deepEqual(filterRowsByTab(rows, { id: "generated", label: "Gen", tag: "generated" }).map((r) => r.id), ["b"]);
    assert.deepEqual(filterRowsByTab(rows, { id: "all", label: "All" }).map((r) => r.id), ["a", "b", "c"]);
});

test("groupLibraryRows collapses groups at or above minCount and leaves smaller groups flat", () => {
    const rows = [
        { id: "bam1", values: { role: "alignment" } },
        { id: "fq1", values: { role: "fastq" } },
        { id: "fq2", values: { role: "fastq" } },
        { id: "fq3", values: { role: "fastq" } },
        { id: "vcf1", values: { role: "vcf" } },
        { id: "vcf2", values: { role: "vcf" } },
    ];
    const groups = groupLibraryRows(rows, { value: "role", minCount: 3 });
    assert.deepEqual(
        groups.map((g) => ({ key: g.key, count: g.rows.length, collapsed: g.collapsed, grouped: g.grouped })),
        [
            { key: "", count: 1, collapsed: false, grouped: false },
            { key: "fastq", count: 3, collapsed: true, grouped: true },
            { key: "", count: 1, collapsed: false, grouped: false },
            { key: "", count: 1, collapsed: false, grouped: false },
        ],
    );
});

test("formatGroupBytes formats summed group sizes cleanly", () => {
    assert.deepEqual([0, 512, 2_400, 42_000_000, 12_500_000_000].map(formatGroupBytes), [
        "0 B",
        "512 B",
        "2.4 KB",
        "42.0 MB",
        "12.5 GB",
    ]);
});
