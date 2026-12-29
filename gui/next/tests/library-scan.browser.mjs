import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { once } from "node:events";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { after } from "node:test";
import { fileURLToPath } from "node:url";
import { assertMainFits, launchBrowser, pressTab } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { advancePoll, withPausedPollClock } from "./poll-clock.mjs";

const token = "scan-fixture-token";
const scanId = "d".repeat(32);

function scanFile(id, folder, name, role) {
  return {
    id,
    path: `${folder}/${name}`,
    name,
    role,
    origin: "lab",
    size: 1024,
    folder: "",
    include: true,
  };
}

function proposal(key, name, folder, files) {
  return {
    key,
    kind: "genome",
    name,
    sample_id: key.toUpperCase(),
    folder,
    include: true,
    lab_count: files.length,
    generated_count: 0,
    files,
  };
}

function plan(depth, entries, limited) {
  return {
    schema: "wgsextract.mygenomes-plan/1",
    scanned: ["/data/family"],
    layout: "auto",
    origin_mode: "auto",
    depth,
    ...(limited ? { limited } : {}),
    entries,
    singlets: [],
  };
}

const alice = proposal("s101", "S101", "/data/family/Alice", [
  scanFile(0, "/data/family/Alice", "S101_wgs.bam", "alignment"),
]);
const bob = proposal("s202", "S202", "/data/family/deep/l1/l2/l3/l4/l5/l6/l7/l8/Bob", [
  scanFile(1, "/data/family/deep/l1/l2/l3/l4/l5/l6/l7/l8/Bob", "S202_R1.fastq.gz", "fastq"),
]);

// A job server holding the deep scan until the test lets it finish.
const fileCleanups = [];
const fileAbort = new AbortController();
let sharedHarnessPromise;
let currentFixture = null;

after(async () => {
  fileAbort.abort();
  if (sharedHarnessPromise) {
    await sharedHarnessPromise.catch(() => undefined);
  }
  const errors = [];
  for (const cleanup of fileCleanups.splice(0).reverse()) {
    try {
      await cleanup();
    } catch (error) {
      errors.push(error);
    }
  }
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Shared scan test harness cleanup failed");
});

function createFixture({ people = [], onLibraryGet, onQuickScan, onDeepScan } = {}) {
  let generation = 1;
  const version = () => generation.toString(16).padStart(64, "0");
  // `statusFailures` progress checks fail; `conflicts` imports find the
  // library changed by another session first; `importRefusals` imports are
  // refused as given. With `race` set, a progress check is held until a
  // cancel arrives, then answers "done" before ("get-first") or after
  // ("delete-first") the cancel's reply.
  const state = {
    deepStarts: 0,
    progressChecks: 0,
    cancelled: 0,
    quickStarts: 0,
    quickId: undefined,
    finish: false,
    deepPlan: undefined,
    statusFailures: 0,
    cancelFailures: 0,
    conflicts: 0,
    importRefusals: [],
    importedItems: [],
    refreshRequired: false,
    libraryFailures: 0,
    truncated: false,
    race: undefined,
    raceHeld: false,
    raceAnswered: false,
    imports: [],
    importBytes: [],
    scanBodies: [],
    scanVersions: [],
    quickEntries: [alice],
    quickLimited: { reason: "depth", limit: 8 },
  };
  return {
    people,
    onLibraryGet,
    onQuickScan,
    onDeepScan,
    state,
    version,
    nextPersonId: () => generation.toString(16).padStart(32, "a"),
    changeLibrary: () => {
      generation++;
    },
  };
}

