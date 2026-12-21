import assert from "node:assert/strict";
import test from "node:test";

globalThis.window = { innerHeight: 900 };
// Node can expose a localStorage without getItem; stub it like settings-list-cache does.
globalThis.localStorage = { getItem() { return null; }, setItem() {} };
globalThis.document = { querySelector: () => null };
globalThis.requestAnimationFrame = () => 1;
const { lazyFeature } = await import("../dist/web/src/client/lazy-feature.js");
const { state, createInitialState } = await import("../dist/web/src/client/state.js");
const { beginBundleSwitch, completeBundleInstall } = await import("../dist/web/src/client/operations-state.js");

function deferred() {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    return { promise, resolve, reject };
}

test.beforeEach(() => { Object.assign(state, createInitialState()); });

test("lazyFeature shares pending imports, retains the loaded module and closes synchronously", async () => {
    const loading = deferred();
    let loads = 0;
    const closed = [];
    const opened = [];
    const module = { name: "feature" };
    const feature = lazyFeature(() => { loads++; return loading.promise; }, (value) => closed.push(value));
    feature.close();
    assert.equal(loads, 0);
    const first = feature.run((value) => { opened.push(value); });
    const second = feature.run((value) => { opened.push(value); });
    assert.equal(loads, 1);
    assert.deepEqual(opened, []);
    loading.resolve(module);
    await Promise.all([first, second]);
    assert.deepEqual(opened, [module, module]);
    await feature.run((value) => { opened.push(value); });
    assert.equal(loads, 1);
    feature.close();
    assert.deepEqual(closed, [module]);
});

test("lazyFeature can try the loader again after rejection without an unhandled promise", async () => {
    let loads = 0;
    let opened = 0;
    const feature = lazyFeature(async () => {
        if (++loads === 1) throw new Error("chunk unavailable");
        return {};
    }, () => {});
    await feature.run(() => { opened++; });
    assert.equal(opened, 0);
    assert.match(state.terminalEntries.at(-1).body, /chunk unavailable/);
    assert.equal(state.isTerminalVisible, true);
    await feature.run(() => { opened++; });
    assert.equal(loads, 2);
    assert.equal(opened, 1);
});

for (const outcome of ["resolve", "reject"]) {
    for (const invalidate of ["close", "bundle switch"]) {
        test(`lazyFeature discards a stale ${outcome} after ${invalidate}`, async () => {
            const loading = deferred();
            let opened = 0;
            const feature = lazyFeature(() => loading.promise, () => {});
            const opening = feature.run(() => { opened++; });
            if (invalidate === "close") feature.close();
            else {
                const guard = beginBundleSwitch();
                guard.commit();
                state.bundleGeneration++;
                completeBundleInstall();
                guard.finish(true);
            }
            if (outcome === "resolve") loading.resolve({});
            else loading.reject(new Error("stale chunk error"));
            await opening;
            assert.equal(opened, 0);
            assert.equal(state.terminalEntries.length, 0);
            assert.equal(state.isTerminalVisible, false);
        });
    }
}
