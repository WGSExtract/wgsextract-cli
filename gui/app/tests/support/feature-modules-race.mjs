import assert from "node:assert/strict";
import { registerHooks } from "node:module";

// Only the DOM is substituted: both overlays and their app-lock operations run
// unchanged. Each subprocess starts with a cold module cache.
class Element extends EventTarget {
    style = { display: "" };
    dataset = {};
    attributes = new Map();
    children = [];
    parent = null;
    inert = false;
    get isConnected() { return this === document.body || Boolean(this.parent?.isConnected); }
    setAttribute(name, value) { this.attributes.set(name, value); }
    getAttribute(name) { return this.attributes.get(name) ?? null; }
    removeAttribute(name) { this.attributes.delete(name); }
    append(...children) {
        for (const child of children) {
            child.parent = this;
            this.children.push(child);
        }
    }
    remove() {
        this.parent.children = this.parent.children.filter(child => child !== this);
        this.parent = null;
    }
    focus() { document.activeElement = this; }
    set innerHTML(html) {
        // The gene form only needs its named elements and event listeners here.
        for (const [, attributes] of html.matchAll(/<[\w-]+\s+([^>]+)>/g)) {
            const child = new Element();
            for (const [, name, value] of attributes.matchAll(/(id|data-[\w-]+)(?:="([^"]*)")?/g)) {
                child.setAttribute(name, value ?? "");
            }
            this.append(child);
        }
    }
    querySelector(selector) {
        const matches = child => selector.startsWith("#")
            ? child.getAttribute("id") === selector.slice(1)
            : child.attributes.has(selector.slice(1, -1));
        return this.children.find(matches) ?? null;
    }
}

globalThis.window = Object.assign(new EventTarget(), { innerHeight: 900 });
globalThis.document = {
    body: new Element(),
    createElement: () => new Element(),
    querySelector: selector => selector === "#app" ? app : null,
};
globalThis.requestAnimationFrame = () => 1;
const app = new Element();
document.body.append(app);
const opener = new Element();
app.append(opener);

function deferred() {
    let resolve;
    const promise = new Promise(yes => { resolve = yes; });
    return { promise, resolve };
}
const chunks = { gene: "gene-page.js", viewer: "genome-viewer-launcher.js" };
globalThis.featureLoads = Object.fromEntries(Object.values(chunks).map(chunk => [chunk, deferred()]));
const client = new URL("../../dist/web/src/client/", import.meta.url);
const hooks = registerHooks({ load(url, context, next) {
    const result = next(url, context);
    const chunk = Object.values(chunks).find(name => url === new URL(name, client).href);
    if (!chunk) return result;
    return { ...result, source: `await globalThis.featureLoads[${JSON.stringify(chunk)}].promise;\n${result.source}` };
}});
const features = await import(new URL("feature-modules.js", client));
const { state } = await import(new URL("state.js", client));
const open = {
    gene: () => features.openGenePage(opener),
    viewer: () => features.openGenomeViewer("en", {}, opener),
};
const close = { gene: features.closeGenePage, viewer: features.closeGenomeViewer };
const release = name => featureLoads[chunks[name]].resolve();
const shells = () => document.body.children.filter(child => child !== app).map(child => child.className);
function assertLocked(element, locked) {
    assert.equal(element.inert, locked, "overlay host inert lock");
    assert.equal(element.style.display, locked ? "none" : "", "overlay host display");
    assert.equal(element.getAttribute("aria-hidden"), locked ? "true" : null, "overlay host accessibility");
    assert.deepEqual(state.terminalEntries, [], "real overlay code must open without errors");
}

const [first, resolution] = process.argv.slice(2);
if (first === "hosted") {
    const gene = open.gene();
    release("gene");
    await gene;
    const host = document.body.children.find(child => child.className === "gene-page-shell");
    assert.ok(host);
    const viewer = features.openGenomeViewer("en", {}, opener, "", "", { host });
    assert.deepEqual(shells(), ["gene-page-shell"]);
    assertLocked(app, true);
    assertLocked(host, false);
    if (resolution === "detached") {
        close.gene();
        release("viewer");
        await viewer;
        assert.deepEqual(shells(), []);
        assertLocked(app, false);
    } else {
        release("viewer");
        await viewer;
        assert.deepEqual(shells(), ["gene-page-shell", "genome-viewer-shell"]);
        assertLocked(app, true);
        assertLocked(host, true);
        close.viewer();
        assert.deepEqual(shells(), ["gene-page-shell"]);
        assertLocked(app, true);
        assertLocked(host, false);
        close.gene();
        assert.deepEqual(shells(), []);
        assertLocked(app, false);
    }
} else {
    const last = first === "gene" ? "viewer" : "gene";
    const pending = { [first]: open[first](), [last]: open[last]() };
    assert.deepEqual(shells(), []);
    const expected = last === "gene" ? "gene-page-shell" : "genome-viewer-shell";
    for (const name of resolution === "earlier-last" ? [last, first] : [first, last]) {
        release(name);
        await pending[name];
        assert.deepEqual(shells(), name === first && resolution === "earlier-first" ? [] : [expected]);
    }
    assertLocked(app, true);
    close[first]();
    assert.deepEqual(shells(), [expected]);
    assertLocked(app, true);
    close[last]();
    assert.deepEqual(shells(), []);
    assertLocked(app, false);
}
hooks.deregister();