async function handleFixtureRequest(fixture, request, response) {
  const { people, onLibraryGet, onQuickScan, onDeepScan, state, version, nextPersonId, changeLibrary } = fixture;
  const url = new URL(request.url, "http://127.0.0.1");
  const send = (status, body) =>
    response.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(body));
  if (request.headers.authorization !== `Bearer ${token}`) return send(401, { error: { code: "unauthorized" } });
  if (request.method === "GET" && url.pathname === "/v1/") return send(200, { name: "wgsextract", version: "fixture" });
  if (request.method === "GET" && url.pathname === "/v1/library") {
    onLibraryGet?.();
    if (state.libraryFailures > 0) {
      state.libraryFailures--;
      return send(500, { error: { code: "internal" } });
    }
    return send(200, { people, unassigned: [], unlisted: [], truncated: state.truncated, version: version() });
  }
  if (request.method === "GET" && url.pathname === "/v1/disks") return send(200, { disks: [] });
  if (state.quickId && request.method === "DELETE" && url.pathname === `/v1/library/scan/${state.quickId}`) {
    const quickId = state.quickId;
    state.quickId = undefined;
    return send(200, { scan_id: quickId, state: "cancelled", progress: { folders: 1, entries: 1, files: 1 } });
  }
  if (url.pathname === `/v1/library/scan/${scanId}`) {
    if (request.method === "GET") state.progressChecks += 1;
    const progress = { folders: 12, entries: 40, files: 1 };
    if (request.method === "GET" && state.statusFailures > 0) {
      state.statusFailures -= 1;
      return send(500, { error: { code: "internal" } });
    }
    const done = () =>
      send(200, {
        scan_id: scanId,
        state: "done",
        progress: { folders: 20, entries: 60, files: 2 },
        plan: state.deepPlan ?? plan("deep", [alice, bob]),
      });
    if (request.method === "GET" && state.race && !state.raceHeld) {
      state.raceHeld = true;
      state.raceStarted?.resolve();
      await new Promise((resolve) => (state.releaseHeld = resolve));
      done();
      state.raceAnswered = true;
      return;
    }
    if (request.method === "DELETE" && state.cancelFailures > 0) {
      state.cancelFailures -= 1;
      return send(500, { error: { code: "internal" } });
    }
    if (request.method === "DELETE" && state.race) {
      state.cancelled += 1;
      state.deepState = "cancelled";
      const reply = () => send(200, { scan_id: scanId, state: "cancelled", progress });
      if (state.race === "get-first") {
        state.releaseHeld();
        await state.secondReplyGate?.promise;
        reply();
      } else {
        reply();
        void state.secondReplyGate?.promise.then(() => state.releaseHeld?.());
      }
      return;
    }
    if (request.method === "DELETE") {
      state.cancelled += 1;
      state.deepState = "cancelled";
      return send(200, { scan_id: scanId, state: "running", progress });
    }
    if (state.deepState === "cancelled") return send(200, { scan_id: scanId, state: "cancelled", progress });
    if (!state.finish) return send(200, { scan_id: scanId, state: "running", progress });
    return done();
  }

  let raw = "";
  for await (const chunk of request) raw += chunk;
  const data = raw ? JSON.parse(raw) : {};

  if (request.method === "POST" && url.pathname === "/v1/library/scan") {
    state.scanBodies.push(data);
    state.scanVersions.push(version());
    if (data.depth === "deep") {
      state.deepStarts += 1;
      state.deepState = "running";
      await onDeepScan?.();
      return send(202, { scan_id: scanId, state: "running", progress: { folders: 0, entries: 0, files: 0 } });
    }
    const quickId = (++state.quickStarts).toString(16).padStart(32, "0");
    const result = { ...plan("quick", state.quickEntries, state.quickLimited), scan_id: quickId, skipped_links: 3 };
    await onQuickScan?.();
    if (!response.destroyed) {
      state.quickId = quickId;
      return send(200, result);
    }
    return;
  }
  if (request.method === "POST" && url.pathname === "/v1/library/import") {
    state.imports.push(data);
    state.importBytes.push(Buffer.byteLength(raw));
    if (Buffer.byteLength(raw) > 1 << 20) return send(413, { error: { code: "too_large" } });
    const refusal = state.importRefusals.shift();
    if (refusal) return send(refusal.status, { error: { code: refusal.code } });
    if (state.conflicts > 0) {
      state.conflicts -= 1;
      changeLibrary();
    }
    if (data.version !== version()) return send(409, { error: { code: "library_changed" } });
    if (data.scan_id === state.quickId && state.quickId) state.quickId = undefined;
    else if (data.scan_id !== scanId) return send(404, { error: { code: "not_found" } });
    changeLibrary();
    if (!state.truncated) {
      for (const item of state.importedItems)
        people.push({
          id: item.id,
          name: item.name,
          files: item.added.map((path) => ({
            id: path,
            name: path.split("/").at(-1),
            location: path,
            kind: "BAM",
            status: "ready",
            size_bytes: 20,
          })),
        });
    }
    return send(200, {
      version: state.refreshRequired ? data.version : version(),
      imported: state.importedItems,
      refresh_required: state.refreshRequired,
    });
  }
  if (request.method === "POST" && url.pathname === "/v1/library/people") {
    if (data.version !== version()) return send(409, { error: { code: "library_changed" } });
    changeLibrary();
    const personId = nextPersonId();
    people.push({
      id: personId,
      name: data.name,
      ...(data.relationship ? { relationship: data.relationship } : {}),
      files: [],
    });
    return send(200, { person_id: personId, version: version() });
  }
  return send(404, { error: { code: "not_found" } });
}

async function ensureSharedHarness() {
  if (fileAbort.signal.aborted) throw new Error("Shared scan test harness teardown in progress");
  if (!sharedHarnessPromise) {
    sharedHarnessPromise = (async () => {
      const server = createServer((request, response) => {
        if (!currentFixture) {
          response.writeHead(503, { "Content-Type": "application/json" }).end(JSON.stringify({ error: "idle" }));
          return;
        }
        void handleFixtureRequest(currentFixture, request, response);
      });
      server.listen(0, "127.0.0.1");
      await once(server, "listening");
      fileCleanups.push(
        () =>
          new Promise((resolve) => {
            server.closeAllConnections?.();
            server.close(resolve);
          })
      );
      const { port } = server.address();
      const privateDir = await mkdtemp(join(tmpdir(), "wgse-scan-srv-"));
      await mkdir(privateDir, { recursive: true, mode: 0o700 });
      fileCleanups.push(() => rm(privateDir, { recursive: true, force: true }));
      const discovery = join(privateDir, "server.json");
      await writeFile(discovery, JSON.stringify({ url: `http://127.0.0.1:${port}/v1`, pid: process.pid, token }), {
        mode: 0o600,
      });
      // Seed a temporary idle fixture so startPreview's readiness check on /v1/library succeeds.
      currentFixture = createFixture();
      const fileScope = {
        signal: fileAbort.signal,
        after: (fn) => fileCleanups.push(fn),
      };
      try {
        const previewUrl = await startPreview(
          fileScope,
          ["--api", "real", "--server-json", discovery, "--library-edits"],
          {},
          { reuse: false }
        );
        return { discovery, previewUrl };
      } finally {
        currentFixture = null;
      }
    })();
  }
  return sharedHarnessPromise;
}

async function startFixtureServer(t, options = {}) {
  const { discovery, previewUrl } = await ensureSharedHarness();
  const fixture = createFixture(options);
  currentFixture = fixture;
  t.after(() => {
    fixture.state.secondReplyGate?.resolve();
    fixture.state.releaseHeld?.();
    if (currentFixture === fixture) currentFixture = null;
  });
  return { discovery, previewUrl, state: fixture.state, changeLibrary: fixture.changeLibrary };
}

async function advanceDeepPoll(page, state, count = 1, { awaitResponse = !state.race } = {}) {
  for (let poll = 0; poll < count; poll++) {
    const matches = (request) =>
      new URL(request.url()).pathname === `/v1/library/scan/${scanId}` && request.method() === "GET";
    if (awaitResponse) {
      await advancePoll(page, () => state.progressChecks, matches, 500);
      continue;
    }
    // Crossing-cancel tests deliberately hold the response. Wait for the request,
    // not a fixture counter which changes only after real HTTP delivery.
    let sent = false;
    const requested = page.waitForRequest(matches).then(() => {
      sent = true;
    });
    void requested.catch(() => undefined);
    await withPausedPollClock(page, 1_500, async (advanced) => {
      while (!sent && advanced < 1_500) {
        const step = Math.min(250, 1_500 - advanced);
        await page.clock.fastForward(step);
        advanced += step;
      }
      await requested;
    });
  }
}

