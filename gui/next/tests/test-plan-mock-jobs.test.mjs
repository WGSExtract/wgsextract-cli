import assert from "node:assert/strict";
import test from "node:test";
import { attachMockDesktopBridge } from "../scripts/test-plan-mock.mjs";

test("mock ref/check success waits for every same-step job ID", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const baseUrl = "http://127.0.0.1:8789";
  const routes = new Map();
  const page = {
    once() {},
    async addInitScript() {},
    async route(pattern, handler) {
      routes.set(pattern, handler);
    },
  };
  const observer = await attachMockDesktopBridge(page, {
    baseUrl,
    allowNetwork: false,
    workspace: "/fixture",
    log() {},
  });
  const ids = [];
  const submit = async (action) => {
    const handler = routes.get(`${baseUrl}/api/next/references/check`);
    await handler({
      request: () => ({ postDataJSON: () => ({ file: "hg19.fa.gz", action }) }),
      async fulfill({ json }) {
        ids.push(json.job.id);
      },
    });
  };
  observer.clearStepOps();
  await submit("verify");
  t.mock.timers.tick(10);
  await submit("count-n");
  t.mock.timers.tick(15);
  assert.notEqual(observer.getObservedOps().get("ref/check"), "succeeded", "second job is still pending");
  t.mock.timers.tick(10);
  assert.equal(observer.getObservedOps().get("ref/check"), "succeeded");

  // A later same-op submission must lower the aggregate, even after prior success.
  await submit("verify-again");
  assert.notEqual(observer.getObservedOps().get("ref/check"), "succeeded");
  t.mock.timers.tick(25);
  assert.equal(observer.getObservedOps().get("ref/check"), "succeeded");
  observer.clearStepOps();
  assert.equal(observer.getLastSubmittedJobId("ref/check"), ids.at(-1));
  assert.equal(observer.getJobStatus(ids.at(-1)), "succeeded");
  await submit("verify-after-navigation");
  observer.clearStepOps();
  assert.equal(observer.getJobStatus(ids.at(-1)), "running");
  t.mock.timers.tick(25);
  assert.equal(observer.getJobStatus(ids.at(-1)), "succeeded");
});

test("mock test-genome inventory becomes installed only when its download succeeds", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const baseUrl = "http://127.0.0.1:8789";
  const routes = new Map();
  const page = {
    once() {},
    async addInitScript() {},
    async route(pattern, handler) {
      routes.set(pattern, handler);
    },
  };
  const observer = await attachMockDesktopBridge(page, {
    baseUrl,
    allowNetwork: true,
    workspace: "/fixture",
    log() {},
  });
  const inventoryStatus = async () => {
    let status;
    await routes.get(`${baseUrl}/api/next/references/examples`)({
      async fulfill({ json }) {
        status = json.testGenome.status;
      },
    });
    return status;
  };
  assert.equal(await inventoryStatus(), "missing");
  await routes.get(`${baseUrl}/api/next/references/download`)({
    request: () => ({ postDataJSON: () => ({ kind: "resource", id: "test-genome", approval: "fixture" }) }),
    async fulfill() {},
  });
  assert.equal(observer.getObservedOps().get("library/examples/get"), "running");
  assert.equal(await inventoryStatus(), "missing", "approval must not install the genome before job success");
  t.mock.timers.tick(25);
  assert.equal(observer.getObservedOps().get("library/examples/get"), "succeeded");
  assert.equal(await inventoryStatus(), "installed");
});
