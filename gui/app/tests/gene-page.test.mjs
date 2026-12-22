import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { exonNumbers, filteredVariants, GeneDocumentError, geneDocument, geneExportName } from "../dist/shared/gene-page.js";
import { parseIconMapToml } from "../dist/shared/icon-map.js";

globalThis.localStorage ??= { getItem: () => null, setItem() {} };
globalThis.window ??= { innerHeight: 900 };
globalThis.document ??= { querySelector: () => null };

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { createGenePrerequisitesController } = await import("../dist/web/src/client/gene-page-prerequisites.js");
const { renderNavigation } = await import("../dist/web/src/client/view/shell.js");

/** What `wgsextract lookup gene --json` prints: a result document whose details are the gene page. */
function cliResult(details, outputs = []) {
    return { schema: "wgsextract.result/1", command: "lookup gene", status: "ok", exit_code: 0, outputs, metrics: {}, warnings: [], details };
}

const page = {
    schema: "wgsextract.gene/1",
    query: "brca1",
    build: "hg38",
    gene: { symbol: "BRCA1", chrom: "chr17", start: 43044295, end: 43170327, locus: "chr17:43044295-43170327", source: "NCBI RefSeq" },
    transcripts: { source: "Transcripts of UCSC refGene (hg38)", items: [{
        accession: "NM_007294", strand: "-", chrom: "chr17", start: 43044295, end: 43125483, cds_start: 43045678, cds_end: 43124115,
        exons: [[43044295, 43045802], [43047643, 43047703], [43124017, 43125483]],
    }] },
    variants: {
        status: "ok", file: "/genomes/s.vcf.gz", sample: "S1", region: "chr17:43044295-43170327", annotations: ["vep", "clinvar", "gnomad"],
        provenance: [{ annotation: "clinvar", header: ["bcftools_annotateCommand=annotate -a clinvar.vcf.gz"] }], rare_af: 0.01, acmg_disclaimer: null,
        rows: [
            { chrom: "chr17", pos: 43045712, ref: "G", alt: "A", impact: "MODERATE", gnomad_af: 1e-5, filters: ["rare_damaging"] },
            { chrom: "chr17", pos: 43047650, ref: "C", alt: "T", clinvar_significance: "Pathogenic", filters: ["rare_damaging", "clinvar_plp", "made_up"] },
            { chrom: "chr17", pos: 43124096, ref: "A", alt: "G", clinvar_significance: "Benign", filters: [] },
        ],
        total: 3, truncated: false,
    },
    coverage: { status: "missing" },
    filters: ["rare_damaging", "clinvar_plp", "acmg_plp"],
    notices: [{ code: "alignment_missing", message: "No BAM or CRAM given.", command: "" }],
};

test("#1166: the gene page reads the CLI document and filters by the CLI's own tags", () => {
    const doc = geneDocument(page);
    assert.equal(doc.gene.locus, "chr17:43044295-43170327");
    assert.equal(doc.coverage.status, "missing");
    assert.deepEqual(filteredVariants(doc.variants.rows, "clinvar_plp").map((row) => row.values.pos), [43047650]);
    assert.deepEqual(filteredVariants(doc.variants.rows, "rare_damaging").length, 2);
    assert.deepEqual(doc.variants.rows[1].filters, ["rare_damaging", "clinvar_plp"], "Unknown tags are dropped, not shown as filters.");
    assert.equal(geneExportName("rare_damaging"), "rare-damaging");
    // A minus-strand gene's first exon is its highest-coordinate one.
    assert.equal(exonNumbers(doc.transcripts.items[0]).get("43124017-43125483"), 1);
    assert.throws(() => geneDocument({ ...page, schema: "wgsextract.lookup/1" }), GeneDocumentError);
    assert.throws(() => geneDocument({ ...page, gene: { ...page.gene, start: "43044295" } }), GeneDocumentError);
    const haploidDoc = geneDocument({
        ...page,
        coverage: {
            status: "ok", threshold: 5, ploidy: "haploid",
            gene: { mean: 23, min: 6, callable_fraction: 1 }, bins: [], exons: [],
        },
    });
    assert.equal(haploidDoc.coverage.ploidy, "haploid");
    assert.equal(haploidDoc.coverage.threshold, 5);
    const mixedDoc = geneDocument({
        ...page,
        coverage: {
            status: "ok", threshold: 10, ploidy: "mixed", haploid_threshold: 5,
            gene: { mean: 6, min: 6, callable_fraction: 0.5433 }, bins: [], exons: [],
        },
    });
    assert.equal(mixedDoc.coverage.ploidy, "mixed");
    assert.equal(mixedDoc.coverage.threshold, 10);
    assert.equal(mixedDoc.coverage.haploidThreshold, 5);
});

