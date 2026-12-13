import assert from "node:assert/strict";
import { readFileSync, readlinkSync } from "node:fs";
import { chmod, cp, lstat, mkdir, mkdtemp, readdir, readFile, realpath, rm, stat, symlink, utimes, writeFile } from "node:fs/promises";
import { hostname, tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { spawn, spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseFlatToml } from "../dist/shared/rendering.js";

const { writeFileAtomically } = await import("../dist/web/src/server/atomic-file.js");
const { loadBundleState, saveBundleState, takeBundleStateWarning } = await import("../dist/web/src/server/bundle-state.js");
const { bootstrapConfigFiles } = await import("../dist/web/src/server/config-bootstrap.js");
const { initialCheckedOptions, initialFieldValues, loadConfig, saveConfig } = await import("../dist/web/src/server/config-store.js");
const { loadLocalizedBundle } = await import("../dist/web/src/server/bundle-loader.js");
const { withSettingsFileLock } = await import("../dist/web/src/server/settings-lock.js");

function lockRecord(pid) {
  return JSON.stringify({ pid, host: hostname(), token: "test" });
}

async function tempDirectory(t) {
  const directory = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-config-store-"));
  t.after(() => rm(directory, { force: true, recursive: true }));
  return directory;
}

test("1087 packaged backend loads TOML without development node_modules", async (t) => {
  const resources = await tempDirectory(t);
  const tauriRoot = fileURLToPath(new URL("../web/packagers/tauri/", import.meta.url));
  const config = JSON.parse(await readFile(path.join(tauriRoot, "tauri.conf.json"), "utf8"));
  for (const [source, target] of Object.entries(config.bundle.resources)) {
    if (target === "app/dist" || target.startsWith("app/node_modules/")) {
      await cp(path.resolve(tauriRoot, source), path.join(resources, target), { recursive: true });
    }
  }
  const moduleURL = (name) => pathToFileURL(path.join(resources, "app/dist/web/src/server", name)).href;
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    const toml = await import(${JSON.stringify(moduleURL("config-toml.js"))});
    assert.equal(toml.parseConfigToml("cpu_threads = 3").cpu_threads, 3);
    await import(${JSON.stringify(moduleURL("workspace-move.js"))});
  `], { cwd: resources, env: { ...process.env, NODE_PATH: "" }, encoding: "utf8" });
  assert.equal(child.status, 0, child.stderr);
});

test("a truncated state.json is backed up and reported instead of silently reset", async (t) => {
  const bundleRoot = await tempDirectory(t);
  await writeFile(path.join(bundleRoot, "state.json"), '{"selectedPageID": "vcf", "fieldValues": {"sam');

  const state = await loadBundleState(bundleRoot);

  assert.equal(state.selectedPageID, null);
  const backups = (await readdir(bundleRoot)).filter((name) => name.startsWith("state.json.corrupt-"));
  assert.equal(backups.length, 1);
  assert.equal(await readFile(path.join(bundleRoot, backups[0]), "utf8"), '{"selectedPageID": "vcf", "fieldValues": {"sam');
  assert.match(takeBundleStateWarning(bundleRoot), /could not be read.*state\.json\.corrupt-/);
  assert.equal(takeBundleStateWarning(bundleRoot), undefined);
});

test("state.json read errors other than a missing file are not swallowed", async (t) => {
  const bundleRoot = await tempDirectory(t);
  await mkdir(path.join(bundleRoot, "state.json"));

  await assert.rejects(loadBundleState(bundleRoot), /EISDIR/);
});

test("state saves go through a temp file and leave no partial files behind", async (t) => {
  const bundleRoot = await tempDirectory(t);

  await Promise.all([
    saveBundleState({ selectedPageID: "a" }, bundleRoot),
    saveBundleState({ fieldValues: { sample: "HG001" } }, bundleRoot),
  ]);

  const saved = JSON.parse(await readFile(path.join(bundleRoot, "state.json"), "utf8"));
  assert.equal(saved.selectedPageID, "a");
  assert.deepEqual(saved.fieldValues, { sample: "HG001" });
  assert.deepEqual(await readdir(bundleRoot), ["state.json"]);
});

test("atomic writes follow symlinks and keep file permissions", { skip: process.platform === "win32" }, async (t) => {
  const directory = await tempDirectory(t);
  const target = path.join(directory, "real.toml");
  const link = path.join(directory, "linked.toml");
  await writeFile(target, "old\n");
  await chmod(target, 0o600);
  await symlink(target, link);

  await writeFileAtomically(link, "new\n");

  assert.equal(await readFile(target, "utf8"), "new\n");
  assert.equal((await stat(target)).mode & 0o777, 0o600);
  assert.ok((await lstat(link)).isSymbolicLink());
});

test("on Windows, saving waits out another process briefly holding the file open", { skip: process.platform !== "win32" && "Windows file sharing" }, async (t) => {
  const directory = await tempDirectory(t);
  const target = path.join(directory, "config.toml");
  await writeFile(target, "old\n");
  // Opened without delete sharing, as a reader or virus scanner may, which makes a rename over it fail.
  // It lets go when told on stdin, so the test doesn't depend on how fast a busy runner schedules it.
  const holder = spawn("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command",
    `$f = [IO.File]::Open('${target.replaceAll("'", "''")}', 'Open', 'Read', 'Read'); 'locked'; [void][Console]::In.ReadLine(); $f.Close(); 'released'`]);
  t.after(() => holder.kill());
  let output = "";
  const said = (word) => new Promise((resolve, reject) => {
    const check = () => output.includes(word) && resolve();
    holder.stdout.on("data", (data) => {
      output += String(data);
      check();
    });
    holder.on("exit", (code) => reject(new Error(`the lock holder exited (${code}) before saying ${word}: ${output}`)));
    check();
  });
  await said("locked");

  // The first renames fail while the file is held; the save is still retrying when it's let go.
  const saving = writeFileAtomically(target, "new\n");
  await new Promise((resolve) => setTimeout(resolve, 30));
  holder.stdin.write("\n");
  await said("released");
  await saving;

  assert.equal(await readFile(target, "utf8"), "new\n");
  assert.deepEqual((await readdir(directory)).filter((name) => name.endsWith(".tmp")), []);
});

function parseSavedToml(text) {
  for (const python of ["python3", "python"]) {
    const result = spawnSync(python, [
      "-c", "import json,sys,tomllib; print(json.dumps(tomllib.loads(sys.stdin.read())))",
    ], { input: text, encoding: "utf8" });
    if (result.error?.code === "ENOENT" || /No module named ['"]tomllib['"]/.test(result.stderr ?? "")) continue;
    assert.equal(result.status, 0, result.stderr || String(result.error ?? ""));
    return JSON.parse(result.stdout);
  }
  return parseFlatToml(text);
}

test("#1052 WGSExtract download consent and other toggles persist as native TOML booleans", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const page = JSON.parse(await readFile(new URL("../../examples/WGSExtract/pages/settings.json", import.meta.url), "utf8"));
  const control = page.sections.flatMap((section) => section.controls ?? []).find((item) => item.kind === "configEditor");

  for (const [value, expected] of [[false, false], ["true", true], ["false", false]]) {
    const saved = await saveConfig(control, undefined, {
      atomic_outputs: value, keep_awake: value, allow_reference_downloads: value,
      output_directory: "123", reference_library: "false",
    }, bundleRoot);
    const text = await readFile(saved.path, "utf8");
    const parsed = parseSavedToml(text);
    assert.equal(parsed.atomic_outputs, expected);
    assert.equal(parsed.keep_awake, expected);
    assert.equal(parsed.allow_reference_downloads, expected);
    assert.equal(parsed.output_directory, "123");
    assert.equal(parsed.reference_library, "false");
    assert.match(text, new RegExp(`atomic_outputs = ${expected}\\n`));
    const loaded = await loadConfig(control, undefined, bundleRoot);
    assert.equal(loaded.values.atomic_outputs, expected);
    assert.equal(loaded.values.keep_awake, expected);
    assert.equal(loaded.values.allow_reference_downloads, expected);
  }
});

test("1087 saving visible Basic settings preserves omitted advanced settings and CLI-only data", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const control = {
    id: "settings", kind: "configEditor",
    configFile: { path: "{{bundleWorkspace}}/config.toml", format: "toml" },
    settings: [
      { id: "output", key: "output_directory", kind: "path", advancedOnly: true },
      { id: "reference", key: "reference_library", kind: "path" },
    ],
  };
  const file = path.join(bundleRoot, "config.toml");
  await writeFile(file, 'output_directory = "/intentional/cli/output"\nreference_library = "/old"\nserver_allowed_paths = ["/shared"]\n[dev]\nreal_genome_tests_enabled = true\n');

  await saveConfig(control, undefined, { reference_library: "/new" }, bundleRoot);

  const saved = parseSavedToml(await readFile(file, "utf8"));
  assert.equal(saved.output_directory, "/intentional/cli/output");
  assert.equal(saved.reference_library, "/new");
  assert.deepEqual(saved.server_allowed_paths, ["/shared"]);
  assert.equal(saved.dev.real_genome_tests_enabled, true);
});

function textSettingsControl(keys) {
  return {
    id: "settings", kind: "configEditor",
    configFile: { path: "{{bundleWorkspace}}/config.toml", format: "toml" },
    settings: keys.map((key) => ({ id: key, key, kind: "text" })),
  };
}

test("#1230 overlapping saves, through the file and an alias of it, keep every change", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const alias = path.join(bundleRoot, "alias");
  await symlink(bundleRoot, alias, "junction");
  const file = path.join(bundleRoot, "config.toml");
  await writeFile(file, 'cli_only = "keep"\n');
  const control = textSettingsControl(["first", "second", "third"]);

  await Promise.all([
    saveConfig(control, undefined, { first: "1" }, bundleRoot),
    saveConfig(control, undefined, { second: "2" }, bundleRoot),
    saveConfig(control, path.join(alias, "config.toml"), { third: "3" }, bundleRoot),
  ]);

  assert.deepEqual({ ...parseSavedToml(await readFile(file, "utf8")) }, { cli_only: "keep", first: "1", second: "2", third: "3" });
  assert.ok((await lstat(alias)).isSymbolicLink());
  assert.deepEqual((await readdir(bundleRoot)).sort(), ["alias", "config.toml"]);
});

test("#1230 a settings file symlinked to a file not yet created is saved where the link points, as the CLI saves it", async (t) => {
  const bundleRoot = await tempDirectory(t);
  if (process.platform === "win32") {
    t.skip("file symlinks need Developer Mode on Windows");
    return;
  }
  await mkdir(path.join(bundleRoot, "real"));
  const link = path.join(bundleRoot, "config.toml");
  await symlink(path.join(bundleRoot, "real", "config.toml"), link);

  await saveConfig(textSettingsControl(["first"]), undefined, { first: "1" }, bundleRoot);

  assert.ok((await lstat(link)).isSymbolicLink());
  assert.deepEqual({ ...parseSavedToml(await readFile(path.join(bundleRoot, "real", "config.toml"), "utf8")) }, { first: "1" });
});

test("#1230 a settings file linked through a linked folder and .. to a file not yet created is saved where the CLI saves it", async (t) => {
  const bundleRoot = await tempDirectory(t);
  if (process.platform === "win32") {
    t.skip("file symlinks need Developer Mode on Windows");
    return;
  }
  await mkdir(path.join(bundleRoot, "real", "sub"), { recursive: true });
  await symlink(path.join(bundleRoot, "real", "sub"), path.join(bundleRoot, "alias"));
  await symlink(`alias${path.sep}..${path.sep}saved.toml`, path.join(bundleRoot, "config.toml"));

  await saveConfig(textSettingsControl(["first"]), undefined, { first: "1" }, bundleRoot);

  assert.deepEqual({ ...parseSavedToml(await readFile(path.join(bundleRoot, "real", "saved.toml"), "utf8")) }, { first: "1" });
  await assert.rejects(stat(path.join(bundleRoot, "saved.toml")), { code: "ENOENT" });
});

test("#1230 saving through a linked folder and .. follows the CLI's platform path semantics", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const real = path.join(bundleRoot, "real");
  const link = path.join(bundleRoot, "link");
  await mkdir(path.join(real, "sub"), { recursive: true });
  await symlink(path.join(real, "sub"), link, "junction");
  const control = textSettingsControl(["first"]);

  await saveConfig(control, `${link}${path.sep}..${path.sep}config.toml`, { first: "1" }, bundleRoot);

  // Python's Windows realpath normalizes `..` before following links. On POSIX the link is followed first.
  const [expected, unexpected] = process.platform === "win32" ? [bundleRoot, real] : [real, bundleRoot];
  assert.deepEqual({ ...parseSavedToml(await readFile(path.join(expected, "config.toml"), "utf8")) }, { first: "1" });
  await assert.rejects(stat(path.join(unexpected, "config.toml")), { code: "ENOENT" });
});

