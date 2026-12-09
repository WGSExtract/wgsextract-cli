import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { mkdir, mkdtemp, readdir, rm, stat, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, relative, basename } from "node:path";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const token = "scan-fixture-token";

function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

function classifyFile(name) {
  const lower = name.toLowerCase();
  if (lower.endsWith(".bam")) return "BAM";
  if (lower.endsWith(".cram")) return "CRAM";
  if (lower.endsWith(".vcf") || lower.endsWith(".vcf.gz")) return "VCF";
  if (lower.endsWith(".fastq") || lower.endsWith(".fastq.gz") || lower.endsWith(".fq.gz")) return "FASTQ";
  if (lower.endsWith(".txt")) return "RAW";
  return null;
}

async function createFixtureTree(t) {
  const root = await mkdtemp(join(tmpdir(), "wgse-scan-tree-"));
  t.after(() => rm(root, { recursive: true, force: true }));

  await mkdir(join(root, "family", "Alice"), { recursive: true });
  await mkdir(join(root, "family", "Bob"), { recursive: true });
  await mkdir(join(root, "family", "Kits"), { recursive: true });
  await mkdir(join(root, "large", "CohortA"), { recursive: true });
  await mkdir(join(root, "large", "CohortB"), { recursive: true });

  await writeFile(join(root, "family", "Alice", "S101_wgs.bam"), "BAM\x01fixture");
  await writeFile(join(root, "family", "Alice", "S101_calls.vcf"), "##fileformat=VCFv4.2\n");
  await writeFile(join(root, "family", "Bob", "reads_R1.fastq.gz"), "@r1\nACGT\n+\nIIII\n");
  await writeFile(join(root, "family", "Bob", "reads_R2.fastq.gz"), "@r2\nACGT\n+\nIIII\n");
  await writeFile(
    join(root, "family", "Kits", "genome_Carol_Smith_v5_Full_20240101.txt"),
    "# 23andMe\nrs1\t1\t100\tAA\n"
  );

  // 24 files across two subfolders to verify no 20-file ceiling blocks multi-person import
  for (let i = 1; i <= 12; i++) {
    await writeFile(join(root, "large", "CohortA", `sampleA_${i}.vcf`), `##fileformat=VCFv4.2\n#A${i}\n`);
    await writeFile(join(root, "large", "CohortB", `sampleB_${i}.vcf`), `##fileformat=VCFv4.2\n#B${i}\n`);
  }
  return root;
}

async function walkFiles(baseDir, currentDir = baseDir, acc = []) {
  const entries = await readdir(currentDir, { withFileTypes: true });
  entries.sort((a, b) => a.name.localeCompare(b.name));
  for (const entry of entries) {
    const full = join(currentDir, entry.name);
    if (entry.isDirectory()) {
      await walkFiles(baseDir, full, acc);
    } else if (entry.isFile()) {
      const kind = classifyFile(entry.name);
      if (kind) {
        const info = await stat(full);
        const rel = relative(baseDir, full).replaceAll("\\", "/");
        acc.push({
          full,
          rel,
          dir: relative(baseDir, currentDir).replaceAll("\\", "/"),
          name: entry.name,
          kind,
          size_bytes: info.size,
          file_version: sha256(`file:${rel}:${info.size}`),
        });
      }
    }
  }
  return acc;
}

