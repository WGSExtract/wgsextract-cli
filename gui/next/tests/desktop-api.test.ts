import assert from "node:assert/strict";
import test from "node:test";
import { system } from "../src/tools/api.ts";
import { DesktopApiError, desktopFetch, desktopRequest, registerUnauthorizedHandler } from "../src/desktop-api.ts";
import { LibraryError, removePerson } from "../src/library-edit.ts";

test("system capabilities retry a busy response without failing the tool form", async (t) => {
  installMockWindow(t);
  let calls = 0;
  globalThis.fetch = () => {
    calls++;
    return Promise.resolve(
      calls === 1
        ? Response.json({ error: { code: "busy", message: "Server busy" } }, { status: 429 })
        : Response.json({ architecture: "arm64" })
    );
  };
  const result = await system(new AbortController().signal);
  assert.equal(result.architecture, "arm64");
  assert.equal(calls, 2);
});

function installMockWindow(t: test.TestContext, token = "shell-secret") {
  const originalFetch = globalThis.fetch;
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalLocation = (globalThis as Record<string, unknown>).location;
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: token };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  t.after(() => {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
    else (globalThis as Record<string, unknown>).window = originalWindow;
    if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
    else (globalThis as Record<string, unknown>).document = originalDocument;
    if (originalLocation === undefined) delete (globalThis as Record<string, unknown>).location;
    else (globalThis as Record<string, unknown>).location = originalLocation;
  });
}

test("partial deletion receipts survive desktop and library error mapping", async (t) => {
  installMockWindow(t);
  const deleted = ["/data/sample.vcf.gz", "/data/sample.vcf.gz.tbi"];
  const problem = { code: "library_changed", message: "Conflict", deleted };
  globalThis.fetch = () => Promise.resolve(Response.json({ error: problem }, { status: 409 }));
  await assert.rejects(
    removePerson("bob", "revision", new AbortController().signal, { deleteOutputs: true, deleteFileIds: ["vcf"] }),
    (error: unknown) => {
      assert.ok(error instanceof LibraryError);
      assert.equal(error.code, problem.code);
      assert.deepEqual(error.deleted, deleted);
      return true;
    }
  );
  globalThis.fetch = () => Promise.resolve(Response.json({ error: "Conflict", deleted }, { status: 409 }));
  await assert.rejects(desktopRequest("/api/next/library/outputs/delete"), (error: unknown) => {
    assert.ok(error instanceof DesktopApiError);
    assert.deepEqual(error.deleted, deleted);
    return true;
  });
});

test("#2785: desktopRequest attaches token, encodes JSON, parses structured problems, and runs 401 hooks", async (t) => {
  installMockWindow(t, "secret-token");
  let globalUnauthorized = 0;
  const unregister = registerUnauthorizedHandler(() => {
    globalUnauthorized += 1;
  });
  t.after(unregister);

  const seen: Array<{ url: string; token: string | null; contentType: string | null; body: string | null }> = [];
  globalThis.fetch = (input, init) => {
    const url = input instanceof URL ? input.pathname : typeof input === "string" ? input : input.url;
    const headers = new Headers(init?.headers);
    seen.push({
      url,
      token: headers.get("x-gfc-token"),
      contentType: headers.get("content-type"),
      body: typeof init?.body === "string" ? init.body : null,
    });
    if (url === "/api/ok") {
      return Promise.resolve(Response.json({ ok: true }));
    }
    if (url === "/v1/unauthorized") {
      return Promise.resolve(Response.json({ error: { code: "unauthorized", message: "Expired" } }, { status: 401 }));
    }
    return Promise.resolve(
      Response.json(
        {
          error: {
            code: "file_online_only",
            message: "Cloud file",
            field: "input",
            path: "/data/cloud.bam",
          },
          online_only: {
            files: ["cloud.bam"],
            references: [],
            digest: "a".repeat(64),
          },
        },
        { status: 409 }
      )
    );
  };

  const ok = await desktopRequest("/api/ok", { method: "POST", json: { hello: "world" } });
  assert.equal(ok.status, 200);
  assert.deepEqual(seen[0], {
    url: "/api/ok",
    token: "secret-token",
    contentType: "application/json",
    body: '{"hello":"world"}',
  });

  await assert.rejects(
    () => desktopRequest("/v1/conflict", { method: "POST", json: {} }),
    (error: unknown) => {
      assert.ok(error instanceof DesktopApiError);
      assert.equal(error.status, 409);
      assert.equal(error.code, "file_online_only");
      assert.equal(error.message, "Cloud file");
      assert.equal(error.field, "input");
      assert.equal(error.path, "/data/cloud.bam");
      assert.deepEqual(error.onlineOnly, {
        files: ["cloud.bam"],
        references: [],
        digest: "a".repeat(64),
      });
      return true;
    }
  );

  await assert.rejects(() => desktopRequest("/v1/unauthorized"), DesktopApiError);
  assert.equal(globalUnauthorized, 1);

  let perRequestUnauthorized = 0;
  await assert.rejects(
    () =>
      desktopRequest("/v1/unauthorized", {
        onUnauthorized: () => {
          perRequestUnauthorized += 1;
        },
      }),
    DesktopApiError
  );
  assert.equal(perRequestUnauthorized, 1);
  assert.equal(globalUnauthorized, 1);
});

test("#2785: desktopFetch rejects non-API paths and omits token when token: false", async (t) => {
  installMockWindow(t, "secret-token");
  let capturedToken: string | null = "unset";
  globalThis.fetch = (_input, init) => {
    capturedToken = new Headers(init?.headers).get("x-gfc-token");
    return Promise.resolve(new Response("ok", { status: 200 }));
  };

  await desktopFetch("/v1/jobs", { token: false });
  assert.equal(capturedToken, null);
  assert.throws(() => desktopFetch("/api/../../etc/passwd"), /same-origin API path/);
});