test("#1230 a slow save keeps its lock however long it takes", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  await writeFile(file, 'first = "1"\n');
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const saver = spawn(process.execPath, ["-e", "setTimeout(() => {}, 30_000)"], { stdio: "ignore" });
  t.after(() => saver.kill());
  await writeFile(lock, lockRecord(saver.pid));
  const hourAgo = new Date(Date.now() - 3_600_000);
  await utimes(lock, hourAgo, hourAgo);

  await assert.rejects(withSettingsFileLock(file, () => writeFile(file, "overtaken\n"), 200), /Timed out waiting/);
  assert.equal(await readFile(file, "utf8"), 'first = "1"\n');
});

test("#1230 saves from separate app processes keep every change", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const moduleURL = new URL("../dist/web/src/server/config-store.js", import.meta.url).href;
  const saver = (prefix) => new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["--input-type=module", "-e", `
      const { saveConfig } = await import(${JSON.stringify(moduleURL)});
      for (let index = 0; index < 25; index++) {
        const key = ${JSON.stringify(prefix)} + index;
        const control = { id: "settings", kind: "configEditor", configFile: { path: "{{bundleWorkspace}}/config.toml" }, settings: [{ id: key, key, kind: "text" }] };
        await saveConfig(control, undefined, { [key]: "saved" }, ${JSON.stringify(bundleRoot)});
      }
    `], { stdio: ["ignore", "ignore", "pipe"] });
    let stderr = "";
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("error", reject);
    child.on("exit", (code) => code === 0 ? resolve() : reject(new Error(stderr)));
  });

  await Promise.all([saver("a"), saver("b"), saver("c")]);

  const saved = parseSavedToml(await readFile(path.join(bundleRoot, "config.toml"), "utf8"));
  assert.equal(Object.keys(saved).length, 75);
});