async function startFixtureServer(
  t,
  fixtureRoot,
  { forceTruncated = false, onRegister = null, onLibraryGet = null, onFolderScan = null, seedPeople = [] } = {}
) {
  const rootId = sha256(fixtureRoot);
  const rootName = basename(fixtureRoot);
  let generation = 1;
  const version = () => generation.toString(16).padStart(64, "0");
  const people = [...seedPeople];
  const fileIndex = new Map();
  const registeredPaths = [];

  function registerDirectly(relPath, personName) {
    const file = [...fileIndex.values()].find((entry) => entry.rel === relPath);
    if (!file) throw new Error(`Unknown scanned file: ${relPath}`);
    generation++;
    let person = people.find((p) => p.name === personName);
    if (!person) {
      person = { id: generation.toString(16).padStart(32, "e"), name: personName, files: [] };
      people.push(person);
    }
    if (!person.files.some((f) => f.id === file.file_version)) {
      person.files.push({
        id: file.file_version,
        name: file.name,
        kind: file.kind,
        size_bytes: file.size_bytes,
        status: "ready",
        selection: { root: rootId, path: file.rel, file_version: file.file_version },
      });
    }
    return person.id;
  }

  const server = createServer(async (request, response) => {
    const url = new URL(request.url, "http://127.0.0.1");
    const send = (status, body) =>
      response.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(body));

    if (request.headers.authorization !== `Bearer ${token}`) return send(401, { error: { code: "unauthorized" } });

    if (request.method === "GET" && url.pathname === "/v1/") {
      return send(200, { name: "wgsextract", version: "fixture" });
    }
    if (request.method === "GET" && url.pathname === "/v1/library") {
      if (onLibraryGet) await onLibraryGet({ registerDirectly, registeredPaths, people });
      return send(200, {
        people,
        unassigned: [],
        unlisted: [],
        truncated: false,
        version: version(),
      });
    }
    if (request.method === "GET" && url.pathname === "/v1/disks") {
      return send(200, { disks: [{ id: "d1", name: "Disk", free_bytes: 50e9, total_bytes: 100e9 }] });
    }
    if (request.method === "GET" && url.pathname === "/v1/browse") {
      const reqRoot = url.searchParams.get("root") ?? "";
      const reqPath = url.searchParams.get("path") ?? "";
      if (!reqRoot) {
        return send(200, {
          entries: [{ root: rootId, path: "", name: rootName, kind: "directory" }],
          truncated: false,
        });
      }
      if (reqRoot !== rootId) return send(403, { error: { code: "path_not_allowed" } });
      const dir = reqPath ? join(fixtureRoot, reqPath) : fixtureRoot;
      const dirents = await readdir(dir, { withFileTypes: true });
      const entries = [];
      for (const item of dirents) {
        const rel = reqPath ? `${reqPath}/${item.name}` : item.name;
        if (item.isDirectory()) {
          entries.push({ root: rootId, path: rel, name: item.name, kind: "directory" });
        }
      }
      entries.sort((a, b) => a.name.localeCompare(b.name));
      return send(200, { entries, truncated: false });
    }

    let raw = "";
    for await (const chunk of request) raw += chunk;
    const data = raw ? JSON.parse(raw) : {};

    if (request.method === "POST" && url.pathname === "/v1/library/folder-scan") {
      if (data.root !== rootId) return send(403, { error: { code: "path_not_allowed" } });
      const startDir = data.path ? join(fixtureRoot, data.path) : fixtureRoot;
      const found = await walkFiles(fixtureRoot, startDir);
      const groups = new Map();
      const assignedByVersion = new Map();
      for (const person of people) {
        for (const file of person.files) assignedByVersion.set(file.id, person.id);
      }
      for (const file of found) {
        fileIndex.set(file.file_version, file);
        const folderName = file.dir.split("/").at(-1) || rootName;
        const isMicroarray = file.kind === "RAW";
        const groupName = isMicroarray ? "Carol Smith" : folderName;
        const key = `${isMicroarray ? "kit" : "genome"}:${groupName.toLowerCase()}`;
        if (!groups.has(key)) {
          const byName = people.find((p) => p.name.toLowerCase() === groupName.toLowerCase());
          groups.set(key, {
            key,
            kind: isMicroarray ? "microarray" : "genome",
            name: groupName,
            folder: `${rootName}/${file.dir}`,
            ...(byName ? { existing_person_id: byName.id } : {}),
            files: [],
          });
        }
        const existingPerson = assignedByVersion.get(file.file_version);
        groups.get(key).files.push({
          root: rootId,
          path: file.rel,
          name: file.name,
          kind: file.kind,
          size_bytes: file.size_bytes,
          file_version: file.file_version,
          in_library: Boolean(existingPerson),
          ...(existingPerson ? { existing_person_id: existingPerson } : {}),
          ...(file.kind === "VCF" ? { build: "hg38" } : {}),
          ...(file.kind === "RAW" ? { vendor: "23andMe" } : {}),
        });
      }
      const proposals = [...groups.values()].sort((a, b) => a.name.localeCompare(b.name));
      const scanned = {
        root: rootId,
        path: data.path,
        folder_name: data.path ? data.path.split("/").at(-1) : rootName,
        proposals,
        file_count: found.length,
        truncated: forceTruncated,
      };
      // The response keeps the ownership read above even if the library changes while the hook holds it.
      if (onFolderScan) await onFolderScan({ registerDirectly });
      if (response.destroyed || response.writableEnded) return;
      return send(200, scanned);
    }

    if (request.method === "POST" && url.pathname === "/v1/library/people") {
      if (data.version !== version()) return send(409, { error: { code: "library_changed" } });
      generation++;
      const personId = generation.toString(16).padStart(32, "a");
      people.push({
        id: personId,
        name: data.name,
        ...(data.relationship ? { relationship: data.relationship } : {}),
        ...(data.note ? { note: data.note } : {}),
        files: [],
      });
      return send(200, { person_id: personId, version: version() });
    }

    if (request.method === "POST" && url.pathname === "/v1/library/register") {
      if (onRegister) await onRegister(data, request);
      if (response.destroyed || response.writableEnded) return;
      if (data.version !== version()) return send(409, { error: { code: "library_changed" } });
      const file = fileIndex.get(data.file_version);
      if (!file || file.rel !== data.path) return send(400, { error: { code: "usage" } });
      registeredPaths.push(data.path);
      generation++;
      let person = people.find((p) => p.id === data.person_id);
      if (!person && data.name) {
        person = { id: generation.toString(16).padStart(32, "b"), name: data.name, files: [] };
        people.push(person);
      }
      if (!person) return send(404, { error: { code: "not_found" } });
      if (!person.files.some((f) => f.id === file.file_version)) {
        person.files.push({
          id: file.file_version,
          name: file.name,
          kind: file.kind,
          size_bytes: file.size_bytes,
          status: "ready",
          selection: { root: rootId, path: file.rel, file_version: file.file_version },
        });
      }
      return send(200, { person_id: person.id, file_id: file.file_version, version: version() });
    }

    return send(404, { error: { code: "not_found" } });
  });

  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(
    () =>
      new Promise((resolve) => {
        server.closeAllConnections?.();
        server.close(resolve);
      })
  );
  const { port } = server.address();
  const privateDir = await mkdtemp(join(tmpdir(), "wgse-scan-srv-"));
  await mkdir(privateDir, { recursive: true, mode: 0o700 });
  t.after(() => rm(privateDir, { recursive: true, force: true }));
  const discovery = join(privateDir, "server.json");
  await writeFile(discovery, JSON.stringify({ url: `http://127.0.0.1:${port}/v1`, pid: process.pid, token }), {
    mode: 0o600,
  });
  return { discovery, rootName, people, registeredPaths, registerDirectly };
}