async function context(t, cli) {
    const output = path.resolve("../out/tests");
    await mkdir(output, { recursive: true });
    const root = await mkdtemp(path.join(output, "gene-page-"));
    t.after(() => rm(root, { force: true, recursive: true }));
    const users = path.join(root, "users");
    await mkdir(path.join(root, "scripts"), { recursive: true });
    await mkdir(path.join(users, "mygenomes"), { recursive: true });
    await writeFile(path.join(root, "scripts", "run-wgsextract.sh"), "");
    registerUsersWorkspace(root, users);
    const config = path.join(root, "selected.toml");
    await writeFile(config, "");
    await writeFile(path.join(root, "state.json"), JSON.stringify({ configFilePaths: { wgs_settings: config } }));
    const vcf = path.join(users, "mygenomes", "s.vcf.gz");
    await writeFile(vcf, "variants");
    const calls = [];
    return {
        vcf, config, calls,
        context: {
            bundleRoot: root,
            manifest: { id: "wgs-extract", pages: [{ id: "settings", sections: [{ id: "settings", controls: [{
                id: "wgs_settings", kind: "configEditor", configFile: { path: "{{usersWorkspace}}/config.toml" },
            }] }] }] },
            // The CLI is a process boundary; this stands in for it.
            async runProcess(script, args, options) {
                calls.push({ args, config: options.env.WGSEXTRACT_GUI_CONFIG_PATH });
                return cli(args);
            },
        },
    };
}

test("gene page prerequisites controller supports Cancel, Continue (after external install), and Install and Continue", async (t) => {
    const geneMap = { id: "gene-map", kind: "annotation", name: "Gene Maps", installArguments: ["data", "get", "gene-map"] };
    const missing = { current: [geneMap] };
    const requests = [];
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async (url, init) => {
        const body = JSON.parse(init?.body ?? "{}");
        requests.push({ url, body });
        if (url === "/api/gene/prerequisites") {
            return new Response(JSON.stringify({ missing: missing.current }));
        }
        if (url === "/api/gene/prerequisites/install/stream") {
            missing.current = [];
            const lines = [
                { type: "start", command: "data get gene-map" },
                { type: "output", text: "Downloading gene maps...\n" },
                { type: "complete", result: { exitCode: 0, command: "data get gene-map" } },
            ];
            return new Response(lines.map((line) => JSON.stringify(line)).join("\n"));
        }
        throw new Error(`Unexpected URL: ${url}`);
    };
    t.after(() => { globalThis.fetch = originalFetch; });

    Object.assign(state, createInitialState(), {
        manifest: {
            id: "wgs-extract", displayName: "WGS Extract", pages: [],
            prerequisites: {
                command: { executable: "wgsextract", arguments: ["tools", "needs", "--report-json", "--"] },
                executables: { wgsextract: [] },
                kindLabels: { annotation: "%{name} annotation data" },
            },
        },
        labels: { ...state.labels, prerequisitesInstallTitleFormat: "Install %{name}" },
    });

    const events = [];
    const controller = createGenePrerequisitesController({
        onChecking: () => {},
        onPending: (pending) => events.push({ kind: "pending", pending }),
        onInstallStart: (title) => events.push({ kind: "installStart", title }),
        onInstallOutput: (text) => events.push({ kind: "installOutput", text }),
        onInstallEnd: (succeeded) => events.push({ kind: "installEnd", succeeded }),
        onProblem: (problem) => events.push({ kind: "problem", problem }),
        onReady: (inputs) => events.push({ kind: "ready", inputs }),
    });
    const asked = { gene: "BRCA1", alignment: "", vcf: "", minDepth: null };

    // Hold back when missing, then Cancel.
    await controller.run(asked);
    assert.deepEqual(controller.pending?.missing, [geneMap]);
    assert.equal(controller.pending?.stillMissing, false);
    controller.cancel();
    assert.equal(controller.pending, null);
    assert.equal(events.some((event) => event.kind === "ready"), false);

    // Continue while still missing stays open with stillMissing; Continue once installed runs.
    await controller.run(asked);
    await controller.continue();
    assert.equal(controller.pending?.stillMissing, true);
    missing.current = [];
    await controller.continue();
    assert.equal(controller.pending, null);
    assert.equal(events.filter((event) => event.kind === "ready").length, 1);

    // Install and Continue installs via stream and then loads the gene.
    missing.current = [geneMap];
    await controller.run(asked);
    await controller.install();
    assert.equal(controller.pending, null);
    assert.equal(requests.some((request) => request.url === "/api/gene/prerequisites/install/stream" && request.body.id === "gene-map"), true);
    assert.equal(events.some((event) => event.kind === "installOutput" && event.text.includes("Downloading")), true);
    assert.equal(events.filter((event) => event.kind === "ready").length, 2);
});