test("#1230 a lock left by a save that crashed does not block saving", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const exited = spawnSync(process.execPath, ["-e", "process.stdout.write(String(process.pid))"], { encoding: "utf8" });
  const lock = path.join(bundleRoot, ".config.toml.lock");
  await writeFile(lock, lockRecord(Number(exited.stdout)));

  await saveConfig(textSettingsControl(["first"]), undefined, { first: "1" }, bundleRoot);

  assert.deepEqual({ ...parseSavedToml(await readFile(path.join(bundleRoot, "config.toml"), "utf8")) }, { first: "1" });
  await assert.rejects(stat(lock), { code: "ENOENT" });
});

for (const [left, write] of [
  ["by this app, when removing it failed", (lock) => writeFile(lock, lockRecord(process.pid))],
  ["empty, by a save that crashed before writing its owner", async (lock) => {
    await writeFile(lock, "");
    const minuteAgo = new Date(Date.now() - 60_000);
    await utimes(lock, minuteAgo, minuteAgo);
  }],
]) {
  test(`#1230 a lock left ${left} does not block saving`, async (t) => {
    const bundleRoot = await tempDirectory(t);
    const lock = path.join(bundleRoot, ".config.toml.lock");
    await write(lock);

    await withSettingsFileLock(path.join(bundleRoot, "config.toml"), (target) => writeFile(target, "saved\n"), 2_000);

    assert.equal(await readFile(path.join(bundleRoot, "config.toml"), "utf8"), "saved\n");
    await assert.rejects(stat(lock), { code: "ENOENT" });
  });
}

function exitedPid() {
  return Number(spawnSync(process.execPath, ["-e", "process.stdout.write(String(process.pid))"], { encoding: "utf8" }).stdout);
}

/** The machine ID a lock record names on Linux, as the CLI's `_machine_id` reads it. */
function thisMachineId() {
  for (const source of ["/etc/machine-id", "/var/lib/dbus/machine-id"]) {
    try {
      const machineId = readFileSync(source, "utf8").trim();
      if (machineId) {
        return machineId;
      }
    }
    catch {
      // Containers may lack either.
    }
  }
  return undefined;
}

/**
 * The boot and PID namespace a lock record names on Linux, and the machine ID where there is one, as the CLI's
 * `_process_identity` reads them.
 */
function thisIdentity() {
  if (process.platform !== "linux") {
    return undefined;
  }
  const machineId = thisMachineId();
  const pidNamespace = `${readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim()}/${readlinkSync("/proc/self/ns/pid")}`;
  return { ...(machineId === undefined ? {} : { machine_id: machineId }), pid_namespace: pidNamespace };
}

const noIdentity = thisIdentity()?.machine_id === undefined && "no machine ID, boot and PID namespace to compare";
const noPidNamespace = thisIdentity() === undefined && "no boot and PID namespace to compare";
const otherBoot = "00000000-0000-0000-0000-000000000000";

function identifiedLockRecord(pid, identity) {
  return JSON.stringify({ pid, host: hostname(), token: "test", ...identity });
}

for (const [owner, identity] of [
  // A container with the host's network has its name but its own process IDs. It shares this boot.
  ["another PID namespace on this machine", () => ({ ...thisIdentity(), pid_namespace: `${thisIdentity().pid_namespace.split("/")[0]}/pid:[1]` })],
  // The same, from a container without a machine ID.
  ["another PID namespace without a machine ID", () => ({ pid_namespace: `${thisIdentity().pid_namespace.split("/")[0]}/pid:[1]` })],
  // Another computer given this one's name, sharing the folder; it booted apart.
  ["another machine of this name", () => ({ machine_id: "fedcba9876543210fedcba9876543210", pid_namespace: `${otherBoot}/pid:[1]` })],
]) {
  test(`#2335 a lock from ${owner} is kept`, { skip: noIdentity }, async (t) => {
    // A process ID missing here may be running there.
    const bundleRoot = await tempDirectory(t);
    const file = path.join(bundleRoot, "config.toml");
    const lock = path.join(bundleRoot, ".config.toml.lock");
    const record = identifiedLockRecord(exitedPid(), identity());
    await writeFile(lock, record);

    await assert.rejects(withSettingsFileLock(file, () => writeFile(file, "overtaken\n"), 200), /delete the lock/);
    assert.equal(await readFile(lock, "utf8"), record);
    await assert.rejects(stat(file), { code: "ENOENT" });
  });
}

test("#2335 a lock naming a machine is kept where this app can't tell its own", async (t) => {
  // Windows or macOS reading a lock written from WSL: a WSL process ID can't be checked here.
  const bundleRoot = await tempDirectory(t);
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const record = identifiedLockRecord(exitedPid(), { machine_id: "0123456789abcdef0123456789abcdef", pid_namespace: `${otherBoot}/pid:[1]` });
  await writeFile(lock, record);
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    Object.defineProperty(process, "platform", { value: "darwin" });
    const { withSettingsFileLock } = await import(${JSON.stringify(new URL("../dist/web/src/server/settings-lock.js", import.meta.url).href)});
    const file = ${JSON.stringify(path.join(bundleRoot, "config.toml"))};
    await withSettingsFileLock(file, () => import("node:fs/promises").then((fs) => fs.writeFile(file, "overtaken\\n")), 200);
  `], { encoding: "utf8" });

  assert.notEqual(child.status, 0);
  assert.match(child.stderr, /delete the lock/);
  assert.equal(await readFile(lock, "utf8"), record);
  await assert.rejects(stat(path.join(bundleRoot, "config.toml")), { code: "ENOENT" });
});

for (const [left, identity] of [
  // Its owner exited with the reboot, though a container shares this boot.
  ["on this machine before a reboot", () => ({ ...thisIdentity(), pid_namespace: `${otherBoot}/pid:[1]` })],
  ["by a save that crashed in this PID namespace", () => thisIdentity()],
]) {
  test(`#2335 a lock left ${left} does not block saving`, { skip: noIdentity }, async (t) => {
    const bundleRoot = await tempDirectory(t);
    const lock = path.join(bundleRoot, ".config.toml.lock");
    await writeFile(lock, identifiedLockRecord(exitedPid(), identity()));

    await withSettingsFileLock(path.join(bundleRoot, "config.toml"), (target) => writeFile(target, "saved\n"), 2_000);

    assert.equal(await readFile(path.join(bundleRoot, "config.toml"), "utf8"), "saved\n");
    await assert.rejects(stat(lock), { code: "ENOENT" });
  });
}

test("#2335 a lock records its machine, boot and PID namespace on Linux", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const lock = path.join(bundleRoot, ".config.toml.lock");
  let recorded;
  await withSettingsFileLock(path.join(bundleRoot, "config.toml"), async () => {
    recorded = JSON.parse(await readFile(lock, "utf8"));
  });

  const identity = Object.fromEntries(Object.entries(recorded).filter(([key]) => key === "machine_id" || key === "pid_namespace"));
  assert.deepEqual(identity, thisIdentity() ?? {});
});

/**
 * Saves `file`'s own lock record into it from another app process that reads no machine ID, as in a Linux container
 * without one; with `pidNamespaceLink`, that process is in that PID namespace of this boot.
 */
