import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";

const client = new URL("../dist/web/src/client/", import.meta.url);

test("Classic startup and first-paint events do not import optional overlays", () => {
    // Parse emitted ESM with Node's own parser, without executing the app or
    // confusing type-only/dynamic imports with the static startup graph.
    const script = `
        import { readFile } from "node:fs/promises";
        import { SourceTextModule } from "node:vm";
        const seen = new Set();
        async function visit(url) {
            if (seen.has(url.href)) return;
            seen.add(url.href);
            const module = new SourceTextModule(await readFile(url, "utf8"));
            for (const name of module.dependencySpecifiers) await visit(new URL(name, url));
        }
        await visit(new URL("app.js", ${JSON.stringify(client.href)}));
        await visit(new URL("events.js", ${JSON.stringify(client.href)}));
        console.log(JSON.stringify([...seen]));
    `;
    const result = spawnSync(process.execPath, ["--experimental-vm-modules", "--input-type=module", "-e", script], { encoding: "utf8", timeout: 20_000 });
    assert.equal(result.status, 0, result.stderr);
    const modules = new Set(JSON.parse(result.stdout));
    for (const name of ["gene-page.js", "gene-page-view.js", "gene-iobio.js", "genome-viewer-launcher.js", "genome-viewer-remote.js", "result-card-dialog.js"]) {
        assert.equal(modules.has(new URL(name, client).href), false, `${name} is still on the startup path`);
    }
});

for (const [chunk, open, close, args] of [
    ["gene-page.js", "openGenePage", "closeGenePage", "{}"],
    ["genome-viewer-launcher.js", "openGenomeViewer", "closeGenomeViewer", '"en", {}, {}'],
    ["result-card-dialog.js", "openResultCard", "closeResultCard", '"/result.card.html", {}'],
]) {
    test(`Classic survives a failed ${chunk} import and reports the error`, () => {
        // An actual module-load failure, not a rejected API request. An eager import
        // breaks result-events before it can bind any of the app's controls.
        const script = `
            import assert from "node:assert/strict";
            import { registerHooks } from "node:module";
            globalThis.window = { innerHeight: 900 };
            // Node can expose a localStorage without getItem; stub it like settings-list-cache does.
            globalThis.localStorage = { getItem() { return null; }, setItem() {} };
            globalThis.document = { querySelector: () => null };
            globalThis.requestAnimationFrame = () => 1;
            let loads = 0;
            const hooks = registerHooks({ load(url, context, next) {
                if (url === ${JSON.stringify(new URL(chunk, client).href)}) {
                    loads++;
                    throw new Error("Feature chunk unavailable");
                }
                return next(url, context);
            }});
            await assert.doesNotReject(import(${JSON.stringify(new URL("result-events.js", client).href)}));
            assert.equal(loads, 0, "binding controls must not fetch feature code");
            const features = await import(${JSON.stringify(new URL("feature-modules.js", client).href)});
            const { state } = await import(${JSON.stringify(new URL("state.js", client).href)});
            features.${close}();
            assert.equal(loads, 0, "closing an unused feature must not fetch it");
            await features.${open}(${args});
            assert.equal(loads, 1);
            assert.equal(state.terminalEntries.at(-1).kind, "error");
            assert.match(state.terminalEntries.at(-1).body, /Feature chunk unavailable/);
            assert.equal(state.isTerminalVisible, true);
            hooks.deregister();
        `;
        const result = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
            cwd: fileURLToPath(new URL("..", import.meta.url)), encoding: "utf8", timeout: 20_000,
        });
        assert.equal(result.status, 0, result.stderr || result.stdout);
    });
}

for (const first of ["gene", "viewer"]) {
    for (const resolution of ["earlier-last", "earlier-first"]) {
        test(`Classic root overlay navigation supersedes pending ${first} (${resolution} import)`, () => {
            const result = spawnSync(process.execPath, [
                fileURLToPath(new URL("./support/feature-modules-race.mjs", import.meta.url)), first, resolution,
            ], { encoding: "utf8", timeout: 20_000 });
            assert.equal(result.status, 0, result.stderr || result.stdout);
        });
    }
}

for (const host of ["connected", "detached"]) {
    test(`Classic hosted viewer preserves the gene page and its root lock (${host} host)`, () => {
        const result = spawnSync(process.execPath, [
            fileURLToPath(new URL("./support/feature-modules-race.mjs", import.meta.url)), "hosted", host,
        ], { encoding: "utf8", timeout: 20_000 });
        assert.equal(result.status, 0, result.stderr || result.stdout);
    });
}

test("lazy feature entry points preserve arguments, close loaded overlays, and ignore a detached gene host", () => {
    const script = `
        import assert from "node:assert/strict";
        import { registerHooks } from "node:module";
        globalThis.window = { innerHeight: 900 };
        // Node can expose a localStorage without getItem; stub it like settings-list-cache does.
        globalThis.localStorage = { getItem() { return null; }, setItem() {} };
        globalThis.document = { querySelector: () => null };
        globalThis.featureCalls = [];
        const exports = {
            "gene-page.js": ["openGenePage", "closeGenePage"],
            "genome-viewer-launcher.js": ["openGenomeViewer", "closeGenomeViewer"],
            "result-card-dialog.js": ["openResultCard", "openHistoryResultCard", "closeResultCard"],
        };
        const loads = [];
        const hooks = registerHooks({ load(url, context, next) {
            const names = exports[url.split("/").at(-1)];
            if (!names) return next(url, context);
            loads.push(url);
            return { format: "module", shortCircuit: true, source: names.map(name =>
                'export function ' + name + '(...args) { globalThis.featureCalls.push({ name: ' + JSON.stringify(name) + ', args }); }'
            ).join("\\n") };
        }});
        const feature = await import(${JSON.stringify(new URL("feature-modules.js", client).href)});
        assert.equal(loads.length, 0);
        const host = { isConnected: true };
        const opener = {};
        const labels = {};
        const options = { host, extraTracks: ["/extra.vcf.gz"], selectionLabel: "selection", build: "hg38" };
        const viewerArgs = ["en", labels, opener, "/input.bam", "chr1:1-10", options];
        const pending = feature.openGenomeViewer(...viewerArgs);
        host.isConnected = false;
        await pending;
        assert.deepEqual(featureCalls, [], "a closed gene page must not open a viewer later");
        host.isConnected = true;
        await feature.openGenomeViewer(...viewerArgs);
        assert.deepEqual(featureCalls.pop(), { name: "openGenomeViewer", args: viewerArgs });
        await feature.openGenePage(opener);
        assert.deepEqual(featureCalls.pop(), { name: "openGenePage", args: [opener] });
        const rerun = { onRerun() {} };
        await feature.openResultCard("/result.card.html", labels, rerun);
        assert.deepEqual(featureCalls.pop(), { name: "openResultCard", args: ["/result.card.html", labels, rerun] });
        await feature.openHistoryResultCard("job-id", labels);
        assert.deepEqual(featureCalls.pop(), { name: "openHistoryResultCard", args: ["job-id", labels] });
        feature.closeGenePage();
        feature.closeGenomeViewer();
        feature.closeResultCard();
        assert.deepEqual(featureCalls.map(call => call.name), ["closeGenePage", "closeGenomeViewer", "closeResultCard"]);
        assert.equal(loads.length, 3, "each module loads once");
        hooks.deregister();
    `;
    const result = spawnSync(process.execPath, ["--input-type=module", "-e", script], { encoding: "utf8", timeout: 20_000 });
    assert.equal(result.status, 0, result.stderr || result.stdout);
});
