import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { link, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { disabledReason, hydrateRows, isActionVisible, rowContext, rowMatchesFilter } from "../dist/shared/rendering.js";
import { runDataSource } from "../dist/web/src/server/action-runner.js";
import { validateDataSource } from "../dist/web/src/server/manifest-validation.js";

// The WGSExtract bundle's Tools page: `wgsextract --json deps list` mapped to a table
// whose rows offer Install, Uninstall, or "Not available" in their place.
const { items, toolStatus } = await import("../../examples/WGSExtract/transforms/tools.mjs");

const bundleRoot = path.resolve(fileURLToPath(new URL("../../examples/WGSExtract", import.meta.url)));
const page = JSON.parse(readFileSync(path.join(bundleRoot, "pages", "tools.json"), "utf8"));
const control = page.sections[0].controls[0];

function tool(fields) {
    return {
        path: null, runtime: null, version: null, alt_env: null, group: "optional", status: "missing",
        environment: null, environment_tools: [], can_install: false, can_uninstall: false, preinstalled: false, note: null, ...fields,
    };
}

const depsList = {
    schema: "wgsextract.result/1",
    details: {
        tools: [
            tool({ name: "samtools", group: "mandatory", status: "installed", path: "/env/bin/samtools", runtime: "pixi", version: "samtools 1.24", download_size: "~354 MB" }),
            tool({ name: "fastp", status: "installed", path: "/env/bin/fastp", runtime: "pixi", version: "fastp 1.4.0", preinstalled: true, download_size: "~354 MB" }),
            tool({ name: "gatk", environment: "gatk", environment_tools: ["gatk"], can_install: true, download_size: "~583 MB" }),
            tool({
                name: "sniffles", status: "installed", path: "pixi run -e pacbio sniffles", runtime: "pixi", alt_env: "pacbio",
                version: "Sniffles2 2.6", environment: "pacbio", environment_tools: ["pbmm2", "pbsv", "sniffles"], can_uninstall: true,
            }),
            tool({ name: "plink2", note: "Download PLINK 2 for your system." }),
            tool({
                name: "dorado", environment: "jartools", environment_tools: ["dorado"], can_install: true,
                license_acceptance_required: true, note: "Downloads the official dorado 2.2.0 release (~2.8 GB).",
                license: { name: "Example Public License 2.0", terms: "research use only", url: "https://example.org/LICENCE" },
            }),
            tool({ name: "sambamba", status: "unavailable", note: "sambamba isn't available on Windows: only Linux uses it." }),
        ],
    },
};

/** Each row's offered row actions, as [action id, why it's disabled or ""]. */
async function offered() {
    const rows = hydrateRows({ ...control, items: (await items(depsList)).items });
    return Object.fromEntries(rows.map((row) => {
        const context = rowContext({}, row);
        const actions = control.rowActions
            .filter((action) => isActionVisible(action, context))
            .map((action) => [action.id, disabledReason(action, context) ?? ""]);
        return [row.id, actions];
    }));
}

test("the Tools table offers Install, Uninstall or Not available as the CLI says", async () => {
    assert.deepEqual(await offered(), {
        samtools: [],
        fastp: [],
        gatk: [["tool-install", ""]],
        sniffles: [["tool-uninstall", ""]],
        plink2: [["tool-manual", "Download PLINK 2 for your system."]],
        dorado: [["tool-install-licensed", ""]],
        sambamba: [["tool-unavailable", "sambamba isn't available on Windows: only Linux uses it."]],
    });
});

test("each Tools row shows its status, whether it is mandatory, and where it comes from", async () => {
    const rows = Object.fromEntries((await items(depsList)).items.map((row) => [row.id, row]));

    assert.equal(rows.samtools.status, "installed");
    assert.deepEqual(rows.samtools.tags.map((tag) => tag.id), ["mandatory"]);
    // Shipped with the CLI and not removable on its own.
    assert.deepEqual(rows.fastp.tags.map((tag) => tag.title), ["pre-installed"]);
    assert.deepEqual(rows.gatk.tags.map((tag) => tag.title), ["optional"]);
    assert.equal(rows.samtools.values.details, "samtools 1.24");
    assert.equal(rows.fastp.values.environment, "default");
    assert.equal(rows.samtools.values.size, "~354 MB");
    assert.equal(rows.gatk.values.size, "~583 MB");
    assert.equal(rows.sambamba.values.size, "");
    assert.equal(rows.sambamba.values.details, "sambamba isn't available on Windows: only Linux uses it.");
    // The uninstall confirmation names every tool the environment takes with it.
    assert.equal(rows.sniffles.values.environmentTools, "pbmm2, pbsv, sniffles");
    for (const row of Object.values(rows)) {
        assert.match(row.tooltip, /Source: https?:\/\//, `${row.id} tooltip missing Source URL`);
        assert.match(row.tooltip, /Organization: .+/, `${row.id} tooltip missing Organization`);
        assert.match(row.tooltip, /License: .+/, `${row.id} tooltip missing License`);
    }
    assert.match(rows.samtools.tooltip, /Installed path: \/env\/bin\/samtools/);
    // The note already shows in the row's details column, so the tooltip leaves it out.
    assert.doesNotMatch(rows.plink2.tooltip, /Note:/);
    assert.equal(rows.plink2.values.details, "Download PLINK 2 for your system.");
});

test("a missing mandatory or pre-installed tool isn't hidden with the installed ones", async () => {
    const tags = Object.fromEntries((await items({ details: { tools: [
        tool({ name: "samtools", group: "mandatory", status: "missing" }),
        tool({ name: "bcftools", group: "mandatory", status: "installed", path: "/env/bin/bcftools" }),
        tool({ name: "minimap2", status: "missing", preinstalled: true }),
        tool({ name: "fastp", status: "installed", path: "/env/bin/fastp", preinstalled: true }),
    ] } })).items.map((row) => [row.id, row.tags[0]]));

    assert.deepEqual(Object.fromEntries(Object.entries(tags).map(([name, tag]) => [name, tag.id])), {
        samtools: "mandatory-missing", bcftools: "mandatory", minimap2: "pre-installed-missing", fastp: "pre-installed",
    });
    assert.equal(tags.samtools.title, "mandatory");
    assert.equal(tags.minimap2.title, "pre-installed");
});

test("Tools rows carry the commands that use each tool, and the page hides mandatory and pre-installed by default", async () => {
    const rows = (await items({ details: { tools: [tool({ name: "discvrseq", used_by: ["vcf variantqc"] }), tool({ name: "tar" })] } })).items;
    assert.deepEqual(rows.map((row) => row.values.usedBy), ["vcf variantqc", ""]);
    assert.equal(control.rowCommandsValue, "usedBy");
    assert.equal(control.rowTemplate.values.usedBy, "{{usedBy}}");
    assert.deepEqual(control.hideRows.tags, ["mandatory", "pre-installed"]);
    assert.equal(control.hideRows.checked, true);
});

test("the Tools page shows the computer the CLI runs on, from deps list's host", async () => {
    const host = {
        os: "Windows 11 (10.0.26300)", architecture: "x64", cpu_threads: 16, cpu_cores: 8,
        memory_total: 64 * 1024 ** 3, memory_available: 40 * 1024 ** 3,
        disks: [{ used_for: ["workspace", "temporary files"], free: 2.5 * 1024 ** 4, total: 4 * 1024 ** 4 }],
    };
    const prevAppDir = process.env.WGSEXTRACT_APP_DIR;
    delete process.env.WGSEXTRACT_APP_DIR;
    try {
        assert.deepEqual((await items({ details: { tools: [], host } })).facts, [
            { label: "Operating system", value: "Windows 11 (10.0.26300)" },
            { label: "Architecture", value: "x64" },
            { label: "CPU", value: "8 cores, 16 threads" },
            { label: "Memory", value: "64.0 GiB total, 40.0 GiB available" },
            { label: "Free disk", value: "2.50 TiB of 4.00 TiB (workspace, temporary files)" },
        ]);
        assert.deepEqual((await items({ details: { tools: [] } })).facts, []);
    } finally {
        if (prevAppDir !== undefined) process.env.WGSEXTRACT_APP_DIR = prevAppDir;
    }
});

test("a tool whose licence must be accepted installs only after a confirmation that names it", async () => {
    const install = control.rowActions.find((action) => action.id === "tool-install-licensed");
    const row = (await items(depsList)).items.find((item) => item.id === "dorado");

    assert.deepEqual(install.command.arguments.slice(-2), ["{{row.tool}}", "--accept-license"]);
    assert.ok(install.confirm?.message);
    assert.deepEqual(
        [row.values.license, row.values.licenseTerms, row.values.licenseUrl],
        ["Example Public License 2.0", "research use only", "https://example.org/LICENCE"],
    );
});

test("Tools displays wgse-deepvariant as deepvariant-WGSE and run_deepvariant as deepvariant while keeping CLI tool IDs", async () => {
    const rows = (await items({ details: { tools: [
        tool({ name: "wgse-deepvariant", status: "missing", can_install: true, environment: "deepvariant" }),
        tool({ name: "run_deepvariant", status: "missing", note: "Install Docker DeepVariant." }),
    ] } })).items;
    assert.deepEqual(rows.map((row) => [row.id, row.values.name, row.values.tool]), [
        ["run_deepvariant", "deepvariant", "run_deepvariant"],
        ["wgse-deepvariant", "deepvariant-WGSE", "wgse-deepvariant"],
    ]);
});

test("Tools rows list WGSExtract-cli first, then mandatory, pre-installed (including host-installed non-removable tools), then all optional alphabetically", async () => {
    const rows = (await items({ details: { tools: [
        tool({ name: "sambamba", status: "unavailable" }),
        tool({ name: "plink2" }),
        tool({ name: "Gatk", status: "installed", path: "pixi run -e gatk gatk", environment: "gatk", can_uninstall: true }),
        tool({ name: "minimap2", status: "installed", path: "/env/bin/minimap2", preinstalled: true }),
        tool({ name: "java", status: "installed", path: "/usr/bin/java", runtime: "native" }),
        tool({ name: "multiqc", status: "installed", path: "/usr/local/bin/multiqc", runtime: "native", environment: "multiqc" }),
        tool({ name: "bcftools", group: "mandatory", status: "installed", path: "/env/bin/bcftools" }),
        tool({ name: "WGSExtract-cli", group: "mandatory", status: "installed", path: "/env/bin/wgsextract", runtime: "pixi", version: "wgsextract 0.12.0" }),
        tool({ name: "delly" }),
        tool({ name: "abc", status: "installed", path: "pixi run -e abc abc", environment: "abc", can_uninstall: true }),
        tool({ name: "bwa-mem3", status: "unavailable" }),
    ] } })).items;

    assert.deepEqual(rows.map((row) => row.id), [
        "WGSExtract-cli", "bcftools",
        "java", "minimap2", "multiqc",
        "abc", "bwa-mem3", "delly", "Gatk", "plink2", "sambamba",
    ]);
    assert.equal(rows[0].status, "installed");
    assert.deepEqual(rows[0].tags.map((tag) => tag.id), ["mandatory"]);
    assert.equal(rows[0].values.details, "wgsextract 0.12.0");
    assert.equal(rows[0].values.environment, "default");
    assert.equal(rows[0].values.action, "");
    assert.match(rows[0].tooltip, /Settings: Setup/);
    assert.deepEqual(rows[2].tags.map((tag) => tag.id), ["pre-installed"]);
    assert.deepEqual(rows[4].tags.map((tag) => tag.id), ["pre-installed"]);
});

test("a table's keyword filter keeps rows holding every typed word, in any case", () => {
    const text = "java17 openjdk 17.0.21 optional installed";
    assert.ok(rowMatchesFilter(text, ""));
    assert.ok(rowMatchesFilter(text, "  OpenJDK   installed "));
    assert.ok(!rowMatchesFilter(text, "openjdk missing"));
});

test("the Tools table needs deps list's tool rows", async () => {
    await assert.rejects(() => items({ details: {} }), /no tool list/);
});

test("Tools storage sums Pixi envs (deduping hardlinks), manifest-path commands, and managed jartools without double-counting", async (t) => {
    const output = path.resolve("../out/tests");
    await mkdir(output, { recursive: true });
    const tempRoot = await mkdtemp(path.join(output, "tools storage "));
    t.after(() => rm(tempRoot, { force: true, recursive: true }));

    const defaultEnv = path.join(tempRoot, ".pixi", "envs", "default");
    const gatkEnv = path.join(tempRoot, ".pixi", "envs", "gatk");
    const jarDir = path.join(tempRoot, "reference", "jartools");
    const doradoDir = path.join(jarDir, "dorado", "bin");
    await mkdir(path.join(defaultEnv, "bin"), { recursive: true });
    await mkdir(path.join(gatkEnv, "bin"), { recursive: true });
    await mkdir(doradoDir, { recursive: true });

    const sharedLib = path.join(defaultEnv, "bin", "shared.so");
    await writeFile(sharedLib, Buffer.alloc(4096));
    await link(sharedLib, path.join(gatkEnv, "bin", "shared.so"));
    await writeFile(path.join(gatkEnv, "bin", "gatk.bin"), Buffer.alloc(2048));
    const discvrJar = path.join(jarDir, "DISCVRSeq-1.0.jar");
    await writeFile(discvrJar, Buffer.alloc(1024));
    const doradoBin = path.join(doradoDir, "dorado");
    await writeFile(doradoBin, Buffer.alloc(3072));

    const manifestPath = path.join(tempRoot, "pixi.toml");
    // Host-installed binary outside jartools must NOT walk its parent /bin prefix.
    const hostPrefix = path.join(tempRoot, "fake-usr-local");
    await mkdir(path.join(hostPrefix, "bin"), { recursive: true });
    await writeFile(path.join(hostPrefix, "huge.bin"), Buffer.alloc(100_000));
    const hostDorado = path.join(hostPrefix, "bin", "dorado");
    await writeFile(hostDorado, Buffer.alloc(512));

    const prevAppDir = process.env.WGSEXTRACT_APP_DIR;
    process.env.WGSEXTRACT_APP_DIR = tempRoot;
    try {
        const payload = await items({
            details: {
                tools: [
                    tool({ name: "gatk", status: "installed", path: `pixi run --manifest-path "${manifestPath}" -e gatk gatk`, environment: "gatk" }),
                    tool({ name: "discvrseq", status: "installed", path: `/usr/bin/java -jar "${discvrJar}"`, environment: "jartools" }),
                    tool({ name: "dorado", status: "installed", path: doradoBin, environment: "jartools" }),
                    tool({ name: "plink2", status: "installed", path: hostDorado, environment: "jartools" }),
                ],
            },
        });
        // 4096 (hardlink counted once in default) + 2048 (gatk) + 1024 (DISCVRSeq.jar) + 3072 (dorado) = 10240 bytes = 10.0 KB
        assert.deepEqual(payload.facts, [{ label: "Tools storage", value: "10.0 KB (default: 4.0 KB, optional: 6.0 KB)" }]);
    } finally {
        if (prevAppDir !== undefined) process.env.WGSEXTRACT_APP_DIR = prevAppDir;
        else delete process.env.WGSEXTRACT_APP_DIR;
    }
});

test("a data source runs within its declared timeoutSeconds, else 15 seconds", async () => {
    const timeouts = [];
    const runProcess = async (_executable, _args, options) => {
        timeouts.push(options.timeoutMs);
        return { exitCode: 0, stdout: JSON.stringify(depsList), stderr: "" };
    };

    await runDataSource(control.dataSource, {}, bundleRoot, runProcess);
    await runDataSource({ ...control.dataSource, timeoutSeconds: undefined }, {}, bundleRoot, runProcess);

    assert.deepEqual(timeouts, [300_000, 15_000]);
});

test("a bundle's data source timeoutSeconds must be a positive number", () => {
    for (const timeoutSeconds of [0, -5, "300"]) {
        assert.throws(() => validateDataSource({ path: "scripts/list.sh", timeoutSeconds }, "dataSource"), /timeoutSeconds/);
    }
    assert.doesNotThrow(() => validateDataSource({ path: "scripts/list.sh", timeoutSeconds: 300 }, "dataSource"));
});

test("the published page schema allows every key the Tools page's data source uses", () => {
    const schema = JSON.parse(readFileSync(path.join(bundleRoot, "..", "..", "devdocs", "schema", "page.schema.json"), "utf8"));
    const allowed = Object.keys(schema.$defs.dataSource.properties);

    assert.deepEqual(Object.keys(control.dataSource).filter((key) => !allowed.includes(key)), []);
    assert.deepEqual(schema.$defs.dataSource.properties.timeoutSeconds, {
        type: "number", exclusiveMinimum: 0, description: schema.$defs.dataSource.properties.timeoutSeconds.description,
    });
});

test("toolStatus gives the Variant Calling matrix each tool's status, installability and the CLI's note", () => {
    const { tools } = toolStatus(depsList);
    assert.deepEqual(tools.sniffles, { status: "installed", canInstall: false, note: "" });
    assert.deepEqual(tools.gatk, { status: "missing", canInstall: true, note: "" });
    assert.match(tools.sambamba.note, /isn't available on Windows/);
    assert.equal(tools.sambamba.status, "unavailable");
    assert.throws(() => toolStatus({ details: {} }), /no tool list/);
});