function saveWithoutMachineId(file, timeoutMs, pidNamespaceLink) {
  return spawnSync(process.execPath, ["--input-type=module", "-e", `
    import fs from "node:fs";
    import { syncBuiltinESMExports } from "node:module";
    const readFileSync = fs.readFileSync;
    fs.readFileSync = (source, ...rest) => {
      if (source === "/etc/machine-id" || source === "/var/lib/dbus/machine-id") {
        throw Object.assign(new Error("no machine ID"), { code: "ENOENT" });
      }
      return readFileSync(source, ...rest);
    };
    const pidNamespaceLink = ${JSON.stringify(pidNamespaceLink ?? null)};
    const readlinkSync = fs.readlinkSync;
    fs.readlinkSync = (source, ...rest) => pidNamespaceLink != null && source === "/proc/self/ns/pid" ? pidNamespaceLink : readlinkSync(source, ...rest);
    syncBuiltinESMExports();
    const { withSettingsFileLock } = await import(${JSON.stringify(new URL("../dist/web/src/server/settings-lock.js", import.meta.url).href)});
    const file = ${JSON.stringify(file)};
    await withSettingsFileLock(file, async () => {
      const recorded = JSON.parse(fs.readFileSync(${JSON.stringify(path.join(path.dirname(file), `.${path.basename(file)}.lock`))}, "utf8"));
      fs.writeFileSync(file, JSON.stringify(recorded));
    }, ${timeoutMs});
  `], { encoding: "utf8" });
}

async function assertKeptWithoutMachineId(file, record, pidNamespaceLink) {
  const lock = path.join(path.dirname(file), `.${path.basename(file)}.lock`);
  await writeFile(lock, record);

  const child = saveWithoutMachineId(file, 200, pidNamespaceLink);

  assert.notEqual(child.status, 0);
  assert.match(child.stderr, /delete the lock/);
  assert.equal(await readFile(lock, "utf8"), record);
}

test("#2354 a lock left by a container without a machine ID is kept in another PID namespace of this boot", { skip: noPidNamespace }, async (t) => {
  // Its process ID, gone here, may still be running there.
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  const saved = saveWithoutMachineId(file, 2_000);
  assert.equal(saved.status, 0, saved.stderr);
  const record = await readFile(file, "utf8");
  await rm(file);

  await assertKeptWithoutMachineId(file, record, "pid:[1]");
  await assert.rejects(stat(file), { code: "ENOENT" });
});

test("#2354 without machine IDs, a lock from another boot is kept", { skip: noPidNamespace }, async (t) => {
  // Another boot may be another computer's.
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");

  await assertKeptWithoutMachineId(file, identifiedLockRecord(exitedPid(), { pid_namespace: `${otherBoot}/pid:[1]` }));
  await assert.rejects(stat(file), { code: "ENOENT" });
});

test("#2354 without machine IDs, a lock left by a save that crashed in this PID namespace does not block saving", { skip: noPidNamespace }, async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  await writeFile(lock, identifiedLockRecord(exitedPid(), { pid_namespace: thisIdentity().pid_namespace }));

  const child = saveWithoutMachineId(file, 2_000);

  assert.equal(child.status, 0, child.stderr);
  const recorded = JSON.parse(await readFile(file, "utf8"));
  assert.deepEqual([recorded.machine_id, recorded.pid_namespace], [undefined, thisIdentity().pid_namespace]);
  await assert.rejects(stat(lock), { code: "ENOENT" });
});

test("#1230 a lock still being written is not taken from the save making it", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  await writeFile(path.join(bundleRoot, ".config.toml.lock"), "");

  await assert.rejects(withSettingsFileLock(file, () => writeFile(file, "overtaken\n"), 200), /Timed out waiting/);
  await assert.rejects(stat(file), { code: "ENOENT" });
});

test("typed setting defaults preserve numbers and booleans when bootstrap merges missing keys", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const control = {
    id: "settings", kind: "configEditor",
    configFile: { path: "{{bundleWorkspace}}/settings/typed.toml", bootstrap: { mode: "mergeMissing" } },
    settings: [
      { id: "enabled", key: "enabled", kind: "toggle", value: false },
      { id: "workers", key: "workers", kind: "text", value: 4 },
      { id: "ratio", key: "ratio", kind: "text", value: 0.5 },
      { id: "label", key: "label", kind: "text", value: "default" },
    ],
  };
  const saved = await saveConfig(control, undefined, {
    enabled: "false", workers: "8", ratio: "1.5", label: "false",
  }, bundleRoot);
  control.settings.push({ id: "added", key: "added", kind: "text", value: "new" });
  await bootstrapConfigFiles({ pages: [{ sections: [{ controls: [control] }] }] }, bundleRoot, { settings: saved.path });
  assert.deepEqual({ ...parseSavedToml(await readFile(saved.path, "utf8")) }, {
    added: "new", enabled: false, label: "false", ratio: 1.5, workers: 8,
  });

  await writeFile(saved.path, 'enabled = false\nworkers = 1_000\nratio = 1_0.5_0\nlabel = "1_000"\n');
  const loaded = await loadConfig(control, undefined, bundleRoot);
  assert.equal(loaded.values.workers, 1000);
  assert.equal(loaded.values.ratio, 10.5);
  assert.equal(loaded.values.label, "1_000");
  await bootstrapConfigFiles({ pages: [{ sections: [{ controls: [control] }] }] }, bundleRoot, { settings: saved.path });
  assert.deepEqual({ ...parseSavedToml(await readFile(saved.path, "utf8")) }, {
    added: "new", enabled: false, label: "1_000", ratio: 10.5, workers: 1000,
  });
  for (const literal of ["0x8", "0o10", "0b1000", "0x0_8", "0o1_0", "0b10_00"]) {
    await writeFile(saved.path, `enabled = false\nworkers = ${literal}\nratio = 1.5\nlabel = "${literal}"\n`);
    const based = await loadConfig(control, undefined, bundleRoot);
    assert.equal(based.values.workers, 8);
    assert.equal(based.values.label, literal);
    await bootstrapConfigFiles({ pages: [{ sections: [{ controls: [control] }] }] }, bundleRoot, { settings: saved.path });
    const published = parseSavedToml(await readFile(saved.path, "utf8"));
    assert.equal(published.workers, 8);
    assert.equal(published.label, literal);
  }
  await assert.rejects(saveConfig(control, undefined, { workers: "invalid" }, bundleRoot), /Invalid number value/);
});

test("invalid saved scalars warn and use defaults without blocking bundle load or repairing the file silently", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const control = {
    id: "settings", label: "Settings", kind: "configEditor",
    configFile: { path: "settings.toml", format: "toml" },
    settings: [
      { id: "atomic_outputs", key: "atomic_outputs", label: "Atomic", kind: "toggle", value: false },
      { id: "workers", key: "workers", label: "Workers", kind: "text", value: 4 },
      { id: "label", key: "label", label: "Label", kind: "text", value: "default" },
    ],
  };
  await writeFile(path.join(bundleRoot, "manifest.json"), JSON.stringify({
    id: "invalid-config", displayName: "Invalid config", summary: "Test saved values",
    pages: [{ id: "settings", title: "Settings", summary: "Test Settings", sections: [{ id: "settings", controls: [control] }] }],
  }));
  const invalidToml = 'atomic_outputs = 1\nworkers = "invalid"\nlabel = true\n';
  await writeFile(path.join(bundleRoot, "settings.toml"), invalidToml);
  const repoRoot = fileURLToPath(new URL("../..", import.meta.url));
  const bundle = await loadLocalizedBundle("en", repoRoot, bundleRoot, bundleRoot);
  assert.equal(bundle.configValues["settings.atomic_outputs"], false);
  assert.equal(bundle.configValues["settings.workers"], 4);
  assert.equal(bundle.configValues["settings.label"], "default");
  assert.match(bundle.configWarnings.join("\n"), /Invalid boolean.*atomic_outputs.*declared default/);
  assert.match(bundle.configWarnings.join("\n"), /Invalid number.*workers.*declared default/);
  assert.match(bundle.configWarnings.join("\n"), /Invalid string.*label.*declared default/);
  const loaded = await loadConfig(control, undefined, bundleRoot);
  assert.deepEqual(loaded.values, { atomic_outputs: false, workers: 4, label: "default" });
  assert.equal(loaded.warnings.length, 3);
  assert.equal(await readFile(loaded.path, "utf8"), invalidToml);
  await assert.rejects(saveConfig(control, undefined, { atomic_outputs: 1 }, bundleRoot), /Invalid boolean/);
  await writeFile(loaded.path, 'atomic_outputs = "true"\nworkers = "8"\nlabel = "label"\n');
  const quotedScalars = await loadConfig(control, undefined, bundleRoot);
  assert.deepEqual(quotedScalars.values, { atomic_outputs: false, workers: 4, label: "label" });
  assert.equal(quotedScalars.warnings.length, 2);
});

