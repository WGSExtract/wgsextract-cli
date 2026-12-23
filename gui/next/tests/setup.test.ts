import assert from "node:assert/strict";
import test from "node:test";
import { checkToolInventory, type ToolCheckProgress } from "../src/settings/api.ts";
import { dependencyLocation, dependencyTarget } from "../src/settings/dependency-route.ts";
import {
  appendLog,
  claimOneShotAutoRunSetup,
  shouldAutoRunSetup,
  shouldQueueStartupAutoRunSetup,
  startupSetupAllowed,
  type SetupRun,
} from "../src/settings/setup-run.ts";

test("#2009: dependency links open Installed programs and preserve the task", () => {
  const from = "task/long-reads/alice-123456?op=reads%2Fbasecall";
  const action = dependencyTarget(
    { code: "tool_missing", severity: "error", tool: "dorado", environment: "jartools", message: "" },
    from
  );
  assert.ok(action);
  assert.match(action.href, /^\/next\/programs\?tool=dorado&from=/);
  assert.deepEqual(dependencyLocation(action.href.slice("/next/".length)), { tool: "dorado", from });
  assert.deepEqual(dependencyLocation(`setup?tool=dorado&from=${encodeURIComponent(from)}`), { tool: "dorado", from });
});

test("#2009: dependency links reject unsafe tool names and external return routes", () => {
  for (const route of ["programs", "setup"]) {
    assert.deepEqual(dependencyLocation(`${route}?tool=dorado&from=https%3A%2F%2Fexample.org`), {
      tool: "dorado",
      from: undefined,
    });
    assert.equal(dependencyLocation(`${route}?tool=--help`), undefined);
  }
  const diagnostic = { code: "tool_missing", severity: "error", tool: "../bad", message: "" } as const;
  assert.equal(dependencyTarget(diagnostic, "task/long-reads"), undefined);
  assert.equal(dependencyTarget({ ...diagnostic, tool: "dorado" }, "//example.org"), undefined);
  assert.equal(dependencyTarget({ ...diagnostic, tool: "dorado" }, "programs"), undefined);
});

test("#2009: noisy installation output retains the recent tail for viewing and copying", () => {
  const log = appendLog(`first output\n${"x".repeat(100_000)}`, "\nInstall complete.");
  assert.doesNotMatch(log, /first output/);
  assert.match(log, /Install complete\.$/);
  assert.ok(log.length < 100_000);
});

test("#2682: checkToolInventory streams NDJSON progress and falls back cleanly to one-shot JSON", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  const originalDocument = globalThis.document;
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
    globalThis.document = originalDocument;
  });
  Object.defineProperty(globalThis, "window", { value: {}, configurable: true, writable: true });
  Object.defineProperty(globalThis, "document", {
    value: { querySelector: () => null },
    configurable: true,
    writable: true,
  });

  const receivedHeaders: Array<HeadersInit | undefined> = [];
  const encoder = new TextEncoder();
  globalThis.fetch = (_input, init) => {
    receivedHeaders.push(init?.headers);
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(`${JSON.stringify({ type: "progress", checked: 10, total: 55, group: "mandatory" })}\n`)
        );
        controller.enqueue(
          encoder.encode(
            `${JSON.stringify({ type: "progress", checked: 55, total: 55, group: "optional", fraction: 1 })}\n` +
              `${JSON.stringify({
                type: "complete",
                inventory: {
                  status: "ok",
                  cliVersion: "0.16.1",
                  tools: [{ name: "samtools", group: "mandatory", status: "installed", version: "1.24" }],
                },
              })}\n`
          )
        );
        controller.close();
      },
    });
    return Promise.resolve(
      new Response(stream, {
        status: 200,
        headers: { "content-type": "application/x-ndjson; charset=utf-8" },
      })
    );
  };

  const updates: ToolCheckProgress[] = [];
  const streamed = await checkToolInventory(true, undefined, undefined, (progress) => updates.push(progress));
  assert.equal(streamed.status, "ok");
  assert.equal(streamed.tools.length, 1);
  assert.deepEqual(
    updates.map(({ checked, total, group }) => ({ checked, total, group })),
    [
      { checked: 10, total: 55, group: "mandatory" },
      { checked: 55, total: 55, group: "optional" },
    ]
  );
  assert.match(new Headers(receivedHeaders[0]).get("accept") ?? "", /application\/x-ndjson/);

  globalThis.fetch = () =>
    Promise.resolve(
      new Response(
        JSON.stringify({
          status: "ok",
          tools: [{ name: "bcftools", group: "mandatory", status: "installed", version: "1.25" }],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      )
    );

  const oneShotUpdates: ToolCheckProgress[] = [];
  const oneShot = await checkToolInventory(true, undefined, undefined, (progress) => oneShotUpdates.push(progress));
  assert.equal(oneShot.status, "ok");
  assert.equal(oneShot.tools[0]?.name, "bcftools");
  assert.deepEqual(oneShotUpdates, []);
});

