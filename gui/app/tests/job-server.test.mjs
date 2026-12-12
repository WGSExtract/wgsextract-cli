import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { once } from "node:events";
import { createServer } from "node:http";
import {
  mkdir,
  mkdtemp,
  readFile,
  rm,
  stat,
  utimes,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { setImmediate as nextTurn } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const { createProcessManager } =
  await import("../dist/web/src/server/process-runner.js");
const { createJobServer } =
  await import("../dist/web/src/server/job-server.js");
const { runActionPreferringServer } =
  await import("../dist/web/src/server/job-server-action.js");
const { destroyBridgeAgent, openJobServerResponse, startJob } =
  await import("../dist/web/src/server/job-server-client.js");
const { reviewReferenceDownload } =
  await import("../dist/web/src/server/routes/reference-download.js");
const { currentJobResult } =
  await import("../dist/web/src/server/routes/batch-result-current.js");
const { appSettingsPath } =
  await import("../dist/web/src/server/workspace-location.js");
const { createReferenceFolders, referenceFolders } =
  await import("../dist/web/src/server/reference-folders.js");

test("a connected external reference library can download before its genomes folder exists", async (t) => {
  const root = fileURLToPath(
    new URL(`../../../out/gui-test/${randomUUID()}/`, import.meta.url),
  );
  const workspace = path.join(root, "workspace");
  const reference = path.join(root, "external-library");
  const genomes = path.join(reference, "genomes");
  await Promise.all([
    mkdir(workspace, { recursive: true }),
    mkdir(reference, { recursive: true }),
  ]);
  t.after(() => rm(root, { recursive: true, force: true }));

  const view = await referenceFolders(
    { bundleRoot: workspace },
    {
      referenceLibrary: { path: reference, exists: true, allowed: true },
      referenceGenomeLibrary: {
        path: genomes,
        exists: false,
        available: true,
        allowed: true,
      },
    },
  );
  assert.equal(view.state, "ready");
  assert.deepEqual(view.missing, []);
  await assert.rejects(stat(genomes), { code: "ENOENT" });
});

test("first public download needs current desktop consent for the exact selection", async (t) => {
  const root = fileURLToPath(
    new URL(`../../../out/gui-test/${randomUUID()}/`, import.meta.url),
  );
  const variable =
    process.platform === "win32"
      ? "LOCALAPPDATA"
      : process.platform === "darwin"
        ? "HOME"
        : "XDG_DATA_HOME";
  const previous = process.env[variable];
  process.env[variable] = root;
  const settings = appSettingsPath();
  await mkdir(path.dirname(settings), { recursive: true });
  t.after(async () => {
    if (previous === undefined) delete process.env[variable];
    else process.env[variable] = previous;
    await rm(root, { recursive: true, force: true });
  });

  await t.test(
    "fresh reference folders can be created without replacing an unreachable configured location",
    async (t) => {
      const root = fileURLToPath(
        new URL(`../../../out/gui-test/${randomUUID()}/`, import.meta.url),
      );
      const workspace = path.join(root, "workspace");
      await mkdir(workspace, { recursive: true });
      t.after(() => rm(root, { recursive: true, force: true }));
      const context = { bundleRoot: workspace };
      const reference = path.join(workspace, "reference");
      const genomes = path.join(workspace, "genomes");
      const folder = (target) => ({
        path: target,
        exists: false,
        allowed: true,
      });
      const status = {
        referenceLibrary: folder(reference),
        referenceGenomeLibrary: folder(genomes),
      };

      assert.equal((await referenceFolders(context, status)).state, "setup");
      await assert.rejects(
        createReferenceFolders(context, status, [reference]),
        { status: 409 },
      );
      await assert.rejects(stat(reference), { code: "ENOENT" });
      await createReferenceFolders(context, status, [reference, genomes]);
      assert.equal((await stat(genomes)).isDirectory(), true);

      const missingMount = path.join(root, "unmounted", "genomes");
      const disconnected = {
        referenceLibrary: { ...folder(reference), exists: true },
        referenceGenomeLibrary: folder(missingMount),
      };
      const view = await referenceFolders(context, disconnected);
      assert.equal(view.state, "unavailable");
      assert.equal(view.canCreate, false);
      await assert.rejects(
        createReferenceFolders(context, disconnected, [missingMount]),
        { status: 409 },
      );
      await assert.rejects(stat(missingMount), { code: "ENOENT" });
    },
  );
  const launches = [];
  const origins = [];
  const server = createServer(async (request, response) => {
    assert.equal(request.headers.authorization, "Bearer fixture");
    let data = "";
    for await (const chunk of request) data += chunk;
    const params = JSON.parse(data);
    if (request.url === "/v1/ops/ref/ancestry") {
      launches.push(params);
      response
        .writeHead(202)
        .end(
          JSON.stringify({
            id: request.headers["x-wgse-job-id"],
            status: "queued",
          }),
        );
      return;
    }
    assert.equal(request.url, "/v1/downloads");
    if (request.headers["x-wgse-job-id"]) {
      launches.push(params);
      origins.push(request.headers["x-wgse-origin"]);
      response
        .writeHead(202)
        .end(JSON.stringify({ id: request.headers["x-wgse-job-id"] }));
    } else {
      response.end(
        JSON.stringify({
          kind: "public-download",
          plan: "a".repeat(64),
          origins: ["https://public.example"],
          files: [`${params.id}.fa`],
          folders: ["/fixtures/references"],
          download_bytes: 2048,
          licences: ["CC0 1.0"],
        }),
      );
    }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const address = {
    url: `http://127.0.0.1:${server.address().port}/v1`,
    token: "fixture",
    guardedPublicDownload: true,
  };
  const review = (input = {}) =>
    reviewReferenceDownload(address, {
      kind: "reference",
      id: "first",
      ...input,
    });
  const save = (networkMode) =>
    writeFile(
      settings,
      JSON.stringify({ networkConsent: "accepted", networkMode }),
    );

  assert.equal((await review()).consent.mode, "blocked");
  await save("full");
  const original = (await review()).consent;
  assert.deepEqual(original.origins, ["https://public.example"]);
  assert.deepEqual(original.folders, ["/fixtures/references"]);
  assert.equal(original.downloadBytes, 2048);
  assert.deepEqual(original.licences, ["CC0 1.0"]);
  const other = (await review({ id: "second", approval: original.approval }))
    .consent;
  await save("off");
  assert.equal(
    (await review({ id: "second", approval: other.approval })).consent.mode,
    "blocked",
  );
  assert.equal(launches.length, 0);

  await save("low");
  const fresh = (await review({ approval: original.approval })).consent;
  assert.equal(fresh.mode, "low");
  assert.notEqual(fresh.approval, original.approval);
  assert.equal(
    (await review({ approval: fresh.approval })).job.id,
    fresh.approval,
  );
  assert.equal(launches.length, 1);
  assert.equal(launches[0].network, "low");
  assert.equal(launches[0].allow_large_download, true);
  assert.ok((await review({ approval: fresh.approval })).consent.approval);
  assert.equal(launches.length, 1);
  const file = (folder) => ({
    installed: false,
    file: path.join(
      root,
      folder,
      "ancestry",
      "wgsextract-ancestry-hgdp1kg-v1.npz",
    ),
  });
  const ancestry = (data, approval) =>
    reviewReferenceDownload(
      address,
      { kind: "ancestry", id: "hgdp1kg-v1", approval },
      data,
    );
  const parent = file("references");
  const { consent } = await ancestry(parent);
  assert.ok(consent.files.includes(path.basename(parent.file)));
  assert.ok(
    consent.origins.some((origin) => {
      const url = new URL(origin);
      return url.protocol === "https:" && url.host === "github.com";
    }),
  );
  const changed = await ancestry(file("changed"), consent.approval);
  assert.ok(changed.consent.approval);
  assert.equal(launches.length, 1);
  assert.equal(
    (await ancestry(file("changed"), changed.consent.approval)).job.id,
    changed.consent.approval,
  );
  assert.deepEqual(launches[1], {
    ref: path.join(root, "changed"),
    network: "low",
    allow_large_download: true,
  });
  // #2177 / #2202: first-run analysis downloads strip network flags, forward origin, and enforce offline/single-use consent.
  const analysis = (approval, extra = {}) => reviewReferenceDownload(
    address,
    {
      kind: "analysis",
      id: "health/pgs",
      options: { input: "/fixtures/sample.vcf", build: "GRCh37", trait: "height", network: "full", download: true, ...extra },
      approval,
    },
    undefined,
    '{"surface":"tools"}',
  );
  await save("off");
  assert.equal((await analysis()).consent.mode, "blocked");
  await save("full");
  const pgsReview = (await analysis()).consent;
  assert.equal(pgsReview.mode, "full");
  assert.deepEqual(pgsReview.licences, ["CC0 1.0"]);
  const pgsLaunch = await analysis(pgsReview.approval);
  assert.equal(pgsLaunch.job.id, pgsReview.approval);
  assert.equal(launches[2].options.network, undefined);
  assert.equal(launches[2].options.download, undefined);
  assert.equal(launches[2].network, "full");
  assert.equal(origins[1], '{"surface":"tools"}');
  assert.ok((await analysis(pgsReview.approval)).consent.approval, "Analysis approval is single-use");
  assert.equal(launches.length, 3);
});

test("batch freshness refuses moved artifacts, changed content and files outside the allowed roots", async (t) => {
  const root = fileURLToPath(
    new URL(`../../../out/gui-test/${randomUUID()}/`, import.meta.url),
  );
  const folder = path.join(root, "allowed");
  await mkdir(folder, { recursive: true });
  t.after(() => rm(root, { recursive: true, force: true }));
  const record = async (target, text) => {
    await writeFile(target, text);
    await utimes(target, 1_700_000_000, 1_700_000_000);
    const info = await stat(target);
    return {
      path: target,
      mtime: info.mtime.toISOString(),
      exists: true,
      size_bytes: info.size,
      fingerprint: `wgse-fp1:${createHash("sha256").update(`wgse-fp1\0${info.size}\0${text}`).digest("hex")}`,
    };
  };
  const input = await record(path.join(folder, "input.bam"), "fixture");
  const output = await record(path.join(folder, "report.tsv"), "output");
  const fasta = await record(path.join(folder, "reference.fa"), ">1\nAAAA\n");
  const reference = { path: fasta.path, fingerprint: fasta.fingerprint };
  const snapshot = {
    status: "succeeded",
    finished: new Date().toISOString(),
    params: { input: input.path },
    result: { inputs: [input], outputs: [output], provenance: { reference } },
  };
  const check = () =>
    currentJobResult(snapshot, [folder], AbortSignal.timeout(5_000));
  assert.equal(await check(), true);
  await record(fasta.path, ">1\nTTTT\n");
  assert.equal(await check(), false);
  await record(fasta.path, ">1\nAAAA\n");
  snapshot.result.provenance.reference = { path: fasta.path };
  assert.equal(await check(), false);
  const outsideFasta = await record(
    path.join(root, "reference.fa"),
    ">1\nAAAA\n",
  );
  snapshot.result.provenance.reference = {
    path: outsideFasta.path,
    fingerprint: outsideFasta.fingerprint,
  };
  assert.equal(await check(), false);
  snapshot.result.provenance.reference = reference;
  const outside = await record(path.join(root, "outside.tsv"), "output");
  snapshot.result.outputs = [outside];
  assert.equal(await check(), false);
  snapshot.result.outputs = [output];
  await writeFile(input.path, "changed");
  await utimes(input.path, 1_700_000_000, 1_700_000_000);
  assert.equal(await check(), false);
  snapshot.result.inputs = [await record(input.path, "fixture")];
  await rm(output.path);
  assert.equal(await check(), false);
});

// A job server speaking the protocol in devdocs/job-server.md. `slow` runs until cancelled;
// `quick` finishes at once and logs the parameters it received, `noisy` the same with a 2 MiB log;
// anything else is refused. With --parent-pid PID it writes its own PID to server.pid and
// exits when PID does; with --refuse it prints an error line instead of starting.
const fakeServer = String.raw`
import { randomUUID } from "node:crypto";
import { createServer } from "node:http";
import { appendFileSync, writeFileSync } from "node:fs";
const parentPid = process.argv.includes("--parent-pid") ? Number(process.argv[process.argv.indexOf("--parent-pid") + 1]) : undefined;
if (process.argv.includes("--refuse")) {
  console.log(JSON.stringify({ error: { message: "Another server is using the state folder" } }));
  process.exit(1);
}
if (parentPid !== undefined) {
  const watch = () => { try { process.kill(parentPid, 0); } catch { process.exit(1); } };
  watch();
  writeFileSync("server.pid", String(process.pid));
  setInterval(watch, 100);
}
const token = randomUUID();
const apiPath = "/" + randomUUID() + "/v1";
const jobs = new Map();
const watchers = new Map();
let droppedReads = process.argv.includes("--drop-job-reads") ? 2 : 0;
let dropNextCancel = process.argv.includes("--drop-cancel");
function send(job, type, data) {
  job.events.push({ type, data });
  for (const response of watchers.get(job.id) ?? []) {
    response.write("event: " + type + "\ndata: " + JSON.stringify(data) + "\n\n");
    if (type === "status" && ["succeeded", "failed", "cancelled"].includes(data.status)) response.end();
  }
}
function finish(job, status, exitCode) {
  Object.assign(job, { status, exit_code: exitCode });
  // Like wgsextract serve, the record carries the run's result document without its schema, empty fields left out.
  if (status === "succeeded") job.result = { status: "ok", outputs: [{ path: "/data/sample.bam.cov.csv", role: "coverage", size_bytes: 12 }] };
  send(job, "status", { status });
}
const server = createServer(async (request, response) => {
  if (request.headers.authorization !== "Bearer " + token) {
    response.writeHead(401).end();
    return;
  }
  let body = "";
  for await (const chunk of request) body += chunk;
  const url = new URL(request.url, "http://x");
  if (!url.pathname.startsWith(apiPath + "/")) {
    response.writeHead(404).end();
    return;
  }
  const [, kind, ...rest] = url.pathname.slice(apiPath.length).split("/");
  if (request.method === "POST" && kind === "ops") {
    const operation = rest.join("/");
    if (!["slow", "quick", "noisy", "malformed", "missing", "lost", "gateway-error", "unconfirmed", "cancel-recovered"].includes(operation)) {
      response.writeHead(403, { "content-type": "application/json" });
      response.end(JSON.stringify({ error: { code: "path_not_allowed", message: "not allowed" } }));
      return;
    }
    const query = url.search;
    const id = request.headers["x-wgse-job-id"] ?? "job_" + (jobs.size + 1);
    const job = { id, status: "running", events: [], log: "params " + body + (query ? " query " + query : "") + "\n" };
    jobs.set(job.id, job);
    appendFileSync("executions", "server\n");
    if (operation === "lost" || operation === "unconfirmed") request.socket.destroy();
    else if (operation === "gateway-error") response.writeHead(502).end();
    else {
      const replies = { malformed: "{", missing: "{}", "cancel-recovered": "{" };
      response.writeHead(202, { "content-type": "application/json" }).end(replies[operation] ?? JSON.stringify(job));
    }
    if (operation === "unconfirmed") job.hideFromLookup = true;
    send(job, "status", { status: "running" });
    job.progress = { stage: "reading", message: "chr1", fraction: 0.5 };
    send(job, "progress", job.progress);
    if (operation === "noisy") job.log = "x".repeat(2 * 1024 * 1024) + "\nlast line\n";
    if (operation !== "slow" && operation !== "cancel-recovered") setTimeout(() => finish(job, "succeeded", 0), 50);
    return;
  }
  if (kind === "jobs" && rest.length === 0) {
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ jobs: [...jobs.values()] }));
    return;
  }
  const job = jobs.get(rest[0]);
  if (kind !== "jobs" || !job || job.hideFromLookup) {
    response.writeHead(404).end();
  } else if (request.method === "DELETE") {
    if (job.status !== "running") {
      response.writeHead(409).end();
      return;
    }
    if (dropNextCancel) {
      dropNextCancel = false;
      request.socket.destroy();
      return;
    }
    response.writeHead(202).end();
    if (!process.argv.includes("--stall-cancel")) setTimeout(() => finish(job, "cancelled", null), 50);
  } else if (rest[1] === "events") {
    if (process.argv.includes("--events-busy")) {
      response.writeHead(503, { "content-type": "application/json" }).end(JSON.stringify({ error: { code: "busy" } }));
      return;
    }
    response.writeHead(200, { "content-type": "text/event-stream" });
    response.write(": keepalive\n\n");
    watchers.set(job.id, [...(watchers.get(job.id) ?? []), response]);
    for (const event of job.events) response.write("event: " + event.type + "\ndata: " + JSON.stringify(event.data) + "\n\n");
    if (job.status !== "running") response.end();
  } else if (rest[1] === "log") {
    response.writeHead(200).end(job.log);
  } else if (droppedReads > 0) {
    droppedReads--;
    request.socket.destroy();
  } else {
    const { events, ...record } = job;
    response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(record));
  }
});
server.listen(0, "127.0.0.1", () => {
  console.log("starting up");
  console.log(JSON.stringify({ url: "http://127.0.0.1:" + server.address().port + apiPath + "/", token, client_job_ids: !process.argv.includes("--server-ids") }));
});
`;

async function withBundle(t) {
  const bundleRoot = await mkdtemp(
    path.join(tmpdir(), "wgsextract-gui-job-server-"),
  );
  const manager = createProcessManager({
    maxOutputBytes: 1_048_576,
    maxErrorBytes: 65_536,
  });
  // Windows can't remove the folder while the server still runs in it.
  t.after(async () => {
    await manager.terminateAllProcesses();
    await rm(bundleRoot, {
      recursive: true,
      force: true,
      maxRetries: 10,
      retryDelay: 200,
    });
  });
  await writeFile(path.join(bundleRoot, "server.mjs"), fakeServer);
  const startServer = (args = ["{{bundleRoot}}/server.mjs"]) =>
    createJobServer(
      { command: { executable: process.execPath, arguments: args } },
      bundleRoot,
      manager.runProcess,
    );
  return { bundleRoot, manager, startServer };
}

test("#1173: a locally launched server cannot publish an external job destination", async (t) => {
  const bundle = await withBundle(t);
  await writeFile(
    path.join(bundle.bundleRoot, "server.mjs"),
    'console.log(JSON.stringify({url:"https://genomes.example/v1",token:"synthetic-token"}));',
  );
  assert.equal(await bundle.startServer().address(), undefined);
});

test("#1173: job credentials and sample parameters never reach a non-loopback URL", async (t) => {
  t.mock.method(globalThis, "fetch", () => {
    throw new Error("unexpected network request");
  });
  for (const url of [
    "https://genomes.example/v1",
    "http://localhost:8080/v1",
    "http://0.0.0.0:8080/v1",
  ]) {
    const result = await startJob(
      { url, token: "synthetic-token" },
      randomUUID(),
      "quick",
      { input: "/private/sample.bam" },
    );
    assert.equal(result.kind, "rejected");
    assert.match(result.reason, /loopback/);
  }
});

test("#1173: redirects cannot forward a local job's sample parameters to another service", async (t) => {
  let unwantedRequests = 0;
  const sink = createServer((_request, response) => {
    unwantedRequests++;
    response.end();
  });
  await new Promise((resolve) => sink.listen(0, "127.0.0.1", resolve));
  const redirect = createServer((_request, response) =>
    response
      .writeHead(307, {
        location: `http://127.0.0.1:${sink.address().port}/unapproved`,
      })
      .end(),
  );
  await new Promise((resolve) => redirect.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    for (const server of [redirect, sink]) {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    }
  });
  const result = await startJob(
    {
      url: `http://127.0.0.1:${redirect.address().port}/v1`,
      token: "synthetic-token",
    },
    randomUUID(),
    "quick",
    { input: "/private/sample.bam" },
  );
  assert.equal(result.kind, "indeterminate");
  assert.equal(unwantedRequests, 0);
});

function action(operation, parameters = {}) {
  return {
    id: "coverage",
    title: "Coverage",
    command: {
      executable: process.execPath,
      arguments: [
        "-e",
        "require('node:fs').appendFileSync('executions', 'direct\\n'); console.log('ran the command')",
      ],
    },
    serverOperation: { operation, parameters },
  };
}

async function run(
  bundle,
  spec,
  jobServer,
  signal,
  resultSpec,
  onEvent,
  registerStop,
) {
  const events = [];
  const context = { fieldValues: { bam: "/data/sample.bam", ref: "" } };
  const result = await runActionPreferringServer(
    spec,
    context,
    signal,
    bundle.bundleRoot,
    bundle.manager.runProcess,
    jobServer,
    (event) => {
      events.push(event);
      onEvent?.(event);
    },
    resultSpec,
    registerStop,
  );
  return {
    result,
    events,
    output: events
      .filter((event) => event.type === "output")
      .map((event) => event.text)
      .join(""),
  };
}

test("an action with a serverOperation runs as a job, with its progress in the output", async (t) => {
  const bundle = await withBundle(t);
  const { result, events, output } = await run(
    bundle,
    action("quick", { input: "{{bam}}", ref: "{{ref}}", bins: true }),
    bundle.startServer(),
  );

  assert.equal(result.exitCode, 0);
  assert.ok(events.some((event) => event.type === "start"));
  assert.equal(events.at(-1).type, "complete");
  assert.match(output, /\[progress\] reading: chr1 \(50%\)/);
  assert.match(output, /\[job\] succeeded/);
  // An empty placeholder leaves its parameter out; non-string values are sent as written.
  assert.match(output, /params \{"input":"\/data\/sample\.bam","bins":true\}/);
  assert.doesNotMatch(output, /ran the command/);
});

test("#1591 a running CLI job server applies a changed network mode to the next job", async (t) => {
  const bundle = await withBundle(t);
  const script = path.join(bundle.bundleRoot, "run-wgsextract.sh");
  await writeFile(script, 'exec "$@"\n');
  await writeFile(
    path.join(bundle.bundleRoot, "run-wgsextract.ps1"),
    "$node, $rest = $args\n& $node @rest\nexit $LASTEXITCODE\n",
  );
  let mode = "full";
  const jobServer = createJobServer(
    {
      command: {
        executable: script,
        arguments: [process.execPath, "{{bundleRoot}}/server.mjs"],
      },
    },
    bundle.bundleRoot,
    bundle.manager.runProcess,
    async () => mode,
  );
  const first = await run(bundle, action("quick", {}), jobServer);
  const address = await jobServer.address();
  mode = "low";
  const second = await run(bundle, action("quick", {}), jobServer);

  assert.match(first.output, /"network":"full"/);
  assert.match(second.output, /"network":"low"/);
  assert.equal(await jobServer.address(), address);
});

test("an action with resultCard asks the job server for the job's card; others don't", async (t) => {
  const bundle = await withBundle(t);
  const jobServer = bundle.startServer();
  const plain = await run(
    bundle,
    action("quick", { input: "{{bam}}" }),
    jobServer,
  );
  const carded = await run(
    bundle,
    { ...action("quick", { input: "{{bam}}" }), resultCard: true },
    jobServer,
  );

  assert.doesNotMatch(plain.output, /query/);
  assert.match(
    carded.output,
    /params \{"input":"\/data\/sample\.bam"\} query \?card=1/,
  );
});

test("a job's result document is read from its record, which wgsextract serve sends without its schema", async (t) => {
  const bundle = await withBundle(t);
  const resultSpec = {
    format: "wgsextract.result/1",
    executables: [process.execPath],
  };
  const jobServer = bundle.startServer();

  const declared = await run(
    bundle,
    action("quick"),
    jobServer,
    undefined,
    resultSpec,
  );
  const undeclared = await run(bundle, action("quick"), jobServer);

  assert.equal(declared.result.resultDocument.status, "ok");
  assert.deepEqual(
    declared.result.resultDocument.outputs.map((output) => [
      output.role,
      output.path,
      output.sizeBytes,
    ]),
    [["coverage", "/data/sample.bam.cov.csv", 12]],
  );
  assert.deepEqual(declared.result.resultDocument.warnings, []);
  assert.equal(declared.events.at(-1).result.resultDocument.status, "ok");
  assert.equal(undeclared.result.resultDocument, undefined);
});

test("a job's result keeps the end of a large log, and streams all of it", async (t) => {
  const bundle = await withBundle(t);
  const { result, output } = await run(
    bundle,
    action("noisy"),
    bundle.startServer(),
  );

  assert.equal(result.exitCode, 0);
  assert.ok(output.length > 2 * 1024 * 1024);
  assert.ok(result.stdout.length <= 1_048_576);
  assert.equal(result.stdoutTruncated, true);
  assert.match(result.stdout, /last line\n$/);
});

for (const fault of [
  "malformed",
  "missing",
  "lost",
  "gateway-error",
  "unconfirmed",
]) {
  test(`#1235: an accepted job runs once when the submission reply is ${fault}`, async (t) => {
    const bundle = await withBundle(t);
    const running = run(bundle, action(fault), bundle.startServer());
    if (fault === "unconfirmed") {
      await assert.rejects(
        running,
        (error) =>
          typeof error.jobID === "string" &&
          error.message.includes(error.jobID),
      );
    } else {
      const { result, output } = await running;
      assert.equal(result.exitCode, 0);
      assert.match(output, /\[job\] succeeded/);
    }
    assert.equal(
      await readFile(path.join(bundle.bundleRoot, "executions"), "utf8"),
      "server\n",
    );
  });
}

test("#1235: a successful submission with a server-assigned ID still follows the job", async (t) => {
  const bundle = await withBundle(t);
  const { result, output } = await run(
    bundle,
    action("quick"),
    bundle.startServer(["{{bundleRoot}}/server.mjs", "--server-ids"]),
  );
  assert.equal(result.exitCode, 0);
  assert.match(output, /\[job\] succeeded/);
  assert.equal(
    await readFile(path.join(bundle.bundleRoot, "executions"), "utf8"),
    "server\n",
  );
});

test("#1235: an older server's lost reply does not report a fictitious recovery ID or rerun the command", async (t) => {
  const bundle = await withBundle(t);
  const jobServer = bundle.startServer([
    "{{bundleRoot}}/server.mjs",
    "--server-ids",
  ]);
  await assert.rejects(
    run(bundle, action("lost"), jobServer),
    (error) => error.jobID === null,
  );
  assert.equal(
    await readFile(path.join(bundle.bundleRoot, "executions"), "utf8"),
    "server\n",
  );
});

test("cancelling a server action cancels its job", async (t) => {
  const bundle = await withBundle(t);
  const jobServer = bundle.startServer();
  const controller = new AbortController();
  const running = run(
    bundle,
    action("slow"),
    jobServer,
    controller.signal,
    undefined,
    (event) => {
      if (event.type === "start") controller.abort();
    },
  );

  await assert.rejects(running, /Process cancelled\./);
  const address = await jobServer.address();
  const { jobs } = await (
    await fetch(`${address.url}/jobs`, {
      headers: { authorization: `Bearer ${address.token}` },
    })
  ).json();
  assert.deepEqual(
    jobs.map((job) => job.status),
    ["cancelled"],
  );
});

test("#1970: a late Stop and missing final log don't override a confirmed success", async (t) => {
  const bundle = await withBundle(t);
  const fetchJob = globalThis.fetch;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (new URL(url).pathname.endsWith("/log"))
      throw new TypeError("log connection failed");
    return fetchJob(url, options);
  });
  let stop, stopResult;
  const { result, output } = await run(
    bundle,
    action("quick"),
    bundle.startServer(),
    undefined,
    undefined,
    (event) => {
      if (event.type === "output" && event.text.includes("[job] succeeded"))
        stopResult = stop();
    },
    (handler) => {
      stop = handler;
    },
  );
  await stopResult;
  assert.equal(result.exitCode, 0);
  assert.match(output, /\[job\] succeeded/);
});