async function startDeepAndPoll(page, state, trigger) {
  const started = page.waitForResponse(
    (response) =>
      response.url().endsWith("/v1/library/scan") && response.request().method() === "POST" && response.status() === 202
  );
  await trigger();
  await (await started).finished();
  await advanceDeepPoll(page, state);
}

test("#2890: Library groups New person in the toolbar above storage at desktop and 390px", async (t) => {
  const people = ["Alex Moreno", "Gordon McDonald", "Helen McDonald", "Reginald McDonald"].map((name, index) => ({
    id: String(index + 1).repeat(32),
    name,
    files: [
      {
        id: String(index + 1).repeat(64),
        name: `${name.split(" ")[0].toLowerCase()}.bam`,
        kind: "BAM",
        location: `/fixture/person-${index}.bam`,
        status: "ready",
        readiness: { index: "present" },
        size_bytes: 42_000_000_000,
        build: "GRCh38",
      },
    ],
  }));
  const { previewUrl } = await startFixtureServer(t, { people });
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const output = new URL("../../../out/batch-tasks/", import.meta.url);
  await mkdir(output, { recursive: true });
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`${previewUrl}/next/`);
    const toolbar = page.locator(".library-toolbar");
    const newPerson = toolbar.getByRole("button", { name: "New person", exact: true });
    await page.getByRole("table", { name: "Library", exact: true }).waitFor();
    assert.equal(await newPerson.count(), 1, "New person belongs inside the Library toolbar");
    const storage = page.getByRole("region", { name: "Storage by file type", exact: true });
    const toolbarBox = await toolbar.boundingBox();
    const storageBox = await storage.boundingBox();
    const actionBox = await newPerson.boundingBox();
    assert.ok(
      toolbarBox && storageBox && storageBox.y >= toolbarBox.y + toolbarBox.height,
      "Storage follows the whole wrapped toolbar"
    );
    assert.ok(
      actionBox && actionBox.x >= toolbarBox.x && actionBox.x + actionBox.width <= toolbarBox.x + toolbarBox.width,
      "New person stays within the toolbar width"
    );
    const allFiles = toolbar.getByRole("radio", { name: "All files", exact: true });
    await allFiles.focus();
    await pressTab(page);
    assert.equal(
      await newPerson.evaluate((element) => element === document.activeElement),
      true,
      "Focus follows the toolbar's view controls into New person"
    );
    const outline = await newPerson.evaluate((element) => globalThis.getComputedStyle(element).outlineStyle);
    assert.notEqual(outline, "none", "Keyboard focus remains visible");
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Add a person", exact: true });
    await dialog.waitFor();
    assert.equal(
      await dialog.evaluate((element) => element.contains(document.activeElement)),
      true,
      "Opening moves focus into the person dialog"
    );
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "detached" });
    assert.equal(
      await newPerson.evaluate((element) => element === document.activeElement),
      true,
      "Closing returns focus to the toolbar action"
    );
    await assertMainFits(page);
    await page.screenshot({
      path: fileURLToPath(new URL(`library-toolbar-${width}.png`, output)),
      animations: "disabled",
    });
  }
});

test("#2198: create an empty person from the Library and from Add", async (t) => {
  const { previewUrl } = await startFixtureServer(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });

  await page.goto(`${previewUrl}/next/`);
  // #2907 B1: empty Library keeps its accessible Add files link, not the duplicate heading action.
  await page.getByRole("heading", { name: "Add your first genome", exact: true }).waitFor();
  assert.equal(await page.locator("main").getByRole("link", { name: "Add files", exact: true }).count(), 1);
  // The real-API preview enables both demo and library edits; count buttons as well as links.
  assert.equal(await page.locator(".heading").getByText("Add files", { exact: true }).count(), 0);
  await page.getByRole("button", { name: "New person" }).click();
  const dialog = page.getByRole("dialog", { name: "Add a person" });
  await dialog.waitFor();
  await dialog.getByLabel("Name").fill("Bob");
  await dialog.getByLabel("Relationship").fill("Brother");
  await dialog.getByRole("button", { name: "Create person" }).click();
  await dialog.waitFor({ state: "detached" });
  const libraryTable = page.getByRole("table", { name: "Library" });
  await libraryTable.getByRole("link", { name: "Bob", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
  // #2907 B1: a populated Library still has its heading Add files action.
  assert.equal(await page.locator(".heading").getByRole("link", { name: "Add files", exact: true }).count(), 1);
  await libraryTable.getByText("No files").waitFor();

  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Add person without files" }).click();
  const addDialog = page.getByRole("dialog", { name: "Add a person" });
  await addDialog.waitFor();
  await addDialog.getByLabel("Name").fill("Elena");
  await addDialog.getByRole("button", { name: "Create person" }).click();
  await addDialog.waitFor({ state: "detached" });
  await page.getByText("Elena added to the library.").waitFor();
  // #2309: one folder scan; the separate recursive scan action is gone.
  const actions = await page.locator(".drop-actions").getByRole("button").allTextContents();
  assert.deepEqual(actions.map((label) => label.trim()).sort(), [
    "Add person without files",
    "Choose a folder",
    "Choose files",
    "Scan a folder",
  ]);
});

test("#2198: read-only sessions hide empty-person creation and folder scanning", async (t) => {
  const previewUrl = await startPreview(t, ["--mock-speed", "10"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1200, height: 800 } });

  await page.goto(`${previewUrl}/next/`);
  await page.getByRole("heading", { name: "Library" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "New person" }).count(), 0);
  await page.goto(`${previewUrl}/next/add`);
  assert.equal(await page.getByRole("button", { name: "Scan a folder" }).count(), 0);
});