test("the shipped Gene page sidebar item renders its icon and keeps the label on one line", async () => {
    const iconMap = parseIconMapToml(await readFile(new URL("../../examples/WGSExtract/iconmap.toml", import.meta.url), "utf8"));
    Object.assign(state, createInitialState(), {
        manifest: { id: "wgs-extract", displayName: "WGS Extract", pages: [] },
        labels: { ...state.labels, geneTitle: "Gene page", viewerTitle: "Genome viewer" },
        iconMap,
    });
    const nav = renderNavigation();
    assert.match(nav, /data-gene-page-open><span class="nav-icon" aria-hidden="true">[\s\S]*?class="wgse-icon"[\s\S]*?<\/span><span>Gene page<\/span><\/button>/);
    const css = await readFile(new URL("../web/styles.css", import.meta.url), "utf8");
    assert.match(css, /\[data-gene-page-open\][^{]*\{[^}]*white-space:\s*nowrap/);
});

test("the sidebar groups pages by file type, then Explore, with the viewers first in Explore even in Basic", async () => {
    // Owner's reorganization: Explore lists Genome Viewer, Gene Page and Workflows (which holds Gene Region BED), in that order; Basic
    // hides Workflows but keeps the heading. A page with no Basic cards (showWhenEmpty) stays listed in Basic.
    const advancedCard = [{ id: "card", title: "Card", advancedOnly: true, actions: [{ id: "go", title: "Go" }] }];
    const basicCard = [{ id: "card", title: "Card", actions: [{ id: "go", title: "Go" }] }];
    const pages = [
        { id: "fastq", title: "Analyze & Report", headerTitle: "FASTQ: Analyze & Report", sidebarGroup: "FASTQ", sections: basicCard },
        { id: "extract-fastq", title: "Extract & Transform", headerTitle: "FASTQ: Extract & Transform", sidebarGroup: "FASTQ", sections: basicCard },
        { id: "extract-raw", title: "Extract & Transform", sidebarGroup: "RAW", showWhenEmpty: true, sections: advancedCard },
        { id: "workflows", title: "Workflows", sidebarGroup: "Explore", advancedOnly: true, viewerNavigationBefore: true, sections: advancedCard },
        { id: "settings", title: "Settings", sidebarPlacement: "bottom", sections: basicCard },
    ];
    const items = (uiMode) => {
        Object.assign(state, createInitialState(), {
            manifest: { id: "wgs-extract", displayName: "WGS Extract", pages },
            labels: { ...state.labels, geneTitle: "Gene page", viewerTitle: "Genome viewer" },
            uiMode,
        });
        const primary = /<div class="nav-primary">([\s\S]*?)<\/div>\s*<div class="nav-bottom">/.exec(renderNavigation())[1];
        return [...primary.matchAll(/<h2>([^<]*)<\/h2>|<button[^>]*>[\s\S]*?<span>([^<]*)<\/span>\s*<\/button>/g)].map(([, heading, item]) => heading ? `# ${heading}` : item);
    };
    assert.deepEqual(items("basic"), ["# FASTQ", "Analyze &amp; Report", "Extract &amp; Transform", "# RAW", "Extract &amp; Transform", "# Explore", "Genome viewer", "Gene page"]);
    assert.deepEqual(items("advanced"), ["# FASTQ", "Analyze &amp; Report", "Extract &amp; Transform", "# RAW", "Extract &amp; Transform", "# Explore", "Genome viewer", "Gene page", "Workflows"]);

    const { renderPage } = await import("../dist/web/src/client/view/page.js");
    assert.match(renderPage(pages[1]), /<h2>[\s\S]*FASTQ: Extract &amp; Transform[\s\S]*?<\/h2>/, "the page heading names its group");
});