test("#1970: a rejected Stop does not drop the running job and can be retried", async (t) => {
  const bundle = await withBundle(t);
  const fetchJob = globalThis.fetch;
  let rejectNextStop = true;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options?.method === "DELETE" && rejectNextStop) {
      rejectNextStop = false;
      return new Response(null, { status: 500 });
    }
    return fetchJob(url, options);
  });
  const ready = Promise.withResolvers();
  const running = run(
    bundle,
    action("slow"),
    bundle.startServer(),
    undefined,
    undefined,
    undefined,
    ready.resolve,
  );
  const stop = await ready.promise;
  await assert.rejects(stop(), /HTTP 500/);
  await stop();
  await assert.rejects(running, /Process cancelled\./);
});

test("#1970: an accepted Stop that stalls is bounded and keeps the server recovery ID", async (t) => {
  const bundle = await withBundle(t);
  const server = bundle.startServer([
    "{{bundleRoot}}/server.mjs",
    "--stall-cancel",
  ]);
  const ready = Promise.withResolvers();
  const started = Promise.withResolvers();
  const running = run(
    bundle,
    action("slow"),
    server,
    undefined,
    undefined,
    (event) => {
      if (event.type === "output" && event.text.includes("[job] running"))
        started.resolve();
    },
    ready.resolve,
  );
  const stop = await ready.promise;
  await started.promise;
  const address = await server.address();
  const {
    jobs: [job],
  } = await (
    await fetch(`${address.url}/jobs`, {
      headers: { authorization: `Bearer ${address.token}` },
    })
  ).json();
  const outcome = assert.rejects(running, (error) => error.jobID === job.id);
  t.mock.timers.enable({ apis: ["setTimeout"] });
  try {
    await stop();
    t.mock.timers.tick(60_000);
    await outcome;
  } finally {
    t.mock.timers.reset();
  }
});