test("#2309: a limited quick scan offers Scan deeper, with progress, cancel and import", async (t) => {
  const { previewUrl, state } = await startFixtureServer(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  await page.clock.install();

  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Scan a folder" }).click();
  await page.getByLabel("Results folder").fill("/data/family");
  await page.getByRole("button", { name: "Scan folder" }).click();

  // The quick scan says where it stopped and offers a deeper scan
  await page.getByRole("checkbox", { name: alice.name, exact: true }).waitFor();
  await page.getByText("The scan stopped 8 folders deep, so files in deeper folders weren't checked.").waitFor();
  await page.getByText("Skipped 3 symbolic links. Scan the folders they point to separately").waitFor();
  assert.equal(state.scanBodies[0].depth, "quick");
  const deeper = page.getByRole("button", { name: "Scan deeper" });

  // A deep scan shows its progress and can be cancelled, keeping the quick results
  await startDeepAndPoll(page, state, () => deeper.click());
  await page.getByText("Scanning deeper… 12 folders and 1 genome files so far.").waitFor();
  await page.getByRole("button", { name: "Cancel scan" }).click();
  await page.getByText("Deeper scan cancelled. These are the quick scan's results.").waitFor();
  assert.equal(state.cancelled, 1);
  await page.getByRole("checkbox", { name: alice.name, exact: true }).waitFor();
  assert.equal(await page.getByRole("checkbox", { name: bob.name, exact: true }).count(), 0);

  // Scanning deeper again runs to the end and shows what the quick scan missed
  state.deepState = undefined;
  await startDeepAndPoll(page, state, () => deeper.click());
  await page.getByText("Scanning deeper… 12 folders and 1 genome files so far.").waitFor();
  state.finish = true;
  await advanceDeepPoll(page, state);
  await page.getByRole("checkbox", { name: bob.name, exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Scan deeper" }).count(), 0);
  assert.equal(await page.getByText(/The scan stopped/).count(), 0);
  assert.equal(state.deepStarts, 2);
  assert.deepEqual(
    state.scanBodies.map(({ depth }) => depth),
    ["quick", "deep", "deep"]
  );

  // The server keeps the deep plan; the import sends only the decisions
  await page.getByRole("button", { name: "Import selected (2)" }).click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  const [sent] = state.imports;
  assert.equal(sent.scan_id, scanId);
  assert.equal(sent.plan, undefined);
  assert.deepEqual(sent.decisions, [
    { key: "s101", lab: [0], generated: [], name: "S101" },
    { key: "s202", lab: [1], generated: [], name: "S202" },
  ]);
});

async function openScanPage(t, { previewUrl }, { installClock = false } = {}) {
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  if (installClock) await page.clock.install();
  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Scan a folder" }).click();
  await page.getByLabel("Results folder").fill("/data/family");
  return page;
}

async function openScan(t, fixture, options) {
  const page = await openScanPage(t, fixture, options);
  await page.getByRole("button", { name: "Scan folder" }).click();
  await page.getByRole("checkbox", { name: alice.name, exact: true }).waitFor();
  return page;
}

test("#2251: a library refresh while a folder scan is pending blocks import until re-planned", async (t) => {
  // Pending sex estimation makes the app poll the library while the scan is held.
  const people = [
    {
      id: "d".repeat(32),
      name: "Dana",
      files: [{ id: "d".repeat(64), name: "dana.bam", kind: "BAM", size_bytes: 1, status: "ready", sex_pending: true }],
    },
  ];
  let holdScan;
  let onLibraryGet;
  let libraryReads = 0;
  const fixture = await startFixtureServer(t, {
    people,
    onLibraryGet: () => {
      libraryReads += 1;
      onLibraryGet?.();
    },
    onQuickScan: () => holdScan?.(),
  });
  const { state, changeLibrary } = fixture;
  const page = await openScanPage(t, fixture, { installClock: true });
  const scan = page.getByRole("button", { name: "Scan folder" });
  const proposal = page.getByRole("checkbox", { name: alice.name, exact: true });
  const importButton = page.getByRole("button", { name: "Import selected (1)" });
  const stale = page.getByText("The library changed since this scan. Refresh the library");

  function waitForPollToReachPage() {
    // The second poll proves the first response already reached the page.
    return new Promise((resolve) => {
      let reads = 0;
      onLibraryGet = () => {
        if (++reads === 2) resolve();
      };
    });
  }

  async function driveTwoLibraryPolls() {
    for (let poll = 0; poll < 2; poll++) {
      // Keep the 4-second fake-time budget; real I/O must finish before the next poll is due.
      await advancePoll(
        page,
        () => libraryReads,
        (request) => new URL(request.url()).pathname === "/v1/library" && request.method() === "GET",
        3_000
      );
    }
  }

  holdScan = waitForPollToReachPage;
  await scan.click();
  await driveTwoLibraryPolls();
  await proposal.waitFor();
  assert.equal(await importButton.isEnabled(), true);
  assert.equal(await stale.count(), 0);

  const externalPerson = { id: "e".repeat(32), name: "Alice External", files: [] };
  holdScan = () => {
    // The pending scan keeps its old proposal; the fresh scan matches the new owner.
    people.push(externalPerson);
    changeLibrary();
    state.quickEntries = [{ ...alice, existing_person_id: externalPerson.id }];
    return waitForPollToReachPage();
  };
  await scan.click();
  await driveTwoLibraryPolls();
  await stale.waitFor();
  assert.equal(await importButton.isDisabled(), true);
  assert.equal(state.imports.length, 0);

  holdScan = undefined;
  await page.getByRole("button", { name: "Refresh library" }).click();
  await page.getByText("The library changed since this scan, so the folder was scanned again.").waitFor();
  assert.equal(state.imports.length, 0);
  assert.equal(await stale.count(), 0);
  assert.equal(await page.getByLabel("Add to existing person").inputValue(), externalPerson.id);
  await importButton.click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  const [sent] = state.imports;
  assert.equal(sent.version, state.scanVersions.at(-1));
  assert.deepEqual(sent.decisions, [{ key: "s101", lab: [0], generated: [], person_id: externalPerson.id }]);

  // A deep scan keeps its own start version, even when it finishes after a refresh.
  await scan.click();
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
  await page.getByText("Scanning deeper… 12 folders and 1 genome files so far.").waitFor();
  changeLibrary();
  const deepRefreshDone = waitForPollToReachPage();
  await driveTwoLibraryPolls();
  await deepRefreshDone;
  state.finish = true;
  await advanceDeepPoll(page, state);
  await page.getByRole("checkbox", { name: bob.name, exact: true }).waitFor();
  await stale.waitFor();
  const deepImport = page.getByRole("button", { name: "Import selected (2)" });
  assert.equal(await deepImport.isDisabled(), true);
  assert.equal(state.imports.length, 1);

  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Refresh library" }).click());
  await page.getByText("The library changed since this scan, so the folder was scanned again.").waitFor();
  assert.equal(state.deepStarts, 2);
  assert.equal(state.imports.length, 1);
  await deepImport.click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  assert.equal(state.imports[1].scan_id, scanId);
  assert.equal(state.imports[1].version, state.scanVersions.at(-1));
});

for (const refreshRequired of [true, false]) {
  test(`#3171: saved folder import keeps retrying reads (refresh_required=${refreshRequired})`, async (t) => {
    const fixture = await startFixtureServer(t);
    const { state } = fixture;
    state.refreshRequired = refreshRequired;
    state.importedItems = [{ id: "a".repeat(64), name: "Saved", created: true, added: ["/data/family/alice.bam"] }];
    const page = await openScan(t, fixture);
    if (!refreshRequired) state.libraryFailures = 1;
    await page.getByRole("button", { name: "Import selected (1)" }).click();
    await page
      .getByText(
        "Your change was saved, but the library could not be refreshed. Refresh the library; do not submit the change again."
      )
      .waitFor();
    await page.getByText("Imported 1 file(s) into the library.").waitFor();
    assert.equal(await page.getByRole("button", { name: "Import selected (1)" }).count(), 0);
    state.libraryFailures = 1;
    const failedRefresh = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/v1/library" && response.status() === 500
    );
    await page.getByRole("button", { name: "Refresh library", exact: true }).click();
    await failedRefresh;
    await page.waitForFunction(() => !document.querySelector(".scan-done button")?.disabled);
    assert.equal(await page.getByRole("button", { name: "Refresh library", exact: true }).count(), 1);
    await page
      .getByText(
        "Your change was saved, but the library could not be refreshed. Refresh the library; do not submit the change again."
      )
      .waitFor();
    await page.getByRole("button", { name: "Refresh library", exact: true }).click();
    await page.getByRole("button", { name: "Refresh library", exact: true }).waitFor({ state: "hidden" });
    assert.equal(state.imports.length, 1);
  });
}

test("#2309: an import refused as stale scans again instead of resending its decisions", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const page = await openScan(t, fixture, { installClock: true });
  const rescanned = page.getByText("The library changed since this scan, so the folder was scanned again.");

  // A quick plan: the refused import is followed by a new scan, not a retry
  state.conflicts = 1;
  await page.getByRole("button", { name: "Import selected (1)" }).click();
  await rescanned.waitFor();
  assert.equal(state.imports.length, 1);
  assert.deepEqual(
    state.scanBodies.map(({ depth }) => depth),
    ["quick", "quick"]
  );
  await page.getByRole("button", { name: "Import selected (1)" }).click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  assert.equal(state.imports.length, 2);
  assert.notEqual(state.imports[1].version, state.imports[0].version);

  // A deep plan scans deep again, and imports the new scan
  await page.getByRole("button", { name: "Scan folder" }).click();
  state.finish = true;
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
  await page.getByRole("checkbox", { name: bob.name, exact: true }).waitFor();
  state.conflicts = 1;
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Import selected (2)" }).click());
  await rescanned.waitFor();
  assert.equal(state.deepStarts, 2);
  assert.equal(state.imports.length, 3);
  await page.getByRole("button", { name: "Import selected (2)" }).click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  assert.equal(state.imports.length, 4);
  assert.equal(state.imports[3].scan_id, scanId);
  assert.notEqual(state.imports[3].version, state.imports[2].version);

  // A deep plan the server no longer holds (another scan replaced it, or it
  // was discarded) is scanned again too
  for (const refusal of [
    { status: 404, code: "not_found" },
    { status: 409, code: "conflict" },
  ]) {
    const starts = state.deepStarts;
    await page.getByRole("button", { name: "Scan folder" }).click();
    await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
    await page.getByRole("checkbox", { name: bob.name, exact: true }).waitFor();
    state.importRefusals.push(refusal);
    await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Import selected (2)" }).click());
    await page.getByText("The scan results expired, so the folder was scanned again.").waitFor();
    assert.equal(await rescanned.count(), 0);
    assert.equal(state.deepStarts, starts + 2, refusal.code);
    assert.equal(await page.getByText("Could not import the selected files.").count(), 0);
  }
});

test("#2309: a progress check that crosses a cancel never shows the discarded deep plan", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const page = await openScan(t, fixture, { installClock: true });

  for (const race of ["get-first", "delete-first"]) {
    const secondReplyGate = Promise.withResolvers();
    const raceStarted = Promise.withResolvers();
    Object.assign(state, {
      deepState: undefined,
      race,
      raceHeld: false,
      raceAnswered: false,
      secondReplyGate,
      raceStarted,
    });
    const crossingGet = page.waitForResponse(
      (response) => response.url().endsWith(`/v1/library/scan/${scanId}`) && response.request().method() === "GET"
    );
    const cancelDelete = page.waitForResponse(
      (response) => response.url().endsWith(`/v1/library/scan/${scanId}`) && response.request().method() === "DELETE"
    );
    try {
      await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
      const raceTimeout = setTimeout(() => raceStarted.reject(new Error("Expected held scan within 10000ms")), 10_000);
      try {
        await raceStarted.promise;
      } finally {
        clearTimeout(raceTimeout);
      }
      assert.ok(state.raceHeld, race);
      await page.getByRole("button", { name: "Cancel scan" }).click();
      if (race === "get-first") {
        await (await crossingGet).finished();
        secondReplyGate.resolve();
        await (await cancelDelete).finished();
        await page.getByText("Deeper scan cancelled. These are the quick scan's results.").waitFor();
      } else {
        await (await cancelDelete).finished();
        await page.getByText("Deeper scan cancelled. These are the quick scan's results.").waitFor();
        secondReplyGate.resolve();
        await (await crossingGet).finished();
      }
      assert.ok(state.raceAnswered, race);
      // The "done" that crossed the cancel arrived and changed nothing
      await page.evaluate(
        () =>
          new Promise((resolve) => globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(resolve)))
      );
      await page.getByRole("checkbox", { name: alice.name, exact: true }).waitFor();
      assert.equal(await page.getByRole("checkbox", { name: bob.name, exact: true }).count(), 0, race);
      await page.getByRole("button", { name: "Scan deeper" }).waitFor();
    } finally {
      secondReplyGate.resolve();
    }
  }
  assert.equal(state.cancelled, 2);

  // The quick results import as the quick plan
  state.race = undefined;
  const quickId = state.quickId;
  await page.getByRole("button", { name: "Import selected (1)" }).click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  const [sent] = state.imports;
  assert.equal(sent.scan_id, quickId);
  assert.equal(sent.plan, undefined);
  assert.deepEqual(sent.decisions, [{ key: "s101", lab: [0], generated: [], name: "S101" }]);
});

