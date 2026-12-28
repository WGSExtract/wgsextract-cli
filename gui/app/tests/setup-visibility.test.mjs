import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = { getItem() { return null; }, setItem() {} };
globalThis.window = { innerHeight: 900 };
class VisibilityDocument extends EventTarget {
  hidden = false;
  querySelector() { return null; }
  show(visible) { this.hidden = !visible; this.dispatchEvent(new Event("visibilitychange")); }
}
globalThis.document = new VisibilityDocument();
const { state, createInitialState } = await import("../dist/web/src/client/state.js");
const { runSetup } = await import("../dist/web/src/client/operations-setup.js");

for (const initiallyHidden of [false, true]) {
  test(`#2914 setup display timer pauses while hidden (initially hidden: ${initiallyHidden}) without pausing events`, async (t) => {
    Object.assign(state, createInitialState(), { manifest: { pages: [] }, cliRuntimeError: "Run Setup again", labels: { setupTitle: "Setup" } });
    const doc = new VisibilityDocument();
    doc.hidden = initiallyHidden;
    t.mock.property(globalThis, "document", doc);
    t.mock.timers.enable({ apis: ["Date", "setInterval"], now: 100000 });
    let wakeups = 0;
    const interval = globalThis.setInterval;
    t.mock.method(globalThis, "setInterval", (callback, delay) => interval(() => { wakeups++; callback(); }, delay));
    let stream;
    const body = new ReadableStream({ start(controller) { stream = controller; } });
    const requests = [];
    t.mock.method(globalThis, "fetch", async (url) => {
      requests.push(url);
      if (url === "/api/network-settings") return Response.json({ ...state.networkSettings, consent: "accepted", detectedCost: "unconstrained", allowUpdateChecks: false });
      if (url === "/api/setup/stream") return new Response(body, { headers: { "Content-Type": "application/x-ndjson" } });
      if (url === "/api/next/setup") return Response.json({ cliRuntimeReady: true });
      assert.equal(url, "/api/state/save");
      return Response.json({});
    });
    const send = async (event) => {
      stream.enqueue(new TextEncoder().encode(`${JSON.stringify(event)}\n`));
      await new Promise(setImmediate);
    };
    const running = runSetup();
    await new Promise(setImmediate);
    await send({ type: "step-start", step: { id: "install", label: "Install" } });
    try {
      t.mock.timers.tick(1000);
      assert.equal(state.setupRun.currentStepElapsedMs, initiallyHidden ? 0 : 1000);
      doc.show(false);
      const before = wakeups;
      t.mock.timers.tick(60000);
      assert.equal(wakeups, before, "hidden display creates no timer wakeups");
      await send({ type: "output", text: "progress while hidden" });
      assert.match(state.terminalEntries.find((entry) => entry.id === state.activeTerminalID).body, /progress while hidden/);
      doc.show(true);
      assert.equal(state.setupRun.currentStepElapsedMs, 61000, "returning catches up from wall time immediately");
      t.mock.timers.tick(1000);
      assert.equal(state.setupRun.currentStepElapsedMs, 62000);
      doc.show(false);
      await send({ type: "complete", result: { status: "ok", results: [] } });
      stream.close();
      await running;
      assert.equal(state.setupRun.status, "ok", "completion is consumed and saved while hidden");
      assert.ok(requests.includes("/api/state/save"));
      assert.ok(requests.includes("/api/next/setup"));
      assert.equal(state.cliRuntimeError, undefined);
      const completedWakeups = wakeups;
      doc.show(true);
      t.mock.timers.tick(60000);
      assert.equal(wakeups, completedWakeups, "completion disposes the visibility listener and timer");
    } finally {
      // Close even on a regression so the setup stream and its clock do not leak into other tests.
      if (state.setupRun?.status === "running") {
        await send({ type: "complete", result: { status: "ok", results: [] } });
        stream.close();
        await running;
      }
    }
  });
}