test("#2198: create empty person in Library and Add, then recursively scan folder tree into proposals with selective/all import and dismiss", async (t) => {
  const fixtureRoot = await createFixtureTree(t);
  const { discovery, rootName } = await startFixtureServer(t, fixtureRoot, { forceTruncated: true });
  const previewUrl = await startPreview(t, ["--api", "real", "--server-json", discovery, "--library-edits"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });

  // 1. Start in empty Library and create a named empty person (Bob) with relationship & note
  await page.goto(`${previewUrl}/next/`);
  await page.getByRole("button", { name: "New person" }).click();
  const dialog = page.getByRole("dialog", { name: "Add a person" });
  await dialog.waitFor();
  await dialog.getByLabel("Name").fill("Bob");
  await dialog.getByLabel("Relationship").fill("Brother");
  await dialog.getByLabel("Note").fill("Reads arriving soon");
  await dialog.getByRole("button", { name: "Create person" }).click();
  await dialog.waitFor({ state: "detached" });

  // Bob appears in Library with "No files" status
  const libraryTable = page.getByRole("table", { name: "Library" });
  await libraryTable.getByRole("link", { name: "Bob", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
  await libraryTable.getByText("No files").waitFor();

  // 2. Navigate to /next/add and create another empty person directly from Add
  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Add person without files" }).click();
  const addDialog = page.getByRole("dialog", { name: "Add a person" });
  await addDialog.waitFor();
  await addDialog.getByLabel("Name").fill("Elena");
  await addDialog.getByRole("button", { name: "Create person" }).click();
  await addDialog.waitFor({ state: "detached" });
  await page.getByText("Elena added to the library.").waitFor();

  // 3. Scan the fixture family subfolder recursively into proposals
  await page.getByRole("button", { name: "Find genome files in a folder" }).click();
  await page.getByRole("button", { name: rootName }).click();
  await page.getByRole("button", { name: "family", exact: true }).click(); // locator-guard: dynamic — fixture directory name
  await page.getByRole("button", { name: "Scan this folder" }).click();

  // Proposals heading, truncation ("more files") note, and all 3 grouped people appear
  await page.getByRole("heading", { name: "Proposals from family" }).waitFor();
  await page.getByText(/More files exist in this folder/).waitFor();
  await page.getByText("Matches existing person").waitFor();

  const proposals = page.locator("ol.proposal-list > li");
  assert.equal(await proposals.count(), 3);

  // Dismiss Carol Smith, then verify Restore dismissed brings her back, then dismiss again
  const carolCard = proposals.filter({ hasText: "Carol Smith" });
  await carolCard.getByRole("button", { name: "Dismiss" }).click();
  assert.equal(await proposals.count(), 2);
  await page.getByRole("button", { name: "Show 1 dismissed" }).click();
  assert.equal(await proposals.count(), 3);
  await carolCard.getByRole("button", { name: "Dismiss" }).click();
  assert.equal(await proposals.count(), 2);

  // Uncheck Alice so only Bob (2 files) is selected, then click Add selected (2)
  await page.getByRole("checkbox", { name: "Select Alice" }).uncheck();
  await page.getByRole("button", { name: "Add selected (2)" }).click();
  await page.getByText(/Added 2 files for 1 person/).waitFor();

  // Click Add all (2) to import the remaining Alice proposal
  await page.getByRole("button", { name: "Add all (2)" }).click();
  await page.getByText(/Added 4 files for 2 people/).waitFor();

  // 4. Scan the large/ folder (24 files across 2 people) and import all without a 20-file ceiling
  await page.getByRole("button", { name: "Scan another folder" }).click();
  await page.getByRole("button", { name: "Up one folder" }).click();
  await page.getByRole("button", { name: "large", exact: true }).click(); // locator-guard: dynamic — fixture directory name
  await page.getByRole("button", { name: "Scan this folder" }).click();
  await page.getByRole("heading", { name: "Proposals from large" }).waitFor();
  await page.getByRole("button", { name: "Add all (24)" }).click();
  await page.getByText(/Added 24 files for 2 people/).waitFor();

  // 5. Return to Library and confirm Alice, Bob (with files), CohortA, CohortB, and empty Elena are all listed
  await page.goto(`${previewUrl}/next/`);
  const finalTable = page.getByRole("table", { name: "Library" });
  for (const name of ["Alice", "Bob", "CohortA", "CohortB", "Elena"]) {
    await finalTable.getByRole("link", { name, exact: true }).waitFor();
  }
});

test("#2198: read-only sessions hide empty-person creation and Add folder scanning", async (t) => {
  const previewUrl = await startPreview(t, ["--mock-speed", "10"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1200, height: 800 } });

  await page.goto(`${previewUrl}/next/`);
  await page.getByRole("heading", { name: "Library" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "New person" }).count(), 0);
  await page.goto(`${previewUrl}/next/add`);
  assert.equal(await page.getByRole("button", { name: "Scan a folder" }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Find genome files in a folder" }).count(), 0);
});

test("#2198: Add all disables competing intake controls and aborts panel-owned requests on teardown", async (t) => {
  const fixtureRoot = await createFixtureTree(t);
  let registerHits = 0;
  let releaseFirst;
  const firstHit = new Promise((resolve) => {
    releaseFirst = resolve;
  });
  let unblockRegister;
  const registerGate = new Promise((resolve) => {
    unblockRegister = resolve;
  });
  t.after(() => unblockRegister?.());

  const { discovery, rootName } = await startFixtureServer(t, fixtureRoot, {
    onRegister: async () => {
      registerHits += 1;
      if (registerHits === 1) {
        releaseFirst();
        await registerGate;
      }
    },
  });
  const previewUrl = await startPreview(t, ["--api", "real", "--server-json", discovery, "--library-edits"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });

  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Find genome files in a folder" }).click();
  await page.getByRole("button", { name: rootName }).click();
  await page.getByRole("button", { name: "family", exact: true }).click(); // locator-guard: dynamic — fixture directory name
  await page.getByRole("button", { name: "Scan this folder" }).click();
  await page.getByRole("heading", { name: "Proposals from family" }).waitFor();

  // Start Add all and hold the first register call in flight
  await page.getByRole("button", { name: "Add all (5)" }).click();
  await firstHit;

  // All competing intake controls in AddGenome must be disabled while the scan panel is busy
  for (const label of [
    "Choose files",
    "Choose a folder",
    "Scan a folder",
    "Find genome files in a folder",
    "Add person without files",
  ]) {
    assert.equal(
      await page.getByRole("button", { name: label }).isDisabled(),
      true,
      `Expected "${label}" to be disabled while scan panel is importing`
    );
  }

  // Tear down the view mid-import and release the held request; the aborted loop must not register more files
  await page.goto(`${previewUrl}/next/`);
  await page.getByRole("heading", { name: "Library" }).waitFor();
  unblockRegister();
  await new Promise((resolve) => setTimeout(resolve, 250));
  assert.equal(registerHits, 1, "Import loop must abort on teardown instead of registering remaining files");
});

test("#2198: library_changed refresh reconciles proposals before retrying Add all", async (t) => {
  const fixtureRoot = await createFixtureTree(t);
  const { discovery, rootName, people, registeredPaths, registerDirectly } = await startFixtureServer(t, fixtureRoot);
  const previewUrl = await startPreview(t, ["--api", "real", "--server-json", discovery, "--library-edits"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });

  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Find genome files in a folder" }).click();
  await page.getByRole("button", { name: rootName }).click();
  await page.getByRole("button", { name: "family", exact: true }).click(); // locator-guard: dynamic — fixture directory name
  await page.getByRole("button", { name: "Scan this folder" }).click();
  await page.getByRole("heading", { name: "Proposals from family" }).waitFor();
  await page.getByRole("button", { name: "Add all (5)" }).waitFor();

  // Another session registers Alice's two files to "Alice External", advancing the library version
  registerDirectly("family/Alice/S101_wgs.bam", "Alice External");
  registerDirectly("family/Alice/S101_calls.vcf", "Alice External");

  // Attempting Add all hits 409 library_changed and requires a refresh
  await page.getByRole("button", { name: "Add all (5)" }).click();
  await page.getByRole("button", { name: "Refresh library" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Add all (5)" }).isDisabled(), true);

  // Refresh reconciles proposals via rescan + refreshed inventory: Alice's files are now already in library
  await page.getByRole("button", { name: "Refresh library" }).click();
  await page.getByRole("button", { name: "Add all (3)" }).waitFor();
  await page.getByText("All files are already in the library").waitFor();

  // Retrying Add all registers only the 3 still-pending files without reassigning Alice's files or duplicating Alice
  await page.getByRole("button", { name: "Add all (3)" }).click();
  await page.getByText(/Added 3 files for 2 people/).waitFor();
  assert.equal(
    registeredPaths.some((path) => path.includes("Alice/")),
    false,
    "Externally registered Alice files must not be re-registered"
  );
  assert.deepEqual(people.map((person) => person.name).sort(), ["Alice External", "Bob", "Carol Smith"]);
  const aliceExternal = people.find((person) => person.name === "Alice External");
  assert.equal(aliceExternal?.files.length, 2);
});

test("#2198: post-import refresh reconciles external registrations and requires review when version advances", async (t) => {
  const fixtureRoot = await createFixtureTree(t);
  let externalApplied = false;
  const { discovery, rootName, people, registeredPaths } = await startFixtureServer(t, fixtureRoot, {
    onLibraryGet: ({ registerDirectly, registeredPaths: paths }) => {
      // Right after Bob's 2 files finish registering and before the post-import GET responds,
      // another session registers Alice's pending files to "Alice External".
      if (!externalApplied && paths.length === 2) {
        externalApplied = true;
        registerDirectly("family/Alice/S101_wgs.bam", "Alice External");
        registerDirectly("family/Alice/S101_calls.vcf", "Alice External");
      }
    },
  });
  const previewUrl = await startPreview(t, ["--api", "real", "--server-json", discovery, "--library-edits"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });

  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Find genome files in a folder" }).click();
  await page.getByRole("button", { name: rootName }).click();
  await page.getByRole("button", { name: "family", exact: true }).click(); // locator-guard: dynamic — fixture directory name
  await page.getByRole("button", { name: "Scan this folder" }).click();
  await page.getByRole("heading", { name: "Proposals from family" }).waitFor();

  // Uncheck Alice and Carol Smith so only Bob (2 files) is imported first
  await page.getByRole("checkbox", { name: "Select Alice" }).uncheck();
  await page.getByRole("checkbox", { name: "Select Carol Smith" }).uncheck();
  await page.getByRole("button", { name: "Add selected (2)" }).click();
  await page.getByText(/Added 2 files for 1 person/).waitFor();

  // Post-import refresh saw a newer version: Alice's files were reconciled to already in library,
  // and because Carol Smith is still pending under a newer version, review is required before Add all.
  assert.equal(externalApplied, true);
  await page.getByRole("button", { name: "Refresh library" }).waitFor();
  const addRemaining = page.getByRole("button", { name: "Add all (1)" });
  await addRemaining.waitFor();
  assert.equal(await addRemaining.isDisabled(), true);

  // Refreshing review clears the gate and lets the user add only Carol Smith's remaining file
  await page.getByRole("button", { name: "Refresh library" }).click();
  await page.waitForFunction(() => {
    const buttons = [...document.querySelectorAll("button")];
    const target = buttons.find((button) => button.textContent?.includes("Add all (1)"));
    return Boolean(target && !target.disabled);
  });
  await addRemaining.click();
  await page.getByText(/Added 3 files for 2 people/).waitFor();

  assert.equal(
    registeredPaths.some((path) => path.includes("Alice/")),
    false,
    "Externally registered Alice files must not be reassigned after post-import refresh"
  );
  assert.deepEqual(people.map((person) => person.name).sort(), ["Alice External", "Bob", "Carol Smith"]);
  const aliceExternal = people.find((person) => person.name === "Alice External");
  assert.equal(aliceExternal?.files.length, 2);
});

test("#2251: a library refresh while the scan is pending blocks Add until the proposals are re-planned", async (t) => {
  const fixtureRoot = await createFixtureTree(t);
  let libraryReads = 0;
  const readWaiters = [];
  const waitForLibraryReads = (count) => {
    const target = libraryReads + count;
    return new Promise((resolve) => readWaiters.push({ target, resolve }));
  };
  let holdScan = async () => {};
  // A pending sex check makes the app re-read the library in the background every few seconds.
  const pollingPerson = {
    id: "d".repeat(32),
    name: "Dana",
    files: [{ id: "d".repeat(64), name: "dana.bam", kind: "BAM", size_bytes: 1, status: "ready", sex_pending: true }],
  };
  const { discovery, rootName, people, registeredPaths } = await startFixtureServer(t, fixtureRoot, {
    seedPeople: [pollingPerson],
    onLibraryGet: () => {
      libraryReads += 1;
      for (const waiter of readWaiters.filter(({ target }) => libraryReads >= target)) {
        readWaiters.splice(readWaiters.indexOf(waiter), 1);
        waiter.resolve();
      }
    },
    onFolderScan: (fixture) => holdScan(fixture),
  });
  const previewUrl = await startPreview(t, ["--api", "real", "--server-json", discovery, "--library-edits"]);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  const panel = page.locator("section.scan-proposals");
  const changedWhileScanning = panel.getByText("The library changed while scanning");

  await page.goto(`${previewUrl}/next/add`);
  await page.getByRole("button", { name: "Find genome files in a folder" }).click();
  await page.getByRole("button", { name: rootName }).click();
  await page.getByRole("button", { name: "family", exact: true }).click(); // locator-guard: dynamic — fixture directory name

  // Background reads that find the same version leave the scan applicable. The
  // second read after the hold starts proves the first one reached the page.
  holdScan = () => waitForLibraryReads(2);
  await page.getByRole("button", { name: "Scan this folder" }).click();
  await page.getByRole("heading", { name: "Proposals from family" }).waitFor();
  await page.waitForFunction(() =>
    [...document.querySelectorAll("button")].some((b) => b.textContent?.includes("Add all (5)") && !b.disabled)
  );
  assert.equal(await changedWhileScanning.count(), 0);

  // Another session registers Alice's BAM while the scan response is held, and
  // the page's background refresh picks up the newer library version.
  holdScan = async ({ registerDirectly }) => {
    registerDirectly("family/Alice/S101_wgs.bam", "Alice External");
    await waitForLibraryReads(2);
  };
  await page.getByRole("button", { name: "Scan another folder" }).click();
  await page.getByRole("button", { name: "Scan this folder" }).click();
  await page.getByRole("heading", { name: "Proposals from family" }).waitFor();
  await changedWhileScanning.waitFor();
  assert.equal(await page.getByRole("button", { name: "Add all (5)" }).isDisabled(), true);
  assert.deepEqual(registeredPaths, []);

  // Refreshing re-plans against the newer library: Alice's BAM is no longer proposed.
  holdScan = async () => {};
  await panel.getByRole("button", { name: "Refresh library" }).click();
  await page.waitForFunction(() =>
    [...document.querySelectorAll("button")].some((b) => b.textContent?.includes("Add all (4)") && !b.disabled)
  );
  assert.equal(await changedWhileScanning.count(), 0);
  await page.getByRole("button", { name: "Add all (4)" }).click();
  await page.getByText(/Added 4 files for/).waitFor();

  assert.equal(registeredPaths.includes("family/Alice/S101_wgs.bam"), false);
  const aliceExternal = people.find((person) => person.name === "Alice External");
  assert.deepEqual(aliceExternal?.files.map((file) => file.name).sort(), ["S101_calls.vcf", "S101_wgs.bam"]);
});