test("#2309: a failed progress check keeps the deep scan, with Check again and Cancel", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const page = await openScan(t, fixture, { installClock: true });
  const stalled = page.getByText("Couldn't check on the deeper scan, which may still be running.");
  const checkAgain = page.getByRole("button", { name: "Check again" });

  state.statusFailures = 1;
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
  await stalled.waitFor();
  await page.getByRole("button", { name: "Cancel scan" }).waitFor();
  assert.equal(state.cancelled, 0);

  // Checking again picks the scan back up
  await checkAgain.click();
  await page.getByText("Scanning deeper… 12 folders and 1 genome files so far.").waitFor();
  assert.equal(await stalled.count(), 0);

  // Cancelling a stalled scan cancels it and sees it end
  state.statusFailures = 1;
  await advanceDeepPoll(page, state);
  await stalled.waitFor();
  await page.getByRole("button", { name: "Cancel scan" }).click();
  await page.getByText("Deeper scan cancelled. These are the quick scan's results.").waitFor();
  assert.equal(state.cancelled, 1);
  assert.equal(await checkAgain.count(), 0);

  // Closing the panel cancels a stalled scan too
  state.deepState = undefined;
  state.statusFailures = 1;
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
  await stalled.waitFor();
  const cancelled = page.waitForResponse(
    (response) => response.url().endsWith(`/v1/library/scan/${scanId}`) && response.request().method() === "DELETE",
    { timeout: 10_000 }
  );
  void cancelled.catch(() => undefined);
  await page.getByRole("button", { name: "Choose files" }).click();
  await page.getByRole("heading", { name: "Scan a folder of genome files" }).waitFor({ state: "detached" });
  await cancelled;
  assert.equal(state.cancelled, 2);
});

