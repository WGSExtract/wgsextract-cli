import assert from "node:assert/strict";
import test from "node:test";
import { checkToolInventory, type ToolCheckProgress } from "../src/settings/api.ts";
import { dependencyLocation, dependencyTarget } from "../src/settings/dependency-route.ts";
import { appendLog } from "../src/settings/setup-run.ts";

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
  assert.match(String((receivedHeaders[0] as Record<string, string>)?.accept ?? ""), /application\/x-ndjson/);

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