test("the GUI mode starts as Basic on a new install and restarts in the last mode chosen", async (t) => {
  const bundleRoot = await tempDirectory(t);

  assert.equal((await loadBundleState(bundleRoot)).uiMode, "basic");

  await saveBundleState({ uiMode: "advanced" }, bundleRoot);
  assert.equal((await loadBundleState(bundleRoot)).uiMode, "advanced");

  // Saving another setting keeps the mode.
  await saveBundleState({ selectedPageID: "vcf" }, bundleRoot);
  assert.equal((await loadBundleState(bundleRoot)).uiMode, "advanced");

  await saveBundleState({ uiMode: "basic" }, bundleRoot);
  assert.equal((await loadBundleState(bundleRoot)).uiMode, "basic");
});

test("Delete in the Jobs list takes the named runs out of the saved Run history", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const job = (id) => ({ id, title: id, kind: "success", startedAt: 1, finishedAt: 2, warningCount: 0 });
  await saveBundleState({ finishedJob: job("a") }, bundleRoot);
  await saveBundleState({ finishedJob: job("b") }, bundleRoot);
  await saveBundleState({ finishedJob: job("c") }, bundleRoot);

  await saveBundleState({ removedJobIDs: ["a", "c", "unknown"] }, bundleRoot);
  assert.deepEqual((await loadBundleState(bundleRoot)).jobHistory.map((saved) => saved.id), ["b"]);
});

test("an unknown GUI mode in state.json falls back to Basic", async (t) => {
  const bundleRoot = await tempDirectory(t);
  await writeFile(path.join(bundleRoot, "state.json"), '{"uiMode": "expert"}');

  assert.equal((await loadBundleState(bundleRoot)).uiMode, "basic");
});

test("the GUI mode is not written to the CLI settings file", async (t) => {
  const bundleRoot = await tempDirectory(t);
  await writeFile(path.join(bundleRoot, "config.toml"), 'threads = "4"\n');

  await saveBundleState({ uiMode: "advanced" }, bundleRoot);

  assert.equal(await readFile(path.join(bundleRoot, "config.toml"), "utf8"), 'threads = "4"\n');
});

test("PR #1490: initialCheckedOptions drops removed Microarray format IDs while preserving supported selections", async (t) => {
  const repoRoot = fileURLToPath(new URL("../..", import.meta.url));
  const wgseRoot = path.join(repoRoot, "examples", "WGSExtract");
  const bundleRoot = await tempDirectory(t);
  await cp(wgseRoot, bundleRoot, { recursive: true });
  await rm(path.join(bundleRoot, "state.json"), { force: true });
  await saveBundleState({
    checkedOptions: {
      microarray_formats: ["all", "myheritage_gsa_2025", "ancestry_v2_2021", "23andme_v5_2025", "23andme_v5"],
    },
  }, bundleRoot);

  const bundle = await loadLocalizedBundle("en", repoRoot, bundleRoot, wgseRoot);
  assert.deepEqual(bundle.checkedOptions.microarray_formats, ["all", "23andme_v5"]);

  // When every previously saved ID was removed, fall back to the control's defaults.
  const onlyRemoved = initialCheckedOptions(bundle.manifest, {}, {
    checkedOptions: {
      microarray_formats: ["myheritage_gsa_2025", "myheritage_gsa_2025_609424"],
    },
  });
  assert.deepEqual(onlyRemoved.microarray_formats, ["all", "23andme_v5", "23andme_v35"]);

  // An explicit empty saved selection stays empty.
  const explicitEmpty = initialCheckedOptions(bundle.manifest, {}, {
    checkedOptions: {
      microarray_formats: [],
    },
  });
  assert.deepEqual(explicitEmpty.microarray_formats, []);
});

test("controls with persist: false ignore stale values in state.json", async (t) => {
  const manifest = {
    pages: [{
      id: "datasets",
      sections: [
        {
          id: "scan",
          controls: [
            { id: "kept", kind: "text", label: "Kept", value: "default-kept" },
            { id: "scan_folder", kind: "path", label: "Results Folder", persist: false },
            { id: "transient_default", kind: "text", label: "Transient Default", value: "fallback", persist: false },
            { id: "shared_transient", kind: "text", label: "Shared", persist: false },
            { id: "multi_scan", kind: "path", label: "Multi", multiple: true, persist: false },
            { id: "transient_checks", kind: "checkboxGroup", label: "Checks", persist: false, options: [{ id: "a", title: "A", selected: true }, { id: "b", title: "B" }] },
          ],
        },
        {
          id: "mirror",
          controls: [
            // A duplicate control ID declared without persist: false still stays non-persisted.
            { id: "shared_transient", kind: "text", label: "Shared copy" },
            { id: "transient_checks", kind: "checkboxGroup", label: "Checks copy", options: [{ id: "a", title: "A", selected: true }, { id: "b", title: "B" }] },
          ],
        },
      ],
    }],
  };
  const state = {
    fieldValues: {
      kept: "saved-kept",
      scan_folder: "/Volumes/Missing/OldFolder/",
      transient_default: "stale-value",
      shared_transient: "stale-shared",
      multi_scan: "/missing/a\n/missing/b",
    },
    checkedOptions: {
      transient_checks: ["b"],
    },
  };
  assert.deepEqual(initialFieldValues(manifest, {}, state), {
    kept: "saved-kept",
    scan_folder: "",
    transient_default: "fallback",
    shared_transient: "",
    multi_scan: "",
  });
  assert.deepEqual(initialCheckedOptions(manifest, {}, state), {
    transient_checks: ["a"],
  });

  // Existing WGSExtract state.json files carrying a removed or renamed scan folder start clean.
  const repoRoot = fileURLToPath(new URL("../..", import.meta.url));
  const wgseRoot = path.join(repoRoot, "examples", "WGSExtract");
  const bundleRoot = await tempDirectory(t);
  await cp(wgseRoot, bundleRoot, { recursive: true });
  await rm(path.join(bundleRoot, "state.json"), { force: true });
  await saveBundleState({
    fieldValues: {
      mygenomes_scan_path: "/lab/results/missing-folder/",
      mygenomes_proposals_selected: "sample-a",
      mygenomes_proposals_removed: "22731",
    },
    autoFilledFieldIDs: ["mygenomes_scan_path", "bam_path"],
  }, bundleRoot);
  const bundle = await loadLocalizedBundle("en", repoRoot, bundleRoot, wgseRoot);
  assert.equal(bundle.fieldValues.mygenomes_scan_path, "");
  assert.equal(bundle.fieldValues.mygenomes_proposals_selected, "");
  assert.equal(bundle.fieldValues.mygenomes_proposals_removed, "");
  assert.deepEqual(bundle.bundleState.autoFilledFieldIDs, ["bam_path"]);
});