test("#2309: Check again shows the finished deep plan after a failed cancel", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const page = await openScan(t, fixture, { installClock: true });
  state.statusFailures = 1;
  state.cancelFailures = 1;
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
  const checkAgain = page.getByRole("button", { name: "Check again" });
  await checkAgain.waitFor();

  await page.getByRole("button", { name: "Cancel scan" }).click();
  await page.getByRole("alert").getByText("Couldn't cancel the deeper scan. Try again.").waitFor();
  state.finish = true;
  await checkAgain.click();
  await page.getByRole("checkbox", { name: bob.name, exact: true }).waitFor();
  assert.equal(state.cancelled, 0);
});

test("#2309: a deep plan larger than a request imports by scan ID with only the decisions", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const folder = `/data/family/${"long-folder-name-".repeat(12)}`;
  const many = (key, first) =>
    proposal(
      key,
      key.toUpperCase(),
      folder,
      Array.from({ length: 2000 }, (_, n) =>
        scanFile(first + n, folder, `${key}_${String(n).padStart(5, "0")}_${"x".repeat(80)}.vcf`, "vcf")
      )
    );
  const excluded = many("s303", 0);
  const included = many("s404", 2000);
  state.deepPlan = plan("deep", [excluded, included]);
  assert.ok(Buffer.byteLength(JSON.stringify(state.deepPlan)) > 1 << 20);
  state.finish = true;
  const page = await openScan(t, fixture, { installClock: true });

  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
  await page.getByRole("checkbox", { name: included.name, exact: true }).waitFor();
  await page.getByRole("checkbox", { name: excluded.name, exact: true }).uncheck();
  await page.getByRole("button", { name: "Import selected (2000)" }).click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  const [sent] = state.imports;
  assert.equal(sent.scan_id, scanId);
  assert.equal(sent.plan, undefined);
  assert.deepEqual(sent.decisions, [
    { key: "s404", lab: Array.from({ length: 2000 }, (_, n) => 2000 + n), generated: [], name: "S404" },
  ]);
  assert.ok(state.importBytes[0] < 64 * 1024, `import body ${state.importBytes[0]} bytes`);
});

test(
  "#2464: closing the scan panel before the deep start responds cancels the returned ID",
  { timeout: 45_000 },
  async (t) => {
    const started = Promise.withResolvers();
    const reply = Promise.withResolvers();
    const fixture = await startFixtureServer(t, {
      onDeepScan: () => {
        started.resolve();
        return reply.promise;
      },
    });
    t.after(reply.resolve);
    const { state } = fixture;
    const page = await openScan(t, fixture);

    await page.getByRole("button", { name: "Scan deeper" }).click();
    try {
      await started.promise;
      const quickId = state.quickId;
      const discarded = page.waitForResponse(
        (response) => response.url().endsWith(`/v1/library/scan/${quickId}`) && response.request().method() === "DELETE"
      );
      await page.getByRole("button", { name: "Choose files" }).click();
      await page.getByRole("heading", { name: "Scan a folder of genome files" }).waitFor({ state: "detached" });
      assert.equal((await discarded).status(), 200);
      const cancelled = page.waitForResponse(
        (response) => response.url().endsWith(`/v1/library/scan/${scanId}`) && response.request().method() === "DELETE"
      );
      reply.resolve();
      assert.equal((await cancelled).status(), 200);
      assert.equal(state.cancelled, 1);
      assert.equal(state.progressChecks, 0);
      assert.equal(state.quickId, undefined);
    } finally {
      reply.resolve();
    }
  }
);