test("#1711: busy event streams and transient poll failures keep following the original job", async (t) => {
  const bundle = await withBundle(t);
  const server = bundle.startServer([
    "{{bundleRoot}}/server.mjs",
    "--events-busy",
    "--drop-job-reads",
  ]);
  const { result, output } = await run(bundle, action("quick"), server);
  assert.equal(result.exitCode, 0);
  assert.match(output, /\[progress\] reading: chr1 \(50%\)/);
  assert.match(output, /\[job\] succeeded/);
  assert.equal(
    await readFile(path.join(bundle.bundleRoot, "executions"), "utf8"),
    "server\n",
  );
});

test("#1711: cancelling an action while polling still cancels its job", async (t) => {
  const bundle = await withBundle(t);
  const server = bundle.startServer([
    "{{bundleRoot}}/server.mjs",
    "--events-busy",
    "--drop-cancel",
  ]);
  const controller = new AbortController();
  const running = run(
    bundle,
    action("slow"),
    server,
    controller.signal,
    undefined,
    (event) => {
      if (event.type === "output" && event.text.includes("[job] running"))
        controller.abort();
    },
  );
  await assert.rejects(running, /Process cancelled\./);
  const address = await server.address();
  const { jobs } = await (
    await fetch(`${address.url}/jobs`, {
      headers: { authorization: `Bearer ${address.token}` },
    })
  ).json();
  assert.deepEqual(
    jobs.map((job) => job.status),
    ["cancelled"],
  );
});