test("#3007 stale activation overrides saved Setup success and explains repair", async () => {
  const { setupNeedsAttention, renderSetupGlobalStatusBar } = await import("../dist/web/src/client/view/setup.js");
  const { commandContextFromState } = await import("../dist/shared/rendering-context.js");
  Object.assign(state, createInitialState(), {
    manifest: { pages: [], setup: { steps: [{ id: "install", kind: "setupScript", value: "setup.sh" }] } },
    setupRun: { status: "ok" }, cliRuntimeReady: false,
    cliRuntimeError: "Run Setup again to repair the saved WGS Extract environment.",
    cliRuntimeErrorCode: "setup_required",
  });
  assert.equal(setupNeedsAttention(), true);
  assert.match(renderSetupGlobalStatusBar(), /bundled programs/);
  assert.equal(commandContextFromState(state).setupReady, false);
  state.cliRuntimeError = undefined;
  state.cliRuntimeReady = true;
  assert.equal(setupNeedsAttention(), false);
  assert.equal(renderSetupGlobalStatusBar(), "");
});

for (const outcome of ["ok", "failed", "cancel", "refresh-failed"]) {
  test(`#3007 real Classic Setup ${outcome} refreshes repair without changing its outcome`, async t => {
    const { cancelSetup } = await import("../dist/web/src/client/operations-setup.js");
    const { renderSetupStatusSection } = await import("../dist/web/src/client/view/settings.js");
    const { renderSetupGlobalStatusBar } = await import("../dist/web/src/client/view/setup.js");
    Object.assign(state, createInitialState(), {
      manifest: { pages: [], setup: { steps: [{ id: "install", kind: "setupScript", value: "setup.sh" }] } }, labels: { nextSetupStrings: { failed: "Réparez les programmes dans Configuration." } },
      cliRuntimeError: "English API log message", cliRuntimeErrorCode: "setup_required",
    });
    let stream;
    const started = Promise.withResolvers();
    let refreshes = 0;
    const saved = [];
    t.mock.method(globalThis, "fetch", async (url, options) => {
      if (url === "/api/network-settings") return Response.json({ ...state.networkSettings, mode: "full", consent: "accepted", detectedCost: "unconstrained", allowUpdateChecks: false });
      if (url === "/api/setup/stream") {
        const body = new ReadableStream({ start(controller) { stream = controller; } });
        options.signal.addEventListener("abort", () => stream.error(new DOMException("Aborted", "AbortError")), { once: true });
        started.resolve();
        return new Response(body);
      }
      if (url === "/api/state/save") { saved.push(JSON.parse(options.body)); return Response.json({}); }
      assert.equal(url, "/api/next/setup");
      refreshes++;
      if (outcome === "refresh-failed") throw new Error("refresh unavailable");
      return Response.json({ cliRuntimeReady: true });
    });
    const running = runSetup();
    t.after(async () => { if (state.setupRun?.status === "running") cancelSetup(); await running; });
    await started.promise;
    assert.doesNotMatch(renderSetupStatusSection(), /Réparez|English API/);
    assert.match(renderSetupStatusSection(), /Running setup/);
    assert.doesNotMatch(renderSetupGlobalStatusBar(), /Réparez|English API/);
    if (outcome === "cancel") cancelSetup();
    else {
      stream.enqueue(new TextEncoder().encode(JSON.stringify({ type: "complete", result: { status: outcome === "failed" ? "failed" : "ok", results: [] } }) + "\n"));
      stream.close();
    }
    await running;
    assert.equal(refreshes, 1);
    assert.equal(state.setupRun.status, outcome === "failed" || outcome === "cancel" ? "failed" : "ok");
    if (outcome === "refresh-failed") {
      const setupWrites = saved.flatMap(patch => patch.state?.setupRun ? [patch.state.setupRun] : []);
      assert.ok(setupWrites.length > 0, "Setup must persist its result");
      assert.ok(setupWrites.every(setup => setup.status !== "failed"));
      assert.equal(setupWrites.at(-1).status, "ok");
    }
    else assert.equal(state.cliRuntimeError, undefined);
    if (state.setupRun.status === "failed") assert.doesNotMatch(renderSetupStatusSection(), /Réparez|English API/);
  });
}