test("#2464: cancelling a refreshed deep scan restores a fresh, importable quick plan", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const page = await openScan(t, fixture, { installClock: true });
  const oldQuick = state.quickId;
  state.finish = true;
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
  await page.getByRole("checkbox", { name: bob.name, exact: true }).waitFor();

  state.finish = false;
  state.conflicts = 1;
  await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Import selected (2)" }).click());
  await page.getByText("Scanning deeper… 12 folders and 1 genome files so far.").waitFor();
  assert.deepEqual(
    state.scanBodies.map(({ depth }) => depth),
    ["quick", "deep", "quick", "deep"]
  );
  const freshQuick = state.quickId;
  assert.notEqual(freshQuick, oldQuick);
  await page.getByRole("button", { name: "Cancel scan" }).click();
  await page.getByText("Deeper scan cancelled. These are the quick scan's results.").waitFor();
  await page.getByRole("checkbox", { name: alice.name, exact: true }).waitFor();
  assert.equal(await page.getByRole("checkbox", { name: bob.name, exact: true }).count(), 0);
  await page.getByRole("button", { name: "Import selected (1)" }).click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  assert.equal(state.imports[1].scan_id, freshQuick);
  assert.equal(state.imports[1].version, state.scanVersions[2]);
});

test("#2464: a large non-limited quick plan imports only the selected IDs", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const pad = "x".repeat(220);
  const companions = Array.from({ length: 2200 }, (_, number) => ({
    ...scanFile(number + 1, alice.folder, `S101_${number}_${pad}_report.log`, "other"),
    include: false,
  }));
  state.quickEntries = [proposal(alice.key, alice.name, alice.folder, [...alice.files, ...companions])];
  state.quickLimited = undefined;
  assert.ok(Buffer.byteLength(JSON.stringify(state.quickEntries)) > 1 << 20);
  const page = await openScan(t, fixture);

  assert.equal(await page.getByRole("button", { name: "Scan deeper" }).count(), 0);
  const original = state.quickId;
  // Replacing a quick plan elsewhere should request fresh review at the same depth.
  state.quickId = undefined;
  await page.getByRole("button", { name: "Import selected (1)" }).click();
  await page.getByText("The scan results expired, so the folder was scanned again.").waitFor();
  const fresh = state.quickId;
  assert.notEqual(fresh, original);
  await page.getByRole("button", { name: "Import selected (1)" }).click();
  await page.getByText("Imported 0 file(s) into the library.").waitFor();
  assert.equal(state.deepStarts, 0);
  const [refused, sent] = state.imports;
  assert.equal(refused.scan_id, original);
  assert.equal(sent.scan_id, fresh);
  assert.equal(sent.plan, undefined);
  assert.deepEqual(sent.decisions, [{ key: "s101", lab: [0], generated: [], name: "S101" }]);
  assert.ok(state.importBytes.every((bytes) => bytes < 512));
});

test("#2785: followDeep pauses hidden status reads and resumes without cancelling the scan", async (t) => {
  const { previewUrl, state } = await startFixtureServer(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.scanHidden = false;
    globalThis.scanStatusReads = 0;
    Object.defineProperty(document, "hidden", { get: () => globalThis.scanHidden });
    const fetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = (input, init) => {
      const url = new URL(input instanceof globalThis.Request ? input.url : input, globalThis.location.href);
      const method = init?.method ?? (input instanceof globalThis.Request ? input.method : "GET");
      if (url.pathname.startsWith("/v1/library/scan/") && method === "GET") globalThis.scanStatusReads += 1;
      return fetch(input, init);
    };
  });
  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Scan a folder" }).click();
  await page.getByLabel("Results folder").fill("/data/family");
  await page.getByRole("button", { name: "Scan folder", exact: true }).click();
  await page.getByRole("checkbox", { name: alice.name, exact: true }).waitFor();
  // Pause before starting: a real I/O wait must not schedule another visible poll.
  await withPausedPollClock(page, 1_500, async () => {
    const started = page.waitForResponse(
      (reply) =>
        reply.url().endsWith("/v1/library/scan") && reply.request().method() === "POST" && reply.status() === 202
    );
    await page.getByRole("button", { name: "Scan deeper" }).click();
    await (await started).finished();
    await page.getByText("Scanning deeper… 0 folders and 0 genome files so far.").waitFor();
    const firstPoll = page.waitForResponse((reply) => new URL(reply.url()).pathname === `/v1/library/scan/${scanId}`);
    await page.clock.fastForward(500);
    await (await firstPoll).finished();
    await page.getByText("Scanning deeper… 12 folders and 1 genome files so far.").waitFor();
    assert.equal(state.progressChecks, 1);
    await page.evaluate(() => {
      globalThis.scanHidden = true;
      document.dispatchEvent(new globalThis.Event("visibilitychange"));
    });
    const before = await page.evaluate(() => globalThis.scanStatusReads);
    assert.equal(before, 1);
    await page.clock.fastForward(5_000);
    // Count fetch attempts synchronously in the page, before fixture-server I/O can arrive.
    assert.equal(await page.evaluate(() => globalThis.scanStatusReads), before);
    state.finish = true;
    const response = page.waitForResponse((reply) => new URL(reply.url()).pathname === `/v1/library/scan/${scanId}`);
    await page.evaluate(() => {
      globalThis.scanHidden = false;
      document.dispatchEvent(new globalThis.Event("visibilitychange"));
    });
    await (await response).finished();
    await page.getByRole("checkbox", { name: bob.name, exact: true }).waitFor();
    assert.equal(state.progressChecks, before + 1);
    assert.equal(state.cancelled, 0);
  });
});