test("#1235: a recovered job is cancelled even when the action stream has already closed", async (t) => {
  const bundle = await withBundle(t);
  const jobServer = bundle.startServer();
  const controller = new AbortController();
  const fetchJob = globalThis.fetch;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const response = await fetchJob(url, options);
    if (options?.method === "POST") controller.abort();
    return response;
  });
  await assert.rejects(
    run(
      bundle,
      action("cancel-recovered"),
      jobServer,
      controller.signal,
      undefined,
      (event) => {
        assert.notEqual(event.type, "start");
      },
    ),
    /Process cancelled/,
  );
  const address = await jobServer.address();
  const { jobs } = await (
    await fetchJob(`${address.url}/jobs`, {
      headers: { authorization: `Bearer ${address.token}` },
    })
  ).json();
  assert.deepEqual(
    jobs.map((job) => job.status),
    ["cancelled"],
  );
});

test("an action runs its command when the job server refuses the job", async (t) => {
  const bundle = await withBundle(t);
  const { result, output } = await run(
    bundle,
    action("refused"),
    bundle.startServer(),
  );

  assert.equal(result.exitCode, 0);
  assert.match(output, /ran the command/);
});

test("an action runs its command when the job server can't start", async (t) => {
  const bundle = await withBundle(t);
  const { result, output } = await run(
    bundle,
    action("quick"),
    bundle.startServer(["-e", "process.exit(3)"]),
  );

  assert.equal(result.exitCode, 0);
  assert.match(output, /ran the command/);
});