test("#2646 writeFileAtomically opens exclusively and calls handle.sync() before rename()", async (t) => {
  const directory = await tempDirectory(t);
  const target = path.join(directory, "config.toml");
  const atomicModuleURL = new URL("../dist/web/src/server/atomic-file.js", import.meta.url).href;
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import fs from "node:fs";
    import fsPromises from "node:fs/promises";
    import { syncBuiltinESMExports } from "node:module";
    const events = [];
    const realOpen = fsPromises.open;
    const realRename = fsPromises.rename;
    fsPromises.open = async (targetPath, flags, mode) => {
      const isTemp = String(targetPath).endsWith(".tmp");
      if (isTemp) {
        assert.equal(typeof flags, "number", "temp file must be opened with numeric flags");
        assert.ok((flags & fs.constants.O_EXCL) !== 0, "temp file must use O_EXCL");
        events.push("open-excl");
      }
      const handle = await realOpen(targetPath, flags, mode);
      if (isTemp) {
        const realSync = handle.sync.bind(handle);
        handle.sync = async () => {
          events.push("sync");
          return realSync();
        };
      }
      return handle;
    };
    fsPromises.rename = async (from, to) => {
      events.push("rename");
      return realRename(from, to);
    };
    syncBuiltinESMExports();
    const { writeFileAtomically } = await import(${JSON.stringify(atomicModuleURL)});
    await writeFileAtomically(${JSON.stringify(target)}, "keep_awake = true\\n", { mode: 0o600 });
    assert.deepEqual(events, ["open-excl", "sync", "rename"]);
  `], { encoding: "utf8" });

  assert.equal(child.status, 0, child.stderr);
  assert.equal(await readFile(target, "utf8"), "keep_awake = true\n");
  if (process.platform !== "win32") {
    assert.equal((await stat(target)).mode & 0o777, 0o600);
  }
});

test("#2646 withSettingsFileLock reclaims a previous-boot lock even when its PID is now held by a live process", { skip: noIdentity }, async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const liveProcess = spawn(process.execPath, ["-e", "setTimeout(() => {}, 30_000)"], { stdio: "ignore" });
  t.after(() => liveProcess.kill());
  await writeFile(lock, identifiedLockRecord(liveProcess.pid, { ...thisIdentity(), pid_namespace: `${otherBoot}/pid:[1]` }));

  await withSettingsFileLock(file, (target) => writeFile(target, "recovered\n"), 2_000);

  assert.equal(await readFile(file, "utf8"), "recovered\n");
  await assert.rejects(stat(lock), { code: "ENOENT" });
});

test("#2646 withSettingsFileLock detects same-boot PID reuse via proc_start_ticks and keeps matching live owners", { skip: noPidNamespace }, async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const liveProcess = spawn(process.execPath, ["-e", "setTimeout(() => {}, 30_000)"], { stdio: "ignore" });
  t.after(() => liveProcess.kill());

  const statText = readFileSync(`/proc/${liveProcess.pid}/stat`, "utf8");
  const liveTicks = Number(statText.slice(statText.lastIndexOf(")") + 1).trim().split(/\s+/)[19]);
  assert.ok(Number.isSafeInteger(liveTicks));

  // Stale proc_start_ticks on a live PID proves PID reuse -> recover lock cleanly.
  await writeFile(lock, identifiedLockRecord(liveProcess.pid, {
    ...thisIdentity(),
    proc_start_ticks: Math.max(0, liveTicks - 100),
  }));
  await withSettingsFileLock(file, async (target) => {
    const activeRecord = JSON.parse(await readFile(lock, "utf8"));
    assert.equal(typeof activeRecord.proc_start_ticks, "number");
    await writeFile(target, "reclaimed-reused-pid\n");
  }, 2_000);
  assert.equal(await readFile(file, "utf8"), "reclaimed-reused-pid\n");
  await assert.rejects(stat(lock), { code: "ENOENT" });

  // Matching proc_start_ticks on a live PID proves original owner is still alive -> keep lock.
  const liveRecord = identifiedLockRecord(liveProcess.pid, {
    ...thisIdentity(),
    proc_start_ticks: liveTicks,
  });
  await writeFile(lock, liveRecord);
  await assert.rejects(withSettingsFileLock(file, () => writeFile(file, "overtaken\n"), 150), /Timed out waiting/);
  assert.equal(await readFile(lock, "utf8"), liveRecord);
});

test("#2646 withSettingsFileLock write failure does not unlink a replacement holder's lock", async (t) => {
  const bundleRoot = await realpath(await tempDirectory(t));
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const lockModuleURL = new URL("../dist/web/src/server/settings-lock.js", import.meta.url).href;
  const replacement = JSON.stringify({ pid: process.pid, host: hostname(), token: "replacement-holder" });

  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import fsPromises from "node:fs/promises";
    import { syncBuiltinESMExports } from "node:module";
    const realOpen = fsPromises.open;
    fsPromises.open = async (targetPath, flags, mode) => {
      const handle = await realOpen(targetPath, flags, mode);
      if (String(targetPath) === ${JSON.stringify(lock)} && flags === "wx") {
        handle.writeFile = async () => {
          // Close the handle first so Windows permits the simulated unlink+swap.
          await handle.close();
          await fsPromises.unlink(${JSON.stringify(lock)});
          await fsPromises.writeFile(${JSON.stringify(lock)}, ${JSON.stringify(replacement)}, "utf8");
          throw Object.assign(new Error("disk full"), { code: "ENOSPC" });
        };
      }
      return handle;
    };
    syncBuiltinESMExports();
    const { withSettingsFileLock } = await import(${JSON.stringify(lockModuleURL)});
    await assert.rejects(
      withSettingsFileLock(${JSON.stringify(file)}, async () => {}, 200),
      /disk full/,
    );
  `], { encoding: "utf8" });

  assert.equal(child.status, 0, child.stderr);
  assert.equal(await readFile(lock, "utf8"), replacement);
});