for (const incomplete of [true, false]) {
  test(`#2991: folder import reports its omitted files when truncated=${incomplete}`, async (t) => {
    const added = Array.from(
      { length: 40 },
      (_, i) => `/data/family/Imported/sample-${String(i).padStart(2, "0")}.bam`
    );
    const people = [
      {
        id: "existing",
        name: "Existing person",
        files: Array.from({ length: 2000 }, (_, i) => ({
          id: `existing-${i}`,
          name: `existing-${i}.bam`,
          kind: "BAM",
          size_bytes: 20,
          status: "ready",
          location: `/data/existing-${i}.bam`,
        })),
      },
    ];
    const fixture = await startFixtureServer(t, { people });
    fixture.state.truncated = incomplete;
    fixture.state.quickLimited = undefined;
    fixture.state.quickEntries = [
      proposal(
        "imported",
        "Imported person",
        "/data/family/Imported",
        added.map((path, i) => ({ ...scanFile(i, "/data/family/Imported", path.split("/").at(-1), "alignment"), path }))
      ),
    ];
    fixture.state.importedItems = [{ id: "imported", name: "Imported person", created: true, added }];
    const page = await openScanPage(t, fixture);
    await page.getByRole("button", { name: "Scan folder", exact: true }).click();
    await page.getByRole("button", { name: "Import selected (40)", exact: true }).click();
    const status = page.getByRole("status").filter({ hasText: "Imported 40 file(s) into the library." });
    await status.waitFor();
    // Wait until the import and its inventory refresh have settled.
    await page.getByRole("button", { name: "Scan folder", exact: true }).waitFor({ state: "visible" });
    if (incomplete) {
      await status.getByText("Added, but not listed in this incomplete Library:", { exact: true }).waitFor();
      assert.deepEqual(await status.getByRole("listitem").allTextContents(), added);
      assert.equal(
        await status
          .getByText("These files are safe and can still be opened directly in a tool.", { exact: true })
          .count(),
        1
      );
      await page.setViewportSize({ width: 390, height: 900 });
      await assertMainFits(page);
      const output = new URL("../../../out/2991-folder-import/", import.meta.url);
      await mkdir(output, { recursive: true });
      await page.screenshot({ path: fileURLToPath(new URL("after-import.png", output)), animations: "disabled" });
    } else {
      assert.equal(await status.getByRole("listitem").count(), 0);
      assert.equal(
        await status.getByText("Added, but not listed in this incomplete Library:", { exact: true }).count(),
        0
      );
    }
  });
}

for (const supersededStatus of [200, 500]) {
  test(`#3171: a superseded saved-import refresh waits for the newer job refresh (${supersededStatus})`, async (t) => {
    const fixture = await startFixtureServer(t);
    fixture.state.refreshRequired = true;
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
    const job = { id: "import-refresh-3171", op: "file/info", status: "running", created: "2026-01-01T00:00:00Z" };
    await page.route("**/v1/jobs?detail=1*", (route) => route.fulfill({ json: { complete: true, jobs: [job] } }));
    await page.goto(`${fixture.previewUrl}/next/add`);
    await page.getByRole("button", { name: "Scan a folder" }).click();
    await page.getByLabel("Results folder").fill("/data/family");
    await page.getByRole("button", { name: "Scan folder" }).click();
    await page.getByRole("button", { name: "Import selected (1)" }).click();
    const refresh = page.getByRole("button", { name: "Refresh library", exact: true });
    await refresh.waitFor();
    const firstStarted = Promise.withResolvers();
    const firstRelease = Promise.withResolvers();
    const newerStarted = Promise.withResolvers();
    const newerRelease = Promise.withResolvers();
    t.after(() => {
      firstRelease.resolve();
      newerRelease.resolve();
    });
    let reads = 0;
    const refreshedName = "Latest inventory";
    await page.route("**/v1/library?*", async (route) => {
      const first = ++reads === 1;
      (first ? firstStarted : newerStarted).resolve();
      await (first ? firstRelease : newerRelease).promise;
      await route.fulfill({
        status: first ? supersededStatus : 200,
        json: {
          version: (first ? "a" : "b").repeat(64),
          people: first ? [] : [{ id: "c".repeat(32), name: refreshedName, files: [] }],
          unassigned: [],
          unlisted: [],
          truncated: false,
        },
      });
    });
    await refresh.click();
    await firstStarted.promise;
    job.status = "succeeded";
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await newerStarted.promise;
    const oldResponse = page.waitForResponse((response) => new URL(response.url()).pathname === "/v1/library");
    firstRelease.resolve();
    await (await oldResponse).finished();
    newerRelease.resolve();
    await page.locator(".scan-done").getByRole("link", { name: refreshedName, exact: true }).waitFor();
    assert.equal(await refresh.count(), 0);
    assert.equal(fixture.state.imports.length, 1);
  });
}

test("#2294: deep scan polling waits for a delayed status request to reach the fixture", async (t) => {
  const fixture = await startFixtureServer(t);
  const { state } = fixture;
  const page = await openScan(t, fixture, { installClock: true });
  const gate = Promise.withResolvers();
  t.after(gate.resolve);
  const isStatus = (request) =>
    new URL(request.url()).pathname === `/v1/library/scan/${scanId}` && request.method() === "GET";
  let sent = false;
  page.on("request", (request) => {
    if (isStatus(request)) sent = true;
  });
  await page.route(`**/v1/library/scan/${scanId}`, async (route) => {
    if (isStatus(route.request())) await gate.promise;
    await route.continue();
  });
  let clockMoved = false;
  const pauseAt = page.clock.pauseAt.bind(page.clock);
  page.clock.pauseAt = async (target) => {
    clockMoved = true;
    await pauseAt(target);
  };
  const fastForward = page.clock.fastForward.bind(page.clock);
  page.clock.fastForward = async (step) => {
    assert.ok(!sent || state.progressChecks > 0, "Advanced fake time before the scan fixture received its poll");
    clockMoved = true;
    await fastForward(step);
  };
  const waitForResponse = page.waitForResponse.bind(page);
  page.waitForResponse = (...args) => {
    const response = waitForResponse(...args);
    if (clockMoved) gate.resolve();
    return response;
  };
  try {
    await startDeepAndPoll(page, state, () => page.getByRole("button", { name: "Scan deeper" }).click());
    await page.getByText("Scanning deeper… 12 folders and 1 genome files so far.").waitFor();
  } finally {
    gate.resolve();
  }
});
