import assert from "node:assert/strict";
import test from "node:test";
import { activeLocale, setLocale } from "../src/locale.ts";
import {
  isPlaintextHttpDestination,
  remoteTrackName,
  remoteViewerForget,
  remoteViewerImport,
  remoteViewerOpen,
  remoteViewerProblemMessage,
  remoteViewerStatus,
} from "../src/routes/access/remote-viewer.ts";

function installFetchStub(
  t: test.TestContext,
  handler: (url: URL, init: RequestInit | undefined) => Response | Promise<Response>
) {
  const previousFetch = globalThis.fetch;
  const previousLocation = globalThis.location;
  const previousWindow = globalThis.window;
  Object.defineProperty(globalThis, "location", {
    configurable: true,
    value: new URL("http://127.0.0.1:8787/next/#viewer"),
  });
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { __GFC_API_TOKEN__: "unit-test-token" },
  });
  globalThis.fetch = (input: string | URL | Request, init?: RequestInit) => {
    const url = input instanceof URL ? input : new URL(typeof input === "string" ? input : input.url);
    return Promise.resolve().then(() => handler(url, init));
  };
  t.after(() => {
    globalThis.fetch = previousFetch;
    Object.defineProperty(globalThis, "location", { configurable: true, value: previousLocation });
    Object.defineProperty(globalThis, "window", { configurable: true, value: previousWindow });
  });
}

test("#2196: remoteTrackName and isPlaintextHttpDestination handle POSIX, Windows and HTTP URLs", () => {
  assert.equal(remoteTrackName("/srv/genomes/sample.cram"), "sample.cram");
  assert.equal(remoteTrackName("C:\\Genomes\\sample.vcf.gz"), "sample.vcf.gz");
  assert.equal(remoteTrackName("  /data/reads.bam  "), "reads.bam");
  assert.equal(isPlaintextHttpDestination("http://10.0.0.5:8080/v1"), true);
  assert.equal(isPlaintextHttpDestination("HTTP://internal.example/v1"), true);
  assert.equal(isPlaintextHttpDestination("https://genomes.example/v1"), false);
  assert.equal(isPlaintextHttpDestination(undefined), false);
});

test("#2196: remoteViewerStatus, import, forget and open parse server responses and errors", async (t) => {
  const requests: { path: string; body: unknown; token: string | null }[] = [];
  let nextResponse: () => Response = () => Response.json({});
  installFetchStub(t, (url, init) => {
    const headers = new Headers(init?.headers);
    requests.push({
      path: url.pathname,
      body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
      token: headers.get("x-gfc-token"),
    });
    return nextResponse();
  });

  nextResponse = () => Response.json({ id: "conn-1", destination: "https://genomes.example/v1" });
  assert.deepEqual(await remoteViewerStatus(), { id: "conn-1", destination: "https://genomes.example/v1" });

  nextResponse = () => Response.json({ error: "remoteConfigurationInvalid" }, { status: 400 });
  assert.deepEqual(await remoteViewerImport("req-1", "Choose config"), { problem: "remoteConfigurationInvalid" });

  nextResponse = () =>
    Response.json({ error: "This operation is not allowed by the Network mode setting." }, { status: 403 });
  assert.deepEqual(
    await remoteViewerOpen({
      requestID: "req-2",
      id: "conn-1",
      path: "/srv/sample.bam",
      index: "/srv/sample.bam.bai",
      reference: "/srv/hs38.fa",
      locus: "chr1:1-100",
      confirmed: true,
    }),
    { problem: "remoteOffline", networkBlocked: true }
  );

  nextResponse = () => Response.json({ error: "remoteConsentRequired" }, { status: 403 });
  assert.deepEqual(
    await remoteViewerOpen({
      requestID: "req-3",
      id: "conn-1",
      path: "/srv/sample.bam",
      index: "/srv/sample.bam.bai",
      reference: "/srv/hs38.fa",
      locus: "chr1:1-100",
      confirmed: false,
    }),
    { problem: "remoteConsentRequired" }
  );

  nextResponse = () => Response.json({});
  assert.deepEqual(await remoteViewerForget(), {});

  assert.deepEqual(
    requests.map(({ path, token }) => ({ path, token })),
    [
      { path: "/api/viewer/remote/status", token: "unit-test-token" },
      { path: "/api/viewer/remote/import", token: "unit-test-token" },
      { path: "/api/viewer/remote/open", token: "unit-test-token" },
      { path: "/api/viewer/remote/open", token: "unit-test-token" },
      { path: "/api/viewer/remote/forget", token: "unit-test-token" },
    ]
  );
});

test("#2196: remoteViewerProblemMessage localizes remote errors across languages", (t) => {
  const previous = activeLocale();
  t.after(() => setLocale(previous));
  setLocale("en");
  assert.match(remoteViewerProblemMessage("remoteOffline"), /Network settings/);
  assert.match(remoteViewerProblemMessage("remoteConsentRequired"), /transfer disclosure/);
  assert.match(remoteViewerProblemMessage("remoteGrantExpired"), /expired or was revoked/);
  setLocale("de");
  assert.match(remoteViewerProblemMessage("remoteOffline"), /Netzwerkeinstellungen/);
  assert.match(remoteViewerProblemMessage("remoteConfigurationInvalid"), /config\.toml/);
});

test("#2235: remoteViewerOpen reports remoteUnavailable on network, body-read, truncated JSON and malformed session failures", async (t) => {
  let nextResponse: () => Response | Promise<Response> = () => Response.json({});
  installFetchStub(t, () => nextResponse());
  const payload = {
    requestID: "req-2235",
    id: "conn-1",
    path: "/srv/sample.cram",
    index: "/srv/sample.cram.crai",
    reference: "/srv/hs38.fa.gz",
    locus: "chr20:1000-2000",
    confirmed: true,
  };

  // Network error on fetch.
  nextResponse = () => Promise.reject(new TypeError("Connection reset"));
  assert.deepEqual(await remoteViewerOpen(payload, new AbortController().signal), { problem: "remoteUnavailable" });

  // Body-read error after 200 headers arrive.
  nextResponse = () =>
    new Response(
      new ReadableStream({
        start(controller) {
          controller.error(new TypeError("Truncated response stream"));
        },
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    );
  assert.deepEqual(await remoteViewerOpen(payload, new AbortController().signal), { problem: "remoteUnavailable" });

  // Browser-side AbortError while caller signal is not aborted.
  nextResponse = () => Promise.reject(new DOMException("Stream aborted", "AbortError"));
  assert.deepEqual(await remoteViewerOpen(payload, new AbortController().signal), { problem: "remoteUnavailable" });

  // Caller-aborted signal still rethrows.
  const aborted = new AbortController();
  aborted.abort();
  nextResponse = () => Promise.reject(new DOMException("Caller aborted", "AbortError"));
  await assert.rejects(() => remoteViewerOpen(payload, aborted.signal), { name: "AbortError" });

  // Truncated JSON payload.
  nextResponse = () =>
    new Response('{"id":"remote-truncated","locus":', {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  assert.deepEqual(await remoteViewerOpen(payload, new AbortController().signal), { problem: "remoteUnavailable" });

  // Parsed JSON with empty session id is rejected.
  nextResponse = () =>
    Response.json({
      id: "",
      locus: "chr20:1000-2000",
      files: { reference: {}, tracks: [] },
    });
  assert.deepEqual(await remoteViewerOpen(payload, new AbortController().signal), { problem: "remoteUnavailable" });
});
