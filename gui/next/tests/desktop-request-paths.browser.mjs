import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("#2785: viewerPost bounds close but allows long opens and lookups, preserving JSON, keepalive, 401 and structured errors", async (t) => {
  const url = await startPreview(t, ["--mock-speed", "10"], {}, { dev: true });
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  t.after(() => page.close());
  await page.route("**/next/request-test", (route) =>
    route.fulfill({ contentType: "text/html", body: "<!doctype html><title>Request test</title>" })
  );
  await page.goto(`${url}/next/request-test`);
  const result = await page.evaluate(async () => {
    const { viewerPost } = await import("/next/src/routes/access/viewer.ts");
    const { registerUnauthorizedHandler, DesktopApiError } = await import("/next/src/desktop-api.ts");
    let unauthorized = 0;
    const unregister = registerUnauthorizedHandler(() => unauthorized++);
    const fetchBefore = globalThis.fetch;
    const timeoutBefore = globalThis.AbortSignal.timeout;
    const deadline = new AbortController();
    const durations = [];
    const requests = [];
    const errors = [];
    globalThis.__GFC_API_TOKEN__ = "request-test-token";
    globalThis.AbortSignal.timeout = (ms) => {
      durations.push(ms);
      return deadline.signal;
    };
    let status = 409;
    globalThis.fetch = async (url, init) => {
      if (new URL(url).pathname !== "/api/viewer/close") {
        return globalThis.Response.json({ hasDeadline: Boolean(init.signal) });
      }
      requests.push({
        path: new URL(url).pathname,
        method: init.method,
        body: JSON.parse(init.body),
        keepalive: init.keepalive,
        token: new globalThis.Headers(init.headers).get("x-gfc-token"),
      });
      if (status === 0)
        return new Promise((_resolve, reject) =>
          init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true })
        );
      return globalThis.Response.json(
        { error: { code: "viewer_problem", message: "Viewer detail", field: "input" } },
        { status }
      );
    };
    try {
      for (status of [409, 401]) {
        try {
          await viewerPost("close", { id: "session" }, true);
        } catch (error) {
          errors.push({
            shared: error instanceof DesktopApiError,
            status: error.status,
            code: error.code,
            message: error.message,
            field: error.field,
          });
        }
      }
      status = 0;
      const pending = viewerPost("close", { id: "session" }, true);
      deadline.abort(new globalThis.DOMException("Deadline", "TimeoutError"));
      let timedOut = false;
      try {
        await pending;
      } catch (error) {
        timedOut = error.name === "TimeoutError";
      }
      const open = await viewerPost("open-context", { source: "library", fileId: "file" });
      const lookup = await viewerPost("rsid", { id: "session", rsid: "rs1" });
      return { unauthorized, durations, requests, errors, timedOut, open, lookup };
    } finally {
      unregister();
      globalThis.fetch = fetchBefore;
      globalThis.AbortSignal.timeout = timeoutBefore;
    }
  });
  assert.deepEqual(result.open, { hasDeadline: false });
  assert.deepEqual(result.lookup, { hasDeadline: false });
  assert.equal(result.unauthorized, 1);
  assert.equal(result.timedOut, true);
  assert.deepEqual(result.durations, [20_000, 20_000, 20_000]);
  assert.deepEqual(
    result.errors,
    [409, 401].map((status) => ({
      shared: true,
      status,
      code: "viewer_problem",
      message: "Viewer detail",
      field: "input",
    }))
  );
  assert.deepEqual(
    result.requests,
    Array.from({ length: 3 }, () => ({
      path: "/api/viewer/close",
      method: "POST",
      body: { id: "session" },
      keepalive: true,
      token: "request-test-token",
    }))
  );
});

test("#2785: settings and job requests keep structured HTTP error details", async (t) => {
  const url = await startPreview(t, [], {}, { dev: true });
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  t.after(() => page.close());
  await page.route("**/next/request-test", (route) =>
    route.fulfill({ contentType: "text/html", body: "<!doctype html><title>Request test</title>" })
  );
  await page.route(/\/api\/next\/(settings|jobs\/test-job)\b/, (route) =>
    route.fulfill({
      status: 409,
      json: { error: { code: "test_problem", message: "Problem detail", field: "selected", reason: "conflict" } },
    })
  );
  await page.goto(`${url}/next/request-test`);
  const errors = await page.evaluate(async () => {
    const { desktop, DesktopResponseError } = await import("/next/src/settings/api.ts");
    const { createJobsApi, JobRequestError } = await import("/next/src/jobs/api.ts");
    const jobs = createJobsApi(false, () => "");
    const signal = new AbortController().signal;
    return Promise.all(
      [
        { request: () => desktop("next/settings"), ErrorClass: DesktopResponseError },
        { request: () => jobs.get("test-job", signal), ErrorClass: JobRequestError },
      ].map(async ({ request, ErrorClass }) => {
        try {
          await request();
          return null;
        } catch (error) {
          return {
            expectedClass: error instanceof ErrorClass,
            status: error.status,
            code: error.code,
            message: error.message,
            field: error.field,
            reason: error.reason,
          };
        }
      })
    );
  });
  assert.deepEqual(
    errors,
    Array.from({ length: 2 }, () => ({
      expectedClass: true,
      status: 409,
      code: "test_problem",
      message: "Problem detail",
      field: "selected",
      reason: "conflict",
    }))
  );
});