test("#2646 writeFileAtomically does not remove pre-existing temp path when open(O_EXCL) fails with EEXIST", async (t) => {
  const directory = await tempDirectory(t);
  const target = path.join(directory, "config.toml");
  const atomicModuleURL = new URL("../dist/web/src/server/atomic-file.js", import.meta.url).href;
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import fsPromises from "node:fs/promises";
    import { syncBuiltinESMExports } from "node:module";
    const realOpen = fsPromises.open;
    let collidedPath;
    fsPromises.open = async (targetPath, flags, mode) => {
      if (String(targetPath).endsWith(".tmp")) {
        collidedPath = String(targetPath);
        await fsPromises.writeFile(collidedPath, "existing-owner-data", "utf8");
        throw Object.assign(new Error("file already exists"), { code: "EEXIST" });
      }
      return realOpen(targetPath, flags, mode);
    };
    syncBuiltinESMExports();
    const { writeFileAtomically } = await import(${JSON.stringify(atomicModuleURL)});
    await assert.rejects(
      writeFileAtomically(${JSON.stringify(target)}, "new-data\\n"),
      { code: "EEXIST" },
    );
    assert.ok(collidedPath, "expected temp path collision");
    assert.equal(await fsPromises.readFile(collidedPath, "utf8"), "existing-owner-data");
  `], { encoding: "utf8" });

  assert.equal(child.status, 0, child.stderr);
});

test("#2646 withSettingsFileLock two concurrent waiters with stale lock and stale guard fail closed without overlap", async (t) => {
  const bundleRoot = await realpath(await tempDirectory(t));
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const guard = `${lock}.reclaim`;
  const lockModuleURL = new URL("../dist/web/src/server/settings-lock.js", import.meta.url).href;
  const deadPid = exitedPid();
  const staleLockRecord = identifiedLockRecord(deadPid, { ...(thisIdentity() ?? {}), token: "stale-lock" });
  const staleGuardRecord = identifiedLockRecord(deadPid, { ...(thisIdentity() ?? {}), token: "stale-guard" });
  await writeFile(lock, staleLockRecord);
  await writeFile(guard, staleGuardRecord);

  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import fsPromises from "node:fs/promises";
    import { syncBuiltinESMExports } from "node:module";
    const realOpen = fsPromises.open;
    let atBarrier = 0;
    let releaseBarrier;
    const barrier = new Promise((resolve) => { releaseBarrier = resolve; });
    fsPromises.open = async (targetPath, flags, mode) => {
      if (String(targetPath) === ${JSON.stringify(guard)} && flags === "wx") {
        atBarrier += 1;
        if (atBarrier === 2) releaseBarrier();
        await barrier;
      }
      return realOpen(targetPath, flags, mode);
    };
    syncBuiltinESMExports();
    const { withSettingsFileLock } = await import(${JSON.stringify(lockModuleURL)});
    let entered = 0;
    const results = await Promise.allSettled([
      withSettingsFileLock(${JSON.stringify(file)}, async () => { entered += 1; }, 1_000),
      withSettingsFileLock(${JSON.stringify(file)}, async () => { entered += 1; }, 1_000),
    ]);
    assert.equal(atBarrier, 2, "both waiters must synchronize at the reclaim guard barrier");
    assert.equal(entered, 0, "neither waiter may enter when the reclaim guard is abandoned");
    for (const outcome of results) {
      assert.equal(outcome.status, "rejected");
      assert.match(String(outcome.reason?.message ?? outcome.reason), /Abandoned lock reclaim guard/);
    }
  `], { encoding: "utf8" });

  assert.equal(child.status, 0, child.stderr);
  assert.equal(await readFile(lock, "utf8"), staleLockRecord);
  assert.equal(await readFile(guard, "utf8"), staleGuardRecord);
});

test("#2646 withSettingsFileLock preserves lock when Linux /proc/<pid>/stat is ENOENT (hidepid=2) and kill(0) yields EPERM", { skip: noPidNamespace }, async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const lockModuleURL = new URL("../dist/web/src/server/settings-lock.js", import.meta.url).href;
  const hiddenPid = 424242;
  const hiddenRecord = identifiedLockRecord(hiddenPid, {
    ...(thisIdentity() ?? {}),
    proc_start_ticks: 123456,
    token: "other-user-live",
  });
  await writeFile(lock, hiddenRecord);

  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import fs from "node:fs";
    import { syncBuiltinESMExports } from "node:module";
    const realReadFileSync = fs.readFileSync;
    const realKill = process.kill.bind(process);
    let killCode = "EPERM";
    fs.readFileSync = (targetPath, ...rest) => {
      if (String(targetPath) === "/proc/${hiddenPid}/stat") {
        throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
      }
      return realReadFileSync(targetPath, ...rest);
    };
    process.kill = (pid, sig) => {
      if (pid === ${hiddenPid} && sig === 0) {
        throw Object.assign(new Error(killCode), { code: killCode });
      }
      return realKill(pid, sig);
    };
    syncBuiltinESMExports();
    const { withSettingsFileLock } = await import(${JSON.stringify(lockModuleURL)});

    // Missing /proc/<pid>/stat + EPERM from kill(pid, 0) proves another user's live PID -> keep lock!
    await assert.rejects(
      withSettingsFileLock(${JSON.stringify(file)}, async () => { assert.fail("overtook live hidden PID"); }, 150),
      /Timed out waiting/,
    );
    assert.equal(fs.readFileSync(${JSON.stringify(lock)}, "utf8"), ${JSON.stringify(hiddenRecord)});

    // Only ESRCH proves the PID is absent -> reclaim cleanly.
    killCode = "ESRCH";
    let reclaimed = false;
    await withSettingsFileLock(${JSON.stringify(file)}, async () => { reclaimed = true; }, 1_000);
    assert.equal(reclaimed, true);
  `], { encoding: "utf8" });

  assert.equal(child.status, 0, child.stderr);
});

test("#2646 withSettingsFileLock Windows process creation identity detects reused live PIDs and preserves matching live owners", async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const lockModuleURL = new URL("../dist/web/src/server/settings-lock.js", import.meta.url).href;
  const livePeerPid = process.ppid > 0 && process.ppid !== process.pid ? process.ppid : 1;
  // Exceeds Number.MAX_SAFE_INTEGER (9007199254740991) to verify exact 64-bit FILETIME string handling.
  const ownFiletime = "134150123456789012";
  const peerFiletime = "134150123456789099";
  const stalePeerFiletime = "134150123456789001";

  const child = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import childProcess from "node:child_process";
    import fsPromises from "node:fs/promises";
    import { hostname } from "node:os";
    import { syncBuiltinESMExports } from "node:module";

    Object.defineProperty(process, "platform", { value: "win32" });
    const realKill = process.kill.bind(process);
    process.kill = (pid, sig) => {
      if (pid === ${livePeerPid} && sig === 0) return true;
      return realKill(pid, sig);
    };
    let peerCreationOutput = ${JSON.stringify(peerFiletime)};
    childProcess.execFileSync = (_cmd, args) => {
      const script = String(args.at(-1) ?? "");
      if (script.includes("GetProcessById(" + process.pid + ")")) {
        return ${JSON.stringify(ownFiletime)} + "\\r\\n";
      }
      if (script.includes("GetProcessById(${livePeerPid})")) {
        if (peerCreationOutput === null) throw new Error("AccessDenied");
        return peerCreationOutput + "\\r\\n";
      }
      throw new Error("unexpected pid query: " + script);
    };
    syncBuiltinESMExports();
    const { withSettingsFileLock } = await import(${JSON.stringify(lockModuleURL)});

    // 1. Node writer publishes exact 64-bit win_proc_creation_time shared with Python.
    let recorded;
    await withSettingsFileLock(${JSON.stringify(file)}, async () => {
      recorded = JSON.parse(await fsPromises.readFile(${JSON.stringify(lock)}, "utf8"));
    }, 1_000);
    assert.equal(recorded.win_proc_creation_time, ${JSON.stringify(ownFiletime)});

    // 2. Python-written record for a live PID with matching win_proc_creation_time is preserved.
    const matchingRecord = JSON.stringify({
      pid: ${livePeerPid},
      host: hostname(),
      token: "py-live",
      win_proc_creation_time: ${JSON.stringify(peerFiletime)},
    });
    await fsPromises.writeFile(${JSON.stringify(lock)}, matchingRecord, "utf8");
    await assert.rejects(
      withSettingsFileLock(${JSON.stringify(file)}, async () => { assert.fail("overtook matching Windows owner"); }, 150),
      /Timed out waiting/,
    );
    assert.equal(await fsPromises.readFile(${JSON.stringify(lock)}, "utf8"), matchingRecord);

    // 3. Python-written record for a reused live PID (mismatched win_proc_creation_time) is reclaimed.
    const reusedRecord = JSON.stringify({
      pid: ${livePeerPid},
      host: hostname(),
      token: "py-reused",
      win_proc_creation_time: ${JSON.stringify(stalePeerFiletime)},
    });
    await fsPromises.writeFile(${JSON.stringify(lock)}, reusedRecord, "utf8");
    let reclaimed = false;
    await withSettingsFileLock(${JSON.stringify(file)}, async () => { reclaimed = true; }, 1_000);
    assert.equal(reclaimed, true);

    // 4. Legacy Python record with Unix float 'created' also detects Windows PID reuse.
    const peerUnixSeconds = Number(BigInt(${JSON.stringify(peerFiletime)}) - 116_444_736_000_000_000n) / 1e7;
    await fsPromises.writeFile(${JSON.stringify(lock)}, JSON.stringify({
      pid: ${livePeerPid},
      host: hostname(),
      token: "py-legacy-reused",
      created: peerUnixSeconds - 100,
    }), "utf8");
    let legacyReclaimed = false;
    await withSettingsFileLock(${JSON.stringify(file)}, async () => { legacyReclaimed = true; }, 1_000);
    assert.equal(legacyReclaimed, true);
  `], { encoding: "utf8" });

  assert.equal(child.status, 0, child.stderr);
});