test("a job server refusing to start is reported as such, and the action runs its command", async (t) => {
  const bundle = await withBundle(t);
  const warn = t.mock.method(console, "warn", () => {});
  const { result, output } = await run(
    bundle,
    action("quick"),
    bundle.startServer(["{{bundleRoot}}/server.mjs", "--refuse"]),
  );

  assert.equal(result.exitCode, 0);
  assert.match(output, /ran the command/);
  const warnings = warn.mock.calls.map((call) => String(call.arguments[0]));
  assert.ok(
    warnings.some((text) =>
      /refused to start: Another server is using the state folder/.test(text),
    ),
    warnings.join("\n"),
  );
});

// #523 review: a server outliving a hard-killed app kept its state locked, so later ones couldn't start.
test("a job server given {{appPid}} exits when the app is killed", async (t) => {
  const bundle = await withBundle(t);
  const app = String.raw`
    const { createProcessManager } = await import(${JSON.stringify(new URL("../dist/web/src/server/process-runner.js", import.meta.url).href)});
    const { createJobServer } = await import(${JSON.stringify(new URL("../dist/web/src/server/job-server.js", import.meta.url).href)});
    const { runProcess } = createProcessManager({ maxOutputBytes: 65536, maxErrorBytes: 65536 });
    const server = createJobServer({ command: { executable: process.execPath, arguments: ["{{bundleRoot}}/server.mjs", "--parent-pid", "{{appPid}}"] } }, process.cwd(), runProcess);
    console.log((await server.address()) ? "ready" : "unavailable");
  `;
  const child = spawn(process.execPath, ["--input-type=module", "-e", app], {
    cwd: bundle.bundleRoot,
    stdio: ["ignore", "pipe", "inherit"],
  });
  t.after(() => child.kill("SIGKILL"));
  const [line] = await once(child.stdout, "data");
  assert.equal(String(line).trim(), "ready");
  const serverPid = Number(
    await readFile(path.join(bundle.bundleRoot, "server.pid"), "utf8"),
  );
  assert.ok(isAlive(serverPid));

  child.kill("SIGKILL");
  const deadline = Date.now() + 10_000;
  while (isAlive(serverPid) && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  assert.equal(isAlive(serverPid), false);
});

function isAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

test("#1459: the next job succeeds on a new server immediately after terminate-all", async (t) => {
  const bundle = await withBundle(t);
  const jobServer = bundle.startServer();
  const first = await jobServer.address();
  assert.ok(first);
  await bundle.manager.terminateAllProcesses();

  const { result, events, output } = await run(
    bundle,
    action("quick"),
    jobServer,
  );
  assert.equal(result.exitCode, 0);
  assert.match(output, /\[job\] succeeded/);
  assert.equal(
    events.filter((event) => event.type === "submission-pending").length,
    1,
    "no retry against a stale address",
  );
  const replacement = await jobServer.address();
  assert.ok(replacement);
  assert.notEqual(replacement.token, first.token);
});

// POSIX-only: Windows stops the tree with `taskkill /T /F`, so the fixture's SIGTERM
// handler never runs to release its lock file.
test(
  "#2197: stop awaits a slow-exiting server before starting a replacement with exclusive lock",
  { skip: process.platform === "win32" },
  async (t) => {
    const bundleRoot = await mkdtemp(
      path.join(tmpdir(), "wgsextract-gui-slow-stop-"),
    );
    const { terminateProcessTree } = await import("../dist/web/src/server/process-tree.js");
    const firstStopRequested = Promise.withResolvers();
    const releaseFirstStop = Promise.withResolvers();
    let firstPid;
    let stubbornPid;
    let cleaningUp = false;
    const manager = createProcessManager({
      maxOutputBytes: 65_536,
      maxErrorBytes: 65_536,
      terminationGraceMs: 250,
      terminateTree: async (pid, graceMs, signal) => {
        if (pid === firstPid) {
          firstStopRequested.resolve();
          await releaseFirstStop.promise;
        }
        // Use real escalation for the SIGTERM-ignoring child; graceful exits
        // must release the lock without racing the SIGKILL deadline.
        if (pid === stubbornPid || cleaningUp) {
          await terminateProcessTree(pid, graceMs, signal);
        } else {
          process.kill(-pid, "SIGTERM");
        }
      },
    });
    t.after(async () => {
      cleaningUp = true;
      releaseFirstStop.resolve();
      await manager.terminateAllProcesses();
      await rm(bundleRoot, {
        recursive: true,
        force: true,
        maxRetries: 10,
        retryDelay: 200,
      });
    });
    const lockedServer = String.raw`
    import { randomUUID } from "node:crypto";
    import { closeSync, openSync, unlinkSync, writeFileSync } from "node:fs";
    import { createServer } from "node:http";
    const lockFile = "jobs.lock";
    let fd;
    try {
      fd = openSync(lockFile, "wx");
    } catch {
      console.log(JSON.stringify({ error: { message: "jobs directory lock held" } }));
      process.exit(1);
    }
    writeFileSync("server.pid", String(process.pid));
    const release = () => {
      try { closeSync(fd); } catch {}
      try { unlinkSync(lockFile); } catch {}
    };
    if (process.argv.includes("--ignore-term")) {
      process.on("SIGTERM", () => {});
    } else {
      process.on("SIGTERM", () => { release(); process.exit(0); });
    }
    const server = createServer((_req, res) => res.writeHead(200).end("{}"));
    server.listen(0, "127.0.0.1", () => {
      console.log(JSON.stringify({ url: "http://127.0.0.1:" + server.address().port + "/v1", token: randomUUID() }));
    });
  `;
    await writeFile(path.join(bundleRoot, "locked.mjs"), lockedServer);

    const runProcess = t.mock.fn(manager.runProcess);
    const startLockedServer = (...args) => createJobServer(
      {
        command: {
          executable: process.execPath,
          arguments: ["{{bundleRoot}}/locked.mjs", ...args],
        },
      },
      bundleRoot,
      runProcess,
    );
    const slowServer = startLockedServer();
    const first = await slowServer.address();
    assert.ok(first);
    firstPid = Number(await readFile(path.join(bundleRoot, "server.pid"), "utf8"));
    assert.equal(isAlive(firstPid), true);

    const contender = startLockedServer();
    assert.equal(await contender.address(), undefined);
    assert.equal(contender.startupLog().at(-1), "refused", "the first server holds the lock");

    // Hold the first server alive until the replacement has been requested.
    const stopPromise = slowServer.stop(first);
    const launchesBeforeStop = runProcess.mock.callCount();
    const replacementPromise = slowServer.address();
    await firstStopRequested.promise;
    assert.equal(isAlive(firstPid), true);
    assert.equal(runProcess.mock.callCount(), launchesBeforeStop, "no replacement while the lock is held");
    releaseFirstStop.resolve();
    await stopPromise;
    assert.equal(
      isAlive(firstPid),
      false,
      "stop() must not resolve before the old server exits",
    );
    const replacement = await replacementPromise;
    assert.ok(
      replacement,
      "replacement must acquire the exclusive lock cleanly after the old server exits",
    );
    assert.notEqual(replacement.token, first.token);
    await slowServer.stop(replacement);

    const stubborn = startLockedServer("--ignore-term");
    const stubbornAddr = await stubborn.address();
    assert.ok(stubbornAddr);
    stubbornPid = Number(await readFile(path.join(bundleRoot, "server.pid"), "utf8"));
    assert.equal(isAlive(stubbornPid), true);
    await stubborn.stop(stubbornAddr);
    assert.equal(
      isAlive(stubbornPid),
      false,
      "stop() escalates a SIGTERM-ignoring server to SIGKILL",
    );
  },
);

const stopTimeoutMs = 5_000;

async function expectJobServerStopTimeout(t, attempt, expected, beforeTimeout = nextTurn) {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  try {
    const rejected = assert.rejects(attempt(), expected);
    // Let any pending tree-stop failure settle, or wait for a specific process event.
    await Promise.race([beforeTimeout(), rejected]);
    t.mock.timers.tick(stopTimeoutMs);
    await rejected;
  } finally {
    // Successful stops below wait on real process exit, not the mocked clock.
    t.mock.timers.reset();
  }
}

test("#2197: stop rejects when a hung process never exits and blocks restarts until it exits", async (t) => {
  const bundleRoot = await mkdtemp(
    path.join(tmpdir(), "wgsextract-gui-hung-stop-"),
  );
  t.after(() => rm(bundleRoot, { recursive: true, force: true }));
  let aborted = false;
  let spawnCount = 0;
  let releaseFirst;
  let releaseSecond;
  const hungRunProcess = (_exec, _args, options) => {
    spawnCount += 1;
    const generation = spawnCount;
    return new Promise((resolve) => {
      if (generation === 1) {
        releaseFirst = () =>
          resolve({ exitCode: 0, signal: null, stdout: "", stderr: "" });
        options.signal?.addEventListener(
          "abort",
          () => {
            aborted = true;
          },
          { once: true },
        );
      } else {
        releaseSecond = () =>
          resolve({ exitCode: 0, signal: null, stdout: "", stderr: "" });
        options.signal?.addEventListener("abort", () => releaseSecond(), {
          once: true,
        });
      }
      queueMicrotask(() => {
        options.onStdout?.(
          JSON.stringify({
            url: `http://127.0.0.1:${41233 + generation}/v1`,
            token: `hung-token-${generation}`,
          }) + "\n",
        );
      });
    });
  };
  const server = createJobServer(
    { command: { executable: process.execPath, arguments: ["-e", ""] } },
    bundleRoot,
    hungRunProcess,
    undefined,
    { stopTimeoutMs },
  );
  const addr = await server.address();
  assert.equal(addr?.token, "hung-token-1");
  assert.equal(spawnCount, 1);

  await expectJobServerStopTimeout(
    t,
    () => server.stop(addr),
    /Timed out waiting for job server to stop/,
  );
  assert.equal(aborted, true);
  assert.equal(server.activeAddress(), undefined);

  // While the first server has not exited, neither address() nor another stop() starts a second server.
  await expectJobServerStopTimeout(
    t,
    () => server.address(),
    (error) =>
      error.status === 503 &&
      error.code === "job_server_stopping" &&
      /Job server is still stopping/.test(error.message),
  );
  assert.equal(
    spawnCount,
    1,
    "must not start a second server before the first process exits",
  );

  await expectJobServerStopTimeout(
    t,
    () => server.stop(),
    (error) =>
      error.status === 503 &&
      error.code === "job_server_stopping" &&
      /Job server is still stopping/.test(error.message),
  );
  assert.equal(
    spawnCount,
    1,
    "retrying stop must keep the startup barrier while the first process is alive",
  );

  // Once the first server finally exits, a replacement starts cleanly.
  releaseFirst();
  await server.stop();
  const replacement = await server.address();
  assert.equal(replacement?.token, "hung-token-2");
  assert.equal(spawnCount, 2);
  await server.stop(replacement);
});

test("#2197: job server stop fails and blocks restart when process-tree termination fails while child stays alive", async (t) => {
  const bundleRoot = await mkdtemp(
    path.join(tmpdir(), "wgsextract-gui-kill-fail-"),
  );
  let failKill = true;
  const manager = createProcessManager({
    maxOutputBytes: 65_536,
    maxErrorBytes: 65_536,
    terminateTree: async (pid) => {
      if (failKill) throw new Error("simulated tree kill failure");
      try {
        process.kill(pid, process.platform === "win32" ? undefined : "SIGKILL");
      } catch {
        // Already exited.
      }
    },
  });
  let firstPid;
  t.after(async () => {
    failKill = false;
    if (firstPid != null && isAlive(firstPid)) {
      try {
        process.kill(
          firstPid,
          process.platform === "win32" ? undefined : "SIGKILL",
        );
      } catch {
        // Already exited.
      }
    }
    await manager.terminateAllProcesses().catch(() => undefined);
    await rm(bundleRoot, {
      recursive: true,
      force: true,
      maxRetries: 10,
      retryDelay: 200,
    });
  });

  await writeFile(
    path.join(bundleRoot, "stubborn.mjs"),
    String.raw`
    import { randomUUID } from "node:crypto";
    import { writeFileSync } from "node:fs";
    import { createServer } from "node:http";
    writeFileSync("server.pid", String(process.pid));
    const server = createServer((_req, res) => res.writeHead(200).end("{}"));
    server.listen(0, "127.0.0.1", () => {
      console.log(JSON.stringify({ url: "http://127.0.0.1:" + server.address().port + "/v1", token: randomUUID() }));
    });
  `,
  );

  const server = createJobServer(
    {
      command: {
        executable: process.execPath,
        arguments: ["{{bundleRoot}}/stubborn.mjs"],
      },
    },
    bundleRoot,
    manager.runProcess,
    undefined,
    { stopTimeoutMs },
  );
  const first = await server.address();
  assert.ok(first);
  firstPid = Number(
    await readFile(path.join(bundleRoot, "server.pid"), "utf8"),
  );
  assert.equal(isAlive(firstPid), true);

  // Even though runProcess rejects with "Process cancelled." after terminateTree fails,
  // stop() must wait on confirmed exit, time out, and keep blocking replacements.
  await expectJobServerStopTimeout(
    t,
    () => server.stop(first),
    /Timed out waiting for job server to stop/,
  );
  assert.equal(isAlive(firstPid), true);
  await expectJobServerStopTimeout(t, () => server.address(), /Job server is still stopping/);
  assert.equal(
    Number(await readFile(path.join(bundleRoot, "server.pid"), "utf8")),
    firstPid,
    "no second server spawned",
  );

  // Once the first child actually exits, the barrier clears and a replacement starts cleanly.
  failKill = false;
  process.kill(firstPid, process.platform === "win32" ? undefined : "SIGKILL");
  await server.stop();
  const replacement = await server.address();
  assert.ok(replacement);
  assert.notEqual(replacement.token, first.token);
  await server.stop(replacement);
});

test(
  "#2254: createJobServer keeps restart barrier after failed stop when wrapper exits while descendant stays alive, then recovers",
  // Leave room for both real server launches to use the default startup budget.
  { skip: process.platform === "win32", timeout: 150_000 },
  async (t) => {
    const bundleRoot = await mkdtemp(
      path.join(tmpdir(), "wgsextract-gui-wrapper-descendant-"),
    );
    const { isProcessGroupAlive, terminateProcessTree } = await import("../dist/web/src/server/process-tree.js");
    const wrapperClosed = Promise.withResolvers();
    let failKill = true;
    const manager = createProcessManager({
      maxOutputBytes: 65_536,
      maxErrorBytes: 65_536,
      treeExitPollMs: 25,
      terminateTree: async (pid, graceMs, signal) => {
        if (failKill) throw new Error("simulated wrapper tree kill failure");
        await terminateProcessTree(pid, graceMs, signal);
      },
      isTreeAlive: (pid) => {
        // Failed-stop liveness checks begin after the wrapper has exited and closed stdio.
        wrapperClosed.resolve();
        return isProcessGroupAlive(pid);
      },
    });
    let wrapperPid;
    let descendantPid;
    t.after(async () => {
      failKill = false;
      for (const pid of [descendantPid, wrapperPid]) {
        if (pid != null && isAlive(pid)) {
          try {
            process.kill(pid, "SIGKILL");
          } catch {
            // Already exited.
          }
        }
      }
      await manager.terminateAllProcesses().catch(() => undefined);
      await rm(bundleRoot, {
        recursive: true,
        force: true,
        maxRetries: 10,
        retryDelay: 200,
      });
    });

    // Wrapper launches a descendant HTTP server with stdio closed, prints the ready line,
    // and stays alive until killed so we can simulate the wrapper dying while the descendant survives.
    await writeFile(
      path.join(bundleRoot, "descendant-server.mjs"),
      String.raw`
      import { randomUUID } from "node:crypto";
      import { writeFileSync } from "node:fs";
      import { createServer } from "node:http";
      const readyFile = process.argv[2];
      const server = createServer((_req, res) => res.writeHead(200).end("{}"));
      server.listen(0, "127.0.0.1", () => {
        writeFileSync("descendant.pid", String(process.pid));
        writeFileSync(readyFile, JSON.stringify({
          url: "http://127.0.0.1:" + server.address().port + "/v1",
          token: randomUUID(),
        }));
      });
    `,
    );
    await writeFile(
      path.join(bundleRoot, "wrapper.sh"),
      [
        "#!/bin/sh",
        "rm -f ready.json",
        "echo $$ > wrapper.pid",
        `"${process.execPath}" descendant-server.mjs ready.json </dev/null >/dev/null 2>&1 &`,
        "while [ ! -s ready.json ]; do sleep 0.02; done",
        "cat ready.json",
        "echo",
        "while :; do sleep 1 </dev/null >/dev/null 2>&1; done",
        "",
      ].join("\n"),
    );

    const server = createJobServer(
      {
        command: {
          executable: "/bin/sh",
          arguments: ["{{bundleRoot}}/wrapper.sh"],
        },
      },
      bundleRoot,
      manager.runProcess,
      undefined,
      { stopTimeoutMs },
    );
    const first = await server.address();
    assert.ok(first);
    wrapperPid = Number(await readFile(path.join(bundleRoot, "wrapper.pid"), "utf8"));
    descendantPid = Number(await readFile(path.join(bundleRoot, "descendant.pid"), "utf8"));
    assert.equal(isAlive(wrapperPid), true);
    assert.equal(isAlive(descendantPid), true);

    // Expire the failed stop only after the wrapper dies and closes stdio with its descendant still alive.
    await expectJobServerStopTimeout(
      t,
      () => server.stop(first),
      /Timed out waiting for job server to stop/,
      () => {
        process.kill(wrapperPid, "SIGKILL");
        return wrapperClosed.promise;
      },
    );
    assert.equal(isAlive(wrapperPid), false, "wrapper exited and closed stdio");
    assert.equal(isAlive(descendantPid), true, "descendant job server is still alive");

    // Restart barrier must remain active even though the wrapper exited and closed stdio.
    await expectJobServerStopTimeout(t, () => server.address(), /Job server is still stopping/);
    assert.equal(
      Number(await readFile(path.join(bundleRoot, "descendant.pid"), "utf8")),
      descendantPid,
      "no second server spawned while descendant stays alive",
    );

    // Recovery: retrying stop once tree termination succeeds kills the descendant and clears the barrier.
    failKill = false;
    await server.stop();
    assert.equal(isAlive(descendantPid), false, "retried stop killed lingering descendant");
    const replacement = await server.address();
    assert.ok(replacement);
    assert.notEqual(replacement.token, first.token);
    descendantPid = Number(await readFile(path.join(bundleRoot, "descendant.pid"), "utf8"));
    wrapperPid = Number(await readFile(path.join(bundleRoot, "wrapper.pid"), "utf8"));
    await server.stop(replacement);
  },
);

test("#2644: bridge keep-alive reuses loopback sockets and destroyBridgeAgent closes them cleanly", async (t) => {
  let connections = 0;
  const server = createServer((_request, response) => {
    response.writeHead(200, { "content-type": "application/json" });
    response.end('{"ok":true}');
  });
  server.on("connection", () => {
    connections += 1;
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    destroyBridgeAgent();
    await new Promise((resolve) => server.close(resolve));
  });

  const address = {
    url: `http://127.0.0.1:${server.address().port}/v1`,
    token: "keepalive-test",
  };
  for (let i = 0; i < 3; i += 1) {
    const response = await openJobServerResponse(address, "GET", "/v1/health", {}, undefined);
    for await (const _chunk of response) {
      // Drain body so the socket returns to the keep-alive pool.
    }
    await nextTurn();
  }
  assert.equal(connections, 1, "sequential bridge requests should reuse one loopback TCP socket");
});

test("#2644: 16 concurrent SSE bridge streams never starve ordinary cancellation or status requests", async (t) => {
  const openStreams = [];
  const server = createServer((request, response) => {
    if (request.url?.endsWith("/events")) {
      response.writeHead(200, {
        "content-type": "text/event-stream",
        connection: "close",
      });
      response.write(": keepalive\n\n");
      openStreams.push(response);
      return;
    }
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ method: request.method, url: request.url }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const controllers = [];
  t.after(async () => {
    for (const controller of controllers) controller.abort();
    for (const stream of openStreams) stream.end();
    destroyBridgeAgent();
    await new Promise((resolve) => server.close(resolve));
  });

  const address = {
    url: `http://127.0.0.1:${server.address().port}/v1`,
    token: "stream-pool-test",
  };

  // Occupy all 16 SSE stream slots.
  const streamResponses = await Promise.all(
    Array.from({ length: 16 }, (_, index) => {
      const controller = new AbortController();
      controllers.push(controller);
      return openJobServerResponse(
        address,
        "GET",
        `/v1/jobs/job-${index}/events`,
        {},
        undefined,
        controller.signal,
        AbortSignal.timeout(2_000),
      );
    }),
  );
  assert.equal(streamResponses.length, 16);

  // Ordinary cancellation and status requests must complete immediately without queuing behind SSE.
  for (const [method, target] of [
    ["DELETE", "/v1/jobs/job-0"],
    ["GET", "/v1/jobs"],
  ]) {
    const response = await openJobServerResponse(
      address,
      method,
      target,
      {},
      undefined,
      AbortSignal.timeout(2_000),
    );
    const chunks = [];
    for await (const chunk of response) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    assert.deepEqual(body, { method, url: target });
  }
  for (const response of streamResponses) response.destroy();
});

test("#2644: idle bridge keep-alive sockets are unrefed and never block process exit", async (t) => {
  const server = createServer((_request, response) => {
    response.writeHead(200, { "content-type": "application/json" });
    response.end('{"ok":true}');
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });

  const clientModule = new URL("../dist/web/src/server/job-server-client.js", import.meta.url).href;
  const script = `
    const { openJobServerResponse } = await import(${JSON.stringify(clientModule)});
    const address = { url: ${JSON.stringify(`http://127.0.0.1:${server.address().port}/v1`)}, token: "unref-test" };
    const response = await openJobServerResponse(address, "GET", "/v1/health", {}, undefined);
    for await (const _chunk of response) {}
  `;
  const startedAt = Date.now();
  const child = spawn(process.execPath, ["--input-type=module", "-e", script], {
    stdio: ["ignore", "pipe", "pipe"],
  });
  const stderr = [];
  child.stderr.on("data", (chunk) => stderr.push(chunk));
  const [code, signal] = await Promise.race([
    once(child, "exit"),
    new Promise((_, reject) => setTimeout(() => {
      child.kill("SIGKILL");
      reject(new Error("Child process hung on idle keep-alive bridge socket"));
    }, 3_000)),
  ]);
  const elapsed = Date.now() - startedAt;
  assert.equal(signal, null);
  assert.equal(code, 0, Buffer.concat(stderr).toString("utf8"));
  assert.ok(elapsed < 2_500, `Expected prompt exit without waiting for 4s/610s timeout (${elapsed}ms)`);
});