test("#2659: shouldAutoRunSetup honors WGSEXTRACT_GUI_AUTO_RUN_SETUP only with accepted full network and unrun setup", () => {
  const fullAccepted = {
    consent: "accepted" as const,
    mode: "full" as const,
    detectedCost: "unknown" as const,
    allowUpdateChecks: false,
  };
  const pending = { ...fullAccepted, consent: "pending" as const };
  const lowMode = { ...fullAccepted, mode: "low" as const };
  const offMode = { ...fullAccepted, mode: "off" as const };
  const freshSetup: SetupRun = {
    revision: 0,
    steps: [{ id: "install-wgsextract", label: "Install CLI" }],
    cliRuntimeReady: false,
  };

  assert.equal(startupSetupAllowed(fullAccepted), true);
  assert.equal(startupSetupAllowed(pending), false);
  assert.equal(startupSetupAllowed(lowMode), false);
  assert.equal(startupSetupAllowed(offMode), false);

  assert.equal(shouldAutoRunSetup(true, freshSetup, fullAccepted), true);
  assert.equal(shouldAutoRunSetup(false, freshSetup, fullAccepted), false);
  assert.equal(shouldAutoRunSetup(true, freshSetup, pending), false);
  assert.equal(shouldAutoRunSetup(true, freshSetup, lowMode), false);
  assert.equal(shouldAutoRunSetup(true, { ...freshSetup, lastRun: "ok" }, fullAccepted), false);
  assert.equal(shouldAutoRunSetup(true, { ...freshSetup, cliRuntimeReady: true }, fullAccepted), false);
  assert.equal(shouldAutoRunSetup(true, { ...freshSetup, steps: [] }, fullAccepted), false);
});

test("#2659: one-shot autoRunSetup triggers once on accepted/full desktop startup and never on pending consent or remote sessions", () => {
  const fullAccepted = {
    consent: "accepted" as const,
    mode: "full" as const,
    detectedCost: "unknown" as const,
    allowUpdateChecks: false,
  };
  const pending = { ...fullAccepted, consent: "pending" as const };
  const freshSetup: SetupRun = {
    revision: 0,
    steps: [{ id: "install-wgsextract", label: "Install CLI" }],
    cliRuntimeReady: false,
  };

  // Accepted/full initial local desktop startup queues autoRunSetup and triggers exactly once.
  let pendingFlag = false;
  let consumeCalls = 0;
  const desktopSettings = { autoRunSetup: true, setupRevision: 0, network: fullAccepted };
  if (shouldQueueStartupAutoRunSetup({ initial: true, remote: false, settings: desktopSettings })) {
    pendingFlag = true;
  }
  assert.equal(pendingFlag, true);

  const firstTrigger = claimOneShotAutoRunSetup(pendingFlag, freshSetup, fullAccepted, () => {
    consumeCalls += 1;
    pendingFlag = false;
  });
  assert.equal(firstTrigger, true);
  assert.equal(pendingFlag, false);
  assert.equal(consumeCalls, 1);

  // Subsequent mount/load or non-initial settings refresh must NOT trigger a second run.
  assert.equal(shouldQueueStartupAutoRunSetup({ initial: false, remote: false, settings: desktopSettings }), false);
  const secondTrigger = claimOneShotAutoRunSetup(pendingFlag, freshSetup, fullAccepted, () => {
    consumeCalls += 1;
    pendingFlag = false;
  });
  assert.equal(secondTrigger, false);
  assert.equal(consumeCalls, 1);

  // Pending consent must NEVER queue or trigger autoRunSetup.
  assert.equal(
    shouldQueueStartupAutoRunSetup({
      initial: true,
      remote: false,
      settings: { autoRunSetup: true, setupRevision: 0, network: pending },
    }),
    false
  );
  let pendingConsentFlag = true;
  assert.equal(
    claimOneShotAutoRunSetup(pendingConsentFlag, freshSetup, pending, () => {
      pendingConsentFlag = false;
    }),
    false
  );
  assert.equal(pendingConsentFlag, false);

  // Remote sessions must NEVER queue autoRunSetup even with accepted/full network settings.
  assert.equal(
    shouldQueueStartupAutoRunSetup({
      initial: true,
      remote: true,
      settings: desktopSettings,
    }),
    false
  );

  // Missing setupRevision must NEVER queue autoRunSetup.
  assert.equal(
    shouldQueueStartupAutoRunSetup({
      initial: true,
      remote: false,
      settings: { autoRunSetup: true, setupRevision: undefined, network: fullAccepted },
    }),
    false
  );
});

test("#3007 stale activation opens Setup despite saved success; repair clears it", async () => {
  const { setupNeedsAttention } = await import("../src/settings/setup-run.ts");
  const setup = {
    revision: 1,
    steps: [{ id: "install" }],
    lastRun: "ok" as const,
    cliRuntimeReady: false,
    cliRuntimeError: "Run Setup again to repair the saved WGS Extract environment.",
  };
  assert.equal(setupNeedsAttention(setup), true);
  assert.equal(
    setupNeedsAttention({ ...setup, cliRuntimeError: undefined }),
    true,
    "older or missing tools open Setup even offline"
  );
  assert.equal(setupNeedsAttention({ ...setup, cliRuntimeError: undefined, cliRuntimeReady: true }), false);
});