test("#2646 Windows real unmocked lock round-trip detects reused live PID and keeps matching live owner", { skip: process.platform !== "win32" }, async (t) => {
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  const lock = path.join(bundleRoot, ".config.toml.lock");
  const liveProcess = spawn(process.execPath, ["-e", "setTimeout(() => {}, 30_000)"], { stdio: "ignore" });
  t.after(() => liveProcess.kill());

  let nodeRecord;
  await withSettingsFileLock(file, async () => {
    nodeRecord = JSON.parse(await readFile(lock, "utf8"));
  }, 5_000);
  assert.match(String(nodeRecord.win_proc_creation_time), /^\d+$/);

  // Stale win_proc_creation_time on a live Windows PID proves reuse -> reclaimed.
  await writeFile(lock, JSON.stringify({
    pid: liveProcess.pid,
    host: hostname(),
    token: "win-reused",
    win_proc_creation_time: "130000000000000000",
  }));
  await withSettingsFileLock(file, (target) => writeFile(target, "win-recovered\n"), 5_000);
  assert.equal(await readFile(file, "utf8"), "win-recovered\n");
});

test("#2650 Desktop config TOML reads legacy CLI aliases and clears them when saving canonical keys", async (t) => {
  const { parseConfigToml } = await import("../dist/web/src/server/config-toml.js");
  const bundleRoot = await tempDirectory(t);
  const file = path.join(bundleRoot, "config.toml");
  await writeFile(
    file,
    'outdir = "/legacy/out"\nreflib = "/legacy/ref"\ngenomes = "/legacy/mygenomes"\nthreads = 6\ncustom_unknown = "keep"\n',
  );

  const parsed = parseConfigToml(await readFile(file, "utf8"));
  assert.equal(parsed.output_directory, "/legacy/out");
  assert.equal(parsed.reference_library, "/legacy/ref");
  assert.equal(parsed.mygenomes_library, "/legacy/mygenomes");
  assert.equal(parsed.cpu_threads, 6);

  const control = {
    id: "settings",
    kind: "configEditor",
    configFile: { path: "{{bundleWorkspace}}/config.toml", format: "toml" },
    settings: [
      { id: "output", key: "output_directory", kind: "path" },
      { id: "reference", key: "reference_library", kind: "path" },
      { id: "mygenomes", key: "mygenomes_library", kind: "path" },
    ],
  };

  await saveConfig(control, undefined, { output_directory: "/new/out", mygenomes_library: "/new/mygenomes" }, bundleRoot);

  const saved = parseSavedToml(await readFile(file, "utf8"));
  assert.equal(saved.output_directory, "/new/out");
  assert.equal(saved.outdir, undefined);
  assert.equal(saved.mygenomes_library, "/new/mygenomes");
  assert.equal(saved.genomes, undefined);
  assert.equal(saved.reflib, "/legacy/ref");
  assert.equal(saved.reference_library, undefined);
  assert.equal(saved.custom_unknown, "keep");
});

test("#2650 unrelated Desktop saves preserve legacy alias-only files without synthesizing canonical keys", async (t) => {
  const { canonicalAllowedFolder, changeAllowedRoots } = await import("../dist/web/src/server/next-allowed-roots.js");
  const { writeRemoteAccessConfig } = await import("../dist/web/src/server/remote-access-config.js");
  const { relocateSettingsFile } = await import("../dist/web/src/server/settings-relocation.js");

  const bundleRoot = await tempDirectory(t);
  const folder = path.join(bundleRoot, "allowed-folder");
  await mkdir(folder, { recursive: true });
  const canonicalFolder = await canonicalAllowedFolder(folder);

  // 1. Allowed roots save must not synthesize cpu_threads from threads = 6.
  const rootsConfig = path.join(bundleRoot, "roots-config.toml");
  await writeFile(rootsConfig, "threads = 6\n");
  const updatedRoots = await changeAllowedRoots(rootsConfig, [], "add", folder, canonicalFolder, async () => {});
  assert.equal(updatedRoots.changed, true);
  const savedRoots = parseSavedToml(await readFile(rootsConfig, "utf8"));
  assert.equal(savedRoots.threads, 6);
  assert.equal(savedRoots.cpu_threads, undefined);
  assert.deepEqual(savedRoots.server_allowed_paths, [canonicalFolder]);

  // 2. Remote-access save must not synthesize cpu_threads from threads = 6.
  const remoteConfig = path.join(bundleRoot, "remote-config.toml");
  await writeFile(remoteConfig, "threads = 6\n");
  await writeRemoteAccessConfig(remoteConfig, { enabled: false });
  const savedRemote = parseSavedToml(await readFile(remoteConfig, "utf8"));
  assert.equal(savedRemote.threads, 6);
  assert.equal(savedRemote.cpu_threads, undefined);
  assert.deepEqual(savedRemote.remote_access, { enabled: false });

  // 3. Bootstrap mergeMissing must keep threads = 6 unshadowed while adding unrelated missing defaults.
  const bootstrapConfig = path.join(bundleRoot, "bootstrap-config.toml");
  await writeFile(bootstrapConfig, "threads = 6\n");
  const manifest = {
    schemaVersion: "1",
    bundle: { id: "alias-bootstrap", name: "Alias Bootstrap", version: "1.0.0" },
    pages: [{
      id: "settings-page",
      title: "Settings",
      sections: [{
        controls: [{
          id: "settings",
          kind: "configEditor",
          configFile: { path: "{{bundleWorkspace}}/bootstrap-config.toml", format: "toml", bootstrap: { mode: "mergeMissing" } },
          settings: [
            { id: "threads", key: "cpu_threads", kind: "text", value: "2" },
            { id: "log_dir", key: "log_directory", kind: "path", value: "/default/logs" },
          ],
        }],
      }],
    }],
  };
  await bootstrapConfigFiles(manifest, bundleRoot, {});
  const savedBootstrap = parseSavedToml(await readFile(bootstrapConfig, "utf8"));
  assert.equal(savedBootstrap.threads, 6);
  assert.equal(savedBootstrap.cpu_threads, undefined);
  assert.equal(savedBootstrap.log_directory, "/default/logs");

  // 4. Settings relocation must rewrite alias values in place without synthesizing canonical keys.
  const relocateConfig = path.join(bundleRoot, "relocate-config.toml");
  await writeFile(relocateConfig, 'threads = 6\noutdir = "/old/ws/out"\n');
  const rewritten = [];
  await relocateSettingsFile(relocateConfig, "/old/ws", "/new/ws", rewritten);
  const savedRelocate = parseSavedToml(await readFile(relocateConfig, "utf8"));
  assert.equal(savedRelocate.threads, 6);
  assert.equal(savedRelocate.cpu_threads, undefined);
  assert.equal(savedRelocate.outdir, "/new/ws/out");
  assert.equal(savedRelocate.output_directory, undefined);
});
