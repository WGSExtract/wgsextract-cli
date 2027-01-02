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

for (const endpoint of ["/api/next/jobs/events", "/v1/jobs/events"]) {
  test(`mock ${endpoint} reports completion after inventory changes and replays on reconnect`, async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const baseUrl = "http://127.0.0.1:8789";
    const routes = new Map();
    let close;
    let closed = false;
    const page = {
      once(event, handler) {
        assert.equal(event, "close");
        close = handler;
      },
      isClosed: () => closed,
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
    const events = routes.get(`${baseUrl}${endpoint === "/v1/jobs/events" ? "/v1/**" : endpoint}`);
    assert.equal(typeof events, "function", "mock bridge must handle the global job stream");
    const responses = [];
    const route = {
      async continue() {},
      request: () => ({ url: () => `${baseUrl}${endpoint}`, headers: () => ({}), method: () => "GET" }),
      async fulfill(response) {
        responses.push(response);
      },
    };
    const waiting = events(route);
    assert.deepEqual(responses, [], "an empty inventory must wait for a job event");
    let jobId;
    await routes.get(`${baseUrl}/api/next/references/download`)({
      request: () => ({ postDataJSON: () => ({ kind: "resource", id: "test-genome", approval: "fixture" }) }),
      async fulfill({ json }) {
        jobId = json.job.id;
      },
    });
    assert.deepEqual(responses, [], "submission alone must not report completion");
    const pending = events(route);
    t.mock.timers.tick(25);
    await Promise.all([waiting, pending]);
    assert.equal(observer.getJobStatus(jobId), "succeeded");
    await routes.get(`${baseUrl}/api/next/references/examples`)({
      async fulfill({ json }) {
        assert.equal(json.testGenome.status, "installed");
      },
    });
    const expected = {
      contentType: "text/event-stream",
      body: `event: status\ndata: ${JSON.stringify({ job_id: jobId, status: "succeeded" })}\n\n`,
    };
    assert.deepEqual(responses, [expected, expected]);
    observer.clearStepOps();
    await events(route);
    assert.deepEqual(responses, [expected, expected, expected], "reconnect must replay completed jobs");
    assert.equal(observer.getObservedOps().size, 0, "replay must not credit a later step with earlier work");

    await routes.get(`${baseUrl}/api/next/references/check`)({
      request: () => ({ postDataJSON: () => ({ file: "hg19.fa.gz", action: "verify" }) }),
      async fulfill() {},
    });
    const interrupted = events(route);
    closed = true;
    close();
    await interrupted;
    assert.equal(responses.length, 3, "closing a page releases pending events without fulfilling a closed route");
  });
}

for (const { kind, id } of [
  { kind: "reference", id: "hg19" },
  { kind: "reference", id: "hs38DH" },
  { kind: "resource", id: "microarray-targets" },
  { kind: "resource", id: "aadr" },
]) {
  test(`mock ${id} inventory is ready only after its download succeeds`, async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const baseUrl = "http://127.0.0.1:8789";
    const routes = new Map();
    const observer = await attachMockDesktopBridge(
      {
        once() {},
        async addInitScript() {},
        async route(pattern, handler) {
          routes.set(pattern, handler);
        },
      },
      { baseUrl, allowNetwork: true, workspace: "/fixture", log() {} }
    );
    const inventoryStatus = async () => {
      let inventory;
      await routes.get(`${baseUrl}/api/next/references`)({
        async fulfill({ json }) {
          inventory = json;
        },
      });
      if (kind === "reference") {
        const catalog = inventory.listing.genomes.find((item) => item.code === id);
        assert.equal(
          inventory.status.genomes.some((item) => item.name === `${id}.fa.gz`),
          catalog.status === "installed"
        );
        return catalog.status;
      }
      const resources = inventory.status.managedResources;
      assert.equal(resources.hg19["microarray-targets"], resources.hg38["microarray-targets"]);
      assert.equal(resources.shared.aadr, resources.hg19["microarray-targets"]);
      return resources.shared.aadr;
    };
    const submit = async (approval) => {
      await routes.get(`${baseUrl}/api/next/references/download`)({
        request: () => ({ postDataJSON: () => ({ kind, id, approval }) }),
        async fulfill() {},
      });
    };
    assert.equal(await inventoryStatus(), "missing");
    await submit(undefined);
    t.mock.timers.tick(25);
    assert.equal(await inventoryStatus(), "missing", "consent preview must not install anything");
    await submit("fixture");
    const op = kind === "reference" ? "ref/get" : "data/get";
    assert.equal(observer.getObservedOps().get(op), "running");
    assert.equal(await inventoryStatus(), "missing", "approval must not mark a running download installed");
    t.mock.timers.tick(25);
    assert.equal(observer.getObservedOps().get(op), "succeeded");
    assert.equal(await inventoryStatus(), "installed");
  });
}
