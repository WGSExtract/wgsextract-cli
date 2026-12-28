import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { ensureWgsextractd } from "../scripts/wgsextractd-bin.mjs";
import { findExecutableOnPath } from "./support/path-lookup.mjs";

const script = fileURLToPath(new URL("../../examples/WGSExtract/scripts/windows/uninstall-wgsextract.ps1", import.meta.url));
const layoutScript = fileURLToPath(new URL("../../../scripts/windows_install_layout.ps1", import.meta.url));
const shell = findExecutableOnPath(process.platform === "win32" ? "powershell.exe" : "pwsh", { directExec: true });

function fixture(t) {
  const root = mkdtempSync(path.join(realpathSync.native(tmpdir()), "uninstall-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const runtime = path.join(root, "runtime", "wgsextract-cli");
  mkdirSync(runtime, { recursive: true });
  const manifest = path.join(runtime, "install-manifest.json");
  const local = path.join(root, "Local");
  const pixi = path.join(root, ".pixi");
  const msys = path.join(local, "msys64");
  const identity = path.join(runtime, ".wgsextract-install-id");
  writeFileSync(identity, randomUUID().replaceAll("-", ""));
  function run(command, env) {
    const result = spawnSync(shell, [
      "-NoProfile", "-NonInteractive", "-Command", `function Get-CimInstance {} ; ${command}`,
    ], {
      encoding: "utf8",
      env: {
        ...process.env, UNINSTALL_SCRIPT: script, TEST_MANIFEST: manifest,
        LOCALAPPDATA: local, APPDATA: path.join(root, "Roaming"), USERPROFILE: root, PIXI_HOME: pixi, WGSEXTRACT_PIXI_BASE_DIR: "",
        WGSEXTRACT_MSYS2_ROOT: msys, WGSEXTRACT_GUI_APP_DATA: "", WGSEXTRACT_GUI_BUNDLE_WORKSPACE: root, ...env,
      },
      timeout: 30000,
    });
    assert.ifError(result.error);
    return result;
  }
  function uninstall(items, env = {}, command = "& $env:UNINSTALL_SCRIPT; exit $LASTEXITCODE") {
    const installId = existsSync(identity) ? readFileSync(identity, "utf8") : undefined;
    writeFileSync(manifest, JSON.stringify({ installId, items }));
    return run(command, env);
  }
  function setup(command, env = {}) {
    const result = run(`
      $ErrorActionPreference = "Stop"
      . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "install-ownership.ps1")
      $id = Get-SetupInstallId (Split-Path $env:TEST_MANIFEST)
      ${command}
    `, env);
    assert.equal(result.status, 0, result.stderr);
    return result.stdout.trim();
  }
  return { root, runtime, identity, manifest, local, pixi, msys, uninstall, setup, run };
}

test("#3144: Setup retries the user folder ACL only for its own directory", { skip: !shell }, (t) => {
  const { setup } = fixture(t);
  const output = setup(`
    . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "wgsextract-msys2.ps1")
    function Get-WGSExtractUserFolder { Join-Path $env:USERPROFILE "S-1-5-21-42" }
    function Get-WGSExtractUserSid { "S-1-5-21-42" }
    function icacls.exe {
      $script:attempts++
      $global:LASTEXITCODE = 0
    }
    $script:attempts = 0
    # A failed icacls leaves the directory and ownership marker behind.
    New-SetupDirectory (Get-WGSExtractUserFolder) $id | Out-Null
    New-WGSExtractUserFolder ("a" * 32) | Out-Null
    if ($script:attempts) { throw "Changed an unrelated install" }
    if (New-WGSExtractUserFolder $id) { throw "Already existed" }
    $script:attempts
  `);
  assert.equal(output, "1");
});

test("an existing Documents folder used as the Pixi base is not owned by Setup", { skip: !shell }, (t) => {
  const { root, manifest, uninstall } = fixture(t);
  const documents = path.join(root, "Documents");
  mkdirSync(documents);
  const data = path.join(documents, "personal.txt");
  writeFileSync(data, "personal");
  const result = uninstall([{ type: "directory", path: documents }], { WGSEXTRACT_PIXI_BASE_DIR: documents });
  assert.ok(existsSync(data), "deleted personal files from the configured Pixi base");
  assert.equal(result.status, 10, result.stdout);
  assert.match(result.stdout.replace(/[\r\n]/g, ""), /Kept .*Documents/i);
  assert.ok(existsSync(manifest));
});

test("PIXI_HOME does not transfer another product's folder to Setup", { skip: !shell }, (t) => {
  const { root, uninstall } = fixture(t);
  const product = path.join(root, "OtherProduct");
  mkdirSync(product);
  writeFileSync(path.join(product, "program.txt"), "other product");
  const result = uninstall([{ type: "directory", path: product }], { PIXI_HOME: product });
  assert.ok(existsSync(path.join(product, "program.txt")), "deleted another product's folder");
  assert.equal(result.status, 10, result.stdout);
});

test("a recorded existing .pixi home is not proof of ownership", { skip: !shell }, (t) => {
  const { pixi, uninstall } = fixture(t);
  mkdirSync(pixi);
  writeFileSync(path.join(pixi, "config.toml"), "user settings");
  const result = uninstall([{ type: "directory", path: pixi, ownedBy: "install_windows.bat" }]);
  assert.ok(existsSync(path.join(pixi, "config.toml")), "deleted the existing .pixi home");
  assert.equal(result.status, 10, result.stdout);
});

test("legacy removal recognizes only the default WGSExtractPixi locations", { skip: !shell }, (t) => {
  const { local, identity, runtime, uninstall } = fixture(t);
  rmSync(identity);
  const base = path.join(local, "WGSExtractPixi");
  const dirs = ["cache", "envs"].map((name) => path.join(base, name));
  for (const dir of dirs) mkdirSync(dir, { recursive: true });
  const result = uninstall([...dirs, base].map((dir) => ({ type: "directory", path: dir })));
  assert.equal(result.status, 0, result.stdout);
  for (const dir of [...dirs, base, runtime]) assert.ok(!existsSync(dir));
  for (const name of ["cache", "envs", "WGSExtractPixi"]) {
    assert.match(result.stdout.replace(/[\r\n]/g, ""), new RegExp(`Removed directory: .*${name}`));
  }
});

test("legacy custom folders and a shared .pixi are kept on a partial removal", { skip: !shell }, (t) => {
  const { root, runtime, identity, manifest, pixi, uninstall } = fixture(t);
  rmSync(identity);
  const custom = path.join(root, "Documents");
  const ordinary = path.join(runtime, "bin", "wgsextract.cmd");
  mkdirSync(path.dirname(ordinary));
  writeFileSync(ordinary, "app");
  for (const dir of [custom, pixi]) mkdirSync(dir);
  const result = uninstall([custom, pixi].map((dir) => ({ type: "directory", path: dir })), { WGSEXTRACT_PIXI_BASE_DIR: custom });
  assert.equal(result.status, 10, result.stdout);
  assert.ok(existsSync(custom) && existsSync(pixi));
  assert.ok(existsSync(manifest));
  assert.ok(!existsSync(ordinary), "ordinary runtime files should still be removed");
});

test("mixed WGSExtractPixi keeps personal files beside and inside the cache", { skip: !shell }, (t) => {
  const { identity, local, uninstall } = fixture(t);
  rmSync(identity);
  const base = path.join(local, "WGSExtractPixi");
  const cache = path.join(base, "cache");
  const repodata = path.join(cache, "repodata");
  mkdirSync(repodata, { recursive: true });
  writeFileSync(path.join(repodata, "index.json"), "generated index");
  const personal = [path.join(base, "notes.txt"), path.join(cache, "personal.txt")];
  for (const file of personal) writeFileSync(file, "keep");
  const result = uninstall([{ type: "directory", path: base }]);
  for (const file of personal) {
    assert.ok(existsSync(file), `deleted personal file: ${file}`);
    assert.equal(readFileSync(file, "utf8"), "keep");
    assert.ok(result.stdout.replace(/[\r\n]/g, "").includes(file));
  }
  assert.equal(result.status, 10, result.stdout);
  assert.ok(!existsSync(repodata));
});

test("legacy cache removes indexed package files but keeps unrecorded files under pkgs", { skip: !shell }, (t) => {
  const { identity, local, uninstall } = fixture(t);
  rmSync(identity);
  const base = path.join(local, "WGSExtractPixi");
  const pkgs = path.join(base, "cache", "pkgs");
  const pkg = path.join(pkgs, "demo-1.0-win_0");
  mkdirSync(path.join(pkg, "info"), { recursive: true });
  writeFileSync(path.join(pkg, "info", "index.json"), JSON.stringify({ name: "demo", version: "1.0", build: "win_0" }));
  writeFileSync(path.join(pkg, "info", "paths.json"), JSON.stringify({ paths: [{ _path: "tool.exe" }] }));
  writeFileSync(path.join(pkg, "tool.exe"), "package");
  for (const dir of [pkgs, pkg]) writeFileSync(path.join(dir, "notes.txt"), "personal");
  const result = uninstall([{ type: "directory", path: base }]);
  for (const dir of [pkgs, pkg]) {
    assert.ok(existsSync(path.join(dir, "notes.txt")), `deleted personal data under ${dir}`);
  }
  assert.ok(!existsSync(path.join(pkg, "tool.exe")));
  assert.equal(result.status, 10, result.stdout);
});

test("legacy environment removal keeps files missing from Conda records", { skip: !shell }, (t) => {
  const { runtime, identity, local, uninstall } = fixture(t);
  rmSync(identity);
  const base = path.join(local, "WGSExtractPixi");
  const env = path.join(base, "envs", "project", "envs", "default");
  const metadata = path.join(env, "conda-meta");
  mkdirSync(metadata, { recursive: true });
  mkdirSync(path.join(env, "bin"));
  writeFileSync(path.join(metadata, "pixi"), JSON.stringify({ manifest_path: path.join(runtime, "app", "pixi.toml") }));
  writeFileSync(path.join(metadata, "tool-1.0-win_0.json"), JSON.stringify({ name: "tool", version: "1.0", build: "win_0", files: ["bin/tool.exe"] }));
  writeFileSync(path.join(env, "bin", "tool.exe"), "package");
  writeFileSync(path.join(env, "bin", "personal.txt"), "personal");
  const result = uninstall([{ type: "directory", path: base }]);
  assert.ok(existsSync(path.join(env, "bin", "personal.txt")), "deleted an unrecorded file in a recognized environment");
  assert.ok(!existsSync(path.join(env, "bin", "tool.exe")));
  assert.equal(result.status, 10, result.stdout);
});

function installedPython(t) {
  const { local, runtime, identity, uninstall } = fixture(t);
  rmSync(identity);
  const base = path.join(local, "WGSExtractPixi");
  const env = path.join(base, "envs", "project", "envs", "default");
  const meta = path.join(env, "conda-meta");
  const pkg = path.join(env, "Lib", "site-packages", "demo");
  mkdirSync(meta, { recursive: true });
  mkdirSync(pkg, { recursive: true });
  writeFileSync(path.join(meta, "pixi"), JSON.stringify({ manifest_path: path.join(runtime, "app", "pixi.toml") }));
  writeFileSync(path.join(meta, "demo-1-win_0.json"), JSON.stringify({
    name: "demo", version: "1", build: "win_0", files: ["Lib/site-packages/demo/lib.py", "zz-locked.dll"],
  }));
  writeFileSync(path.join(pkg, "lib.py"), "pass");
  const locked = path.join(env, "zz-locked.dll");
  writeFileSync(locked, "installed");
  const items = [{ type: "directory", path: base }];
  return { base, meta, pkg, locked, items, uninstall };
}

test("locked package files leave the environment recognizable on retry", { skip: process.platform !== "win32" || !shell }, (t) => {
  const { base, meta, locked, items, uninstall } = installedPython(t);
  const first = uninstall(items, { LOCKED_PACKAGE_FILE: locked }, `
    $ErrorActionPreference = "Stop"
    function Start-Sleep {}
    $handle = [IO.File]::Open($env:LOCKED_PACKAGE_FILE, "Open", "Read", "None")
    try { & $env:UNINSTALL_SCRIPT } finally { $handle.Dispose() }
    exit $LASTEXITCODE
  `);
  assert.equal(first.status, 10, first.stderr);
  assert.ok(existsSync(locked));
  assert.ok(existsSync(path.join(meta, "pixi")), "lost the Pixi recognition record before removing a locked DLL");
  assert.ok(existsSync(path.join(meta, "demo-1-win_0.json")), "lost the DLL's package record");
  const retry = uninstall(items);
  assert.equal(retry.status, 0, retry.stdout + retry.stderr);
  assert.ok(!existsSync(base));
});

test("a reader sharing deletion does not strand a detached Pixi project", { skip: process.platform !== "win32" || !shell }, (t) => {
  const { base, locked, items, uninstall } = installedPython(t);
  const result = uninstall(items, { PACKAGE_FILE: locked }, `
    $ErrorActionPreference = "Stop"
    function Start-Sleep {}
    $reader = [IO.File]::Open($env:PACKAGE_FILE, "Open", "Read", "ReadWrite, Delete")
    try { & $env:UNINSTALL_SCRIPT } finally { $reader.Dispose() }
    exit $LASTEXITCODE
  `);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(base), "a project without its ownership record cannot be retried");
});

test("bytecode created after Setup in a recognized Python package is disposable", { skip: !shell }, (t) => {
  const { base, pkg, items, uninstall } = installedPython(t);
  mkdirSync(path.join(pkg, "__pycache__"));
  writeFileSync(path.join(pkg, "__pycache__", "lib.cpython-313.pyc"), "cached");
  writeFileSync(path.join(pkg, "lib.pyc"), "cached");
  const result = uninstall(items);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(base));
});

test("interrupted CPython bytecode writes are distinguished from personal files", { skip: !shell }, (t) => {
  const { pkg, items, uninstall } = installedPython(t);
  const cache = path.join(pkg, "__pycache__");
  mkdirSync(cache);
  const pending = path.join(cache, "lib.cpython-313.pyc.1514887820464");
  const personal = path.join(cache, "notes.cpython-313.pyc.1514887820465");
  writeFileSync(pending, Buffer.from([0xf3, 0x0d, 0x0d, 0x0a, ...new Uint8Array(12)]));
  writeFileSync(personal, "not bytecode");
  const result = uninstall(items);
  assert.equal(result.status, 10, result.stdout + result.stderr);
  assert.equal(readFileSync(personal, "utf8"), "not bytecode");
  assert.ok(!existsSync(pending), result.stdout);
});

test("bytecode cleanup leaves personal files and unrelated Python trees intact", { skip: !shell }, (t) => {
  const { base, pkg, items, uninstall } = installedPython(t);
  const cache = path.join(pkg, "__pycache__");
  mkdirSync(cache);
  writeFileSync(path.join(cache, "lib.cpython-313.pyc"), "cached");
  writeFileSync(path.join(cache, "notes.txt"), "personal");
  writeFileSync(path.join(base, "mine.pyc"), "personal");
  const result = uninstall(items);
  assert.equal(result.status, 10, result.stdout);
  assert.ok(!existsSync(path.join(cache, "lib.cpython-313.pyc")));
  assert.ok(existsSync(path.join(cache, "notes.txt")));
  assert.ok(existsSync(path.join(base, "mine.pyc")));
});

test("inventory failure warns and continues Setup without replacing an existing record", { skip: !shell }, (t) => {
  const { runtime, setup } = fixture(t);
  const index = path.join(runtime, ".wgsextract-installed-files");
  writeFileSync(index, "existing record");
  const output = setup('Write-SetupFileInventory (Split-Path $env:TEST_MANIFEST) $id; "Setup continued"');
  assert.match(output, /Could not record installed files/);
  assert.match(output, /Setup continued/);
  assert.equal(readFileSync(index, "utf8"), "existing record");
});

test("mid-scan inventory failure leaves no partial record or temporary file", { skip: !shell }, (t) => {
  const { runtime, setup } = fixture(t);
  const before = readdirSync(runtime);
  const output = setup(`
    function Write-SetupInventoryEntries($Root, $Writer, $Temporary) {
      $Writer.WriteLine("one file")
      throw [IO.PathTooLongException]::new("test path too long")
    }
    Write-SetupFileInventory (Split-Path $env:TEST_MANIFEST) $id
    "Setup continued"
  `);
  assert.match(output, /Could not record installed files/);
  assert.match(output, /Setup continued/);
  assert.deepEqual(readdirSync(runtime), before);
});

test("a large cache with a long path produces a complete inventory or a nonfatal warning", { skip: !shell }, (t) => {
  const { runtime, setup } = fixture(t);
  const deep = path.join(runtime, ...Array.from({ length: 6 }, () => "x".repeat(55)));
  mkdirSync(deep, { recursive: true });
  for (let i = 0; i < 512; ++i) writeFileSync(path.join(runtime, `record-${i}`), "");
  writeFileSync(path.join(deep, "deepest.txt"), "");
  const output = setup('Write-SetupFileInventory (Split-Path $env:TEST_MANIFEST) $id; "Setup continued"');
  assert.match(output, /Setup continued/);
  const index = path.join(runtime, ".wgsextract-installed-files");
  if (existsSync(index)) {
    const files = readFileSync(index, "utf8").split(/\r?\n/);
    assert.equal(files.filter((name) => name.startsWith("record-")).length, 512);
    assert.ok(files.includes(path.relative(runtime, path.join(deep, "deepest.txt"))));
  } else {
    assert.match(output, /Could not record installed files/);
  }
});

test("an inventory made through an 8.3 folder name lists complete relative paths", { skip: process.platform !== "win32" || !shell }, (t) => {
  const { root, setup } = fixture(t);
  const folder = path.join(root, "Inventory With Spaces");
  mkdirSync(folder);
  writeFileSync(path.join(folder, "tool.exe"), "installed");
  const short = setup(`
    $short = (New-Object -ComObject Scripting.FileSystemObject).GetFolder($env:INVENTORY_FOLDER).ShortPath
    Write-SetupFileInventory $short $id
    $short
  `, { INVENTORY_FOLDER: folder });
  if (short.toLowerCase() === folder.toLowerCase()) return t.skip("the volume has no 8.3 names");
  const files = readFileSync(path.join(folder, ".wgsextract-installed-files"), "utf8").trimEnd().split(/\r?\n/);
  assert.deepEqual(files.slice(1), [".wgsextract-installed-files", "tool.exe"]);
});

test("legacy app folder recognition does not authorize personal files", { skip: !shell }, (t) => {
  const { runtime, identity, uninstall } = fixture(t);
  rmSync(identity);
  const app = path.join(runtime, "app");
  mkdirSync(app);
  for (const file of ["install_windows.bat", "pixi.toml", "wgsextract.cmd", "personal.txt"]) writeFileSync(path.join(app, file), file);
  const result = uninstall([]);
  assert.ok(existsSync(path.join(app, "personal.txt")), "deleted personal data in app");
  assert.ok(!existsSync(path.join(app, "wgsextract.cmd")));
  assert.equal(result.status, 10, result.stdout);
});

function checkedApp(t) {
  const fixtureData = fixture(t);
  const { runtime, setup } = fixtureData;
  const app = path.join(runtime, "app");
  mkdirSync(app);
  for (const name of ["install_windows.bat", "pixi.toml"]) writeFileSync(path.join(app, name), name);
  mkdirSync(path.join(app, "scripts"));
  copyFileSync(layoutScript, path.join(app, "scripts", "windows_install_layout.ps1"));
  setup('Write-SetupFileInventory (Join-Path (Split-Path $env:TEST_MANIFEST) "app") $id');
  const key = `0.18.0-${"a".repeat(64)}`;
  const help = path.join(app, "tmp", "cache", "cli", key);
  const envs = path.join(app, ".pixi", "envs");
  const state = path.join(app, "state");
  for (const dir of [help, envs, state]) mkdirSync(dir, { recursive: true });
  writeFileSync(path.join(app, "tmp", ".managed-help-cache"), "");
  writeFileSync(path.join(app, "tmp", ".wgse-windows-install.json"), JSON.stringify({ root: app, cache: "cache", envs: "envs", ownedCache: false }));
  writeFileSync(path.join(help, "help-index.json"), JSON.stringify({ key, index: { schema: "wgsextract.help-index/1" } }));
  writeFileSync(path.join(state, "last-run.json"), JSON.stringify({ schema: "wgsextract.last-run/1", result: { command: "tools check" } }));
  writeFileSync(path.join(state, "command-migration.json"), JSON.stringify({ schema: "wgsextract.command-migration/1" }));
  writeFileSync(path.join(state, "command-migration.json.guard"), "");
  writeFileSync(path.join(state, "tool-versions.json"), JSON.stringify({ schema: "wgsextract.tool-versions/1", entries: {} }));
  mkdirSync(path.join(state, "card-locks"));
  writeFileSync(path.join(state, "card-locks", `${"b".repeat(32)}.guard`), "");
  mkdirSync(path.join(state, "minimap2"));
  writeFileSync(path.join(state, "minimap2", `${"d".repeat(64)}.verified`), Buffer.alloc(32));
  mkdirSync(path.join(state, "normalized-queries"));
  writeFileSync(path.join(state, "normalized-queries", `${"e".repeat(64)}.ok`), "");
  writeFileSync(path.join(envs, "README.txt"),
    "Environments are stored in a custom detached-environments directory: C:\\Local\\WGSExtractPixi\\envs\\wgsextract-cli-123\\envs.\n" +
    "Symlinks are not supported on this platform so they will not be reachable from the default ('.pixi/envs') directory.");
  return { ...fixtureData, app, envs, state, help };
}

test("uninstall removes the files produced by Windows Setup's CLI checks and detached Pixi", { skip: !shell }, (t) => {
  const { runtime, uninstall } = checkedApp(t);
  const result = uninstall([]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(runtime));
});

test("uninstall removes the CLI's shared cached data unless another install uses it", { skip: !shell }, (t) => {
  const { root, runtime, app, uninstall } = checkedApp(t);
  const cache = path.join(root, "xdg", "wgsextract");
  const [mine, shared, unrecorded] = ["mine", "shared", "unrecorded"].map((name) => path.join(cache, "dorado-models", name));
  for (const dir of [mine, shared, unrecorded]) mkdirSync(dir, { recursive: true });
  for (const [key, install, models] of [["a", app, ["mine", "shared"]], ["b", path.join(root, "other"), ["shared"]]]) {
    const record = path.join(cache, "installs", key);
    mkdirSync(path.join(record, "dorado-models"), { recursive: true });
    writeFileSync(path.join(record, "install-root"), `${install}\n`);
    for (const model of models) writeFileSync(path.join(record, "dorado-models", model), "");
  }
  const result = uninstall([], { XDG_CACHE_HOME: path.dirname(cache) });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(runtime), result.stdout);
  assert.ok(!existsSync(mine), result.stdout);
  assert.ok(existsSync(shared) && existsSync(unrecorded));
  assert.deepEqual(readdirSync(path.join(cache, "installs")).sort(), ["b", "records.guard"]);
});

test("uninstall retains the checkout and help markers until a retry can finish", { skip: !shell }, (t) => {
  const { runtime, app, help, uninstall } = checkedApp(t);
  const blocker = path.join(help, "notes.txt");
  writeFileSync(blocker, "keep");
  const first = uninstall([]);
  assert.equal(first.status, 10, first.stdout + first.stderr);
  for (const name of ["install_windows.bat", "pixi.toml", "tmp/.managed-help-cache"]) {
    assert.ok(existsSync(path.join(app, name)), `lost ${name} before retry`);
  }
  unlinkSync(blocker);
  const retry = uninstall([]);
  assert.equal(retry.status, 0, retry.stdout + retry.stderr);
  assert.ok(!existsSync(runtime));
});

test("a locked checkout identifier leaves both identifiers available on retry", { skip: !shell }, (t) => {
  const { app, runtime, uninstall } = checkedApp(t);
  const identifiers = ["install_windows.bat", "pixi.toml"].map((name) => path.join(app, name));
  for (const locked of identifiers) {
    const first = uninstall([], { LOCKED_IDENTIFIER: locked }, `
      $ErrorActionPreference = "Stop"
      function Start-Sleep {}
      $handle = [IO.File]::Open($env:LOCKED_IDENTIFIER, "Open", "Read", "None")
      try { & $env:UNINSTALL_SCRIPT } finally { $handle.Dispose() }
      exit $LASTEXITCODE
    `);
    assert.equal(first.status, 10, first.stdout + first.stderr);
    for (const file of identifiers) assert.ok(existsSync(file), `lost ${file} while ${locked} was open`);
  }
  const retry = uninstall([]);
  assert.equal(retry.status, 0, retry.stdout + retry.stderr);
  assert.ok(!existsSync(runtime));
});

test("uninstall checks local Pixi manifests and keeps unrecognized state, help and linked files", { skip: !shell }, (t) => {
  const { root, app, envs, state, help, uninstall } = checkedApp(t);
  for (const [name, project] of [["default", app], ["foreign", root]]) {
    const meta = path.join(envs, name, "conda-meta");
    mkdirSync(meta, { recursive: true });
    writeFileSync(path.join(meta, "pixi"), JSON.stringify({ manifest_path: path.join(project, "pixi.toml") }));
  }
  const linked = path.join(root, "external");
  mkdirSync(linked);
  symlinkSync(linked, path.join(envs, "gatk"), "junction");
  const personal = [path.join(envs, "README.txt"), path.join(state, "last-run.json"), path.join(help, "help-index.json"),
    path.join(state, "tool-versions.json"), path.join(state, "card-locks", "notes.txt"), path.join(state, "card-locks", `${"c".repeat(32)}.guard`),
    path.join(state, "minimap2", `${"f".repeat(64)}.verified`), path.join(state, "normalized-queries", `${"f".repeat(64)}.ok`),
    path.join(linked, "notes.txt"), path.join(app, "tmp", "notes.txt"), path.join(app, "tmp", ".wgse-windows-install.json")];
  for (const file of personal) writeFileSync(file, "mine");
  const result = uninstall([]);
  assert.equal(result.status, 10, result.stdout + result.stderr);
  for (const file of personal) assert.equal(readFileSync(file, "utf8"), "mine");
  assert.ok(existsSync(path.join(envs, "foreign", "conda-meta", "pixi")));
  assert.ok(!existsSync(path.join(envs, "default")), result.stdout);
});

test("uninstall stops the installed CLI before deleting its detached Python files", { skip: !shell }, (t) => {
  const { base, locked, items, uninstall } = installedPython(t);
  const result = uninstall(items, { PYTHON_FILE: locked }, `
    function Get-CimInstance {
      $python = Join-Path (Split-Path $env:PYTHON_FILE) "python.exe"
      $runtime = Split-Path $env:TEST_MANIFEST
      [pscustomobject]@{ ProcessId = 12345; ExecutablePath = $python; CommandLine = "python installed_cli.py launch $runtime/app/.pixi/wgsextract-activation.json" }
      $helper = "python.exe -m wgsextract_cli.server.plan_helper --serve"
      [pscustomobject]@{ ProcessId = 12346; ExecutablePath = $python; CommandLine = $helper }
      [pscustomobject]@{ ProcessId = 12347; ExecutablePath = $python; CommandLine = "python.exe my-script.py" }
      [pscustomobject]@{ ProcessId = 12348; ExecutablePath = (Join-Path $env:USERPROFILE "python.exe"); CommandLine = $helper }
      [pscustomobject]@{ ProcessId = 12349; ExecutablePath = $python; CommandLine = "python $runtime-dev/app/x.py" }
      [pscustomobject]@{ ProcessId = 12350; ExecutablePath = (Join-Path $env:USERPROFILE "notepad.exe"); CommandLine = "notepad $runtime/app/state/notes.txt" }
      [pscustomobject]@{ ProcessId = 12351; ExecutablePath = (Join-Path $env:USERPROFILE "python.exe"); CommandLine = "python $runtime/app/x.py" }
      [pscustomobject]@{ ProcessId = 12352; ExecutablePath = (Join-Path $env:PIXI_HOME "bin/pixi.exe"); CommandLine = "pixi run --manifest-path $runtime/app/pixi.toml wgsextract" }
    }
    function Get-Process { [pscustomobject]@{ ModuleName = "pyexpat.pyd" } }
    function Stop-Process {
      param($Id, [switch]$Force)
      if (Test-Path -LiteralPath $env:PYTHON_FILE) { Write-Host "stopped before removal: $Id" }
    }
    function Start-Sleep {}
    & $env:UNINSTALL_SCRIPT; exit $LASTEXITCODE
  `);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.match(result.stdout, /stopped before removal: 12345/);
  assert.match(result.stdout, /stopped before removal: 12346/);
  assert.match(result.stdout, /stopped before removal: 12352/);
  assert.doesNotMatch(result.stdout, /12347|12348|12349|12350|12351/);
  assert.ok(!existsSync(base));
});

function upgradeFrom014(t, privateFolderOccupied = false) {
  const { root, runtime, identity, manifest, local, pixi, run } = fixture(t);
  rmSync(identity);
  const base = path.join(local, "WGSExtractPixi");
  const bin = path.join(pixi, "bin");
  const source = path.join(root, "archive", "source");
  for (const dir of [bin, path.join(base, "cache"), path.join(base, "envs"), source]) mkdirSync(dir, { recursive: true });
  const existing = [path.join(bin, "pixi.exe"), path.join(base, "cache", "notes.txt"), path.join(base, "envs", "notes.txt")];
  if (privateFolderOccupied) {
    mkdirSync(path.join(base, "cli-envs"));
    existing.push(path.join(base, "cli-envs", "notes.txt"));
  }
  for (const file of existing) writeFileSync(file, "shared");
  const workspace = path.join(root, "workspace");
  const legacy = path.join(workspace, "runtime", "wgsextract-cli");
  for (const dir of [runtime, legacy]) mkdirSync(path.join(dir, "app"), { recursive: true });
  function oldProject(name, owner) {
    const project = path.join(base, "envs", name);
    const env = path.join(project, "envs", "default");
    const meta = path.join(env, "conda-meta");
    mkdirSync(meta, { recursive: true });
    writeFileSync(path.join(meta, "pixi"), JSON.stringify({ manifest_path: path.join(owner, "app", "pixi.toml") }));
    writeFileSync(path.join(meta, "python-3.13-win_0.json"), JSON.stringify({
      name: "python", version: "3.13", build: "win_0", files: ["python.exe"],
    }));
    writeFileSync(path.join(env, "python.exe"), "old");
    return project;
  }
  const previous = oldProject("previous", runtime);
  const moved = oldProject("moved", legacy);
  const foreign = oldProject("foreign", root);
  const mixed = oldProject("mixed", runtime);
  const personal = path.join(mixed, "envs", "default", "personal.txt");
  writeFileSync(personal, "mine");
  const outside = oldProject("outside", runtime);
  const target = path.join(root, "outside");
  renameSync(outside, target);
  symlinkSync(target, outside, "junction");
  writeFileSync(manifest, JSON.stringify({ format: 1, items: [
    { type: "directory", path: pixi, ownedBy: "install_windows.bat" },
    { type: "userPathEntry", path: bin, ownedBy: "install_windows.bat" },
    { type: "directory", path: base, ownedBy: "setup-wgsextract-pixi.ps1" },
  ] }));
  for (const name of ["install_windows.bat", "pixi.toml"]) writeFileSync(path.join(source, name), name);
  const fakePixi = path.join(root, "pixi.ps1");
  writeFileSync(fakePixi, "exit 1\n");
  const result = run(`
    $ErrorActionPreference = "Stop"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::CreateFromDirectory((Join-Path $env:USERPROFILE "archive"), $env:WGSEXTRACT_ARCHIVE_URL)
    function Invoke-FixtureInstaller {
      if ($env:PREVIOUS_PROJECT -and -not [IO.Directory]::Exists($env:PREVIOUS_PROJECT)) { throw "Removed previous project before commit" }
      $meta = Join-Path $env:PIXI_PROJECT_ENVIRONMENT_DIR "wgsextract-cli-123/envs/default/conda-meta"
      [IO.Directory]::CreateDirectory($meta) | Out-Null
      $record = @{ manifest_path = (Join-Path $PWD "pixi.toml") } | ConvertTo-Json
      [IO.File]::WriteAllText((Join-Path $meta "pixi"), $record)
      [IO.File]::WriteAllText((Join-Path $env:USERPROFILE "installed-path"), $meta)
      $global:LASTEXITCODE = 0
    }
    $env:ComSpec = "Invoke-FixtureInstaller"
    & (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "setup-wgsextract-pixi.ps1")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $env:UNINSTALL_SCRIPT; exit $LASTEXITCODE
  `, { PIXI: fakePixi, WGSEXTRACT_ARCHIVE_URL: path.join(root, "source.zip"), WGSEXTRACT_INSTALL_DIR: runtime,
    WGSEXTRACT_GUI_APP_DATA: root, WGSEXTRACT_GUI_BUNDLE_WORKSPACE: workspace, PREVIOUS_PROJECT: privateFolderOccupied ? "" : previous });
  for (const file of existing) assert.equal(readFileSync(file, "utf8"), "shared");
  return { result, runtime, root, previous, moved, foreign, target, personal };
}

test("Setup stops before installing into an unowned envs or cli-envs folder", { skip: !shell }, (t) => {
  const { result, root, previous } = upgradeFrom014(t, true);
  assert.notEqual(result.status, 0, result.stdout);
  assert.match(result.stderr.replace(/\s+/g, " "), /private.*cli-envs/i);
  assert.ok(!existsSync(path.join(root, "installed-path")), "ran the installer in shared storage");
  assert.equal(readFileSync(path.join(previous, "envs", "default", "python.exe"), "utf8"), "old");
});

test("Setup over 0.14 removes its new environment without claiming the older Pixi installation", { skip: !shell }, (t) => {
  const { result, runtime, root, previous, moved, foreign, target, personal } = upgradeFrom014(t);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(runtime));
  assert.ok(!existsSync(readFileSync(path.join(root, "installed-path"), "utf8")));
  for (const project of [previous, moved]) assert.ok(!existsSync(project), `left ${project}: ${result.stdout}`);
  for (const project of [foreign, target]) assert.equal(readFileSync(path.join(project, "envs", "default", "python.exe"), "utf8"), "old");
  assert.equal(readFileSync(personal, "utf8"), "mine");
});

test("new app and Pixi inventories preserve files added after Setup, even after a rerun", { skip: !shell }, (t) => {
  const { runtime, local, setup, uninstall } = fixture(t);
  const base = path.join(local, "WGSExtractPixi");
  const app = path.join(runtime, "app");
  mkdirSync(app);
  for (const file of ["install_windows.bat", "pixi.toml", "program.py"]) writeFileSync(path.join(app, file), file);
  const created = setup(`
    $base = Join-Path $env:LOCALAPPDATA "WGSExtractPixi"
    $dirs = [Collections.Generic.List[string]]::new()
    $null = Initialize-SetupPixiDirectories $base $id $dirs
    Write-SetupFileInventory (Join-Path (Split-Path $env:TEST_MANIFEST) "app") $id
    foreach ($dir in $dirs) {
      Set-Content -LiteralPath (Join-Path $dir "generated.data") -Value "installed"
      Write-SetupFileInventory $dir $id
    }
    $dirs.Count
  `);
  assert.equal(created, "2");
  const roots = [app, path.join(base, "cache"), path.join(base, "envs")];
  for (const dir of roots) writeFileSync(path.join(dir, "personal.txt"), "keep");
  assert.equal(setup(`
    $dirs = [Collections.Generic.List[string]]::new()
    $null = Initialize-SetupPixiDirectories (Join-Path $env:LOCALAPPDATA "WGSExtractPixi") $id $dirs
    $dirs.Count
  `), "0", "must not claim new user files on a later Setup");
  const result = uninstall([{ type: "directory", path: base }]);
  assert.equal(result.status, 10, result.stdout + result.stderr);
  for (const dir of roots) {
    assert.equal(readFileSync(path.join(dir, "personal.txt"), "utf8"), "keep");
    assert.ok(!existsSync(path.join(dir, dir === app ? "program.py" : "generated.data")), result.stdout);
  }
});

test("current Pixi caches and notices do not cause partial removal on new installs", { skip: !shell }, (t) => {
  const { local, setup, uninstall } = fixture(t);
  const base = path.join(local, "WGSExtractPixi");
  setup(`
    $dirs = [Collections.Generic.List[string]]::new()
    $null = Initialize-SetupPixiDirectories (Join-Path $env:LOCALAPPDATA "WGSExtractPixi") $id $dirs
    foreach ($dir in $dirs) { Write-SetupFileInventory $dir $id }
  `);
  const cache = path.join(base, "cache");
  for (const name of ["notices", "virtual-package-detectors-v0", "cached-build-tool-envs-v0", "cached-build-envs-v0",
    "git-v0", "url-v0", "backends-v0", "artifacts-v0", "meta", "envs", "uv-cache", "pkgs"]) {
    mkdirSync(path.join(cache, name));
  }
  writeFileSync(path.join(cache, "notices", "viewed-notices-v2"), "cache");
  writeFileSync(path.join(cache, "pkgs", ".cache.lock"), "");
  const result = uninstall([{ type: "directory", path: base }]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(base));
});

test("foreign environments survive in a marked Pixi base", { skip: !shell }, (t) => {
  const { runtime, local, setup, uninstall } = fixture(t);
  const base = path.join(local, "WGSExtractPixi");
  setup('Initialize-SetupPixiDirectories (Join-Path $env:LOCALAPPDATA "WGSExtractPixi") $id');
  const envs = path.join(base, "envs", "project", "envs");
  for (const [name, manifest] of [["default", path.join(runtime, "app", "pixi.toml")], ["other", path.join(base, "other", "pixi.toml")]]) {
    const metadata = path.join(envs, name, "conda-meta");
    mkdirSync(metadata, { recursive: true });
    writeFileSync(path.join(metadata, "pixi"), JSON.stringify({ manifest_path: manifest }));
  }
  const result = uninstall([{ type: "directory", path: base }]);
  assert.ok(existsSync(path.join(envs, "other", "conda-meta", "pixi")), "deleted a foreign environment");
  assert.ok(!existsSync(path.join(envs, "default")), "left this app's identified environment");
  assert.equal(result.status, 10, result.stdout);
});

test("a private Pixi home requires matching Setup files before removal", { skip: !shell }, (t) => {
  const { pixi, setup, uninstall } = fixture(t);
  setup("New-SetupDirectory $env:PIXI_HOME $id");
  const bin = path.join(pixi, "bin");
  mkdirSync(bin);
  const config = path.join(pixi, "config.toml");
  writeFileSync(path.join(bin, "pixi.exe"), "binary");
  writeFileSync(config, "my edits");
  const hash = (text) => createHash("sha256").update(text).digest("hex").toUpperCase();
  const items = [{ type: "directory", path: pixi, binaryHash: hash("binary"), configHash: hash("original") }];
  const kept = uninstall(items);
  assert.equal(kept.status, 10, kept.stdout);
  assert.equal(readFileSync(config, "utf8"), "my edits");
  assert.ok(existsSync(path.join(bin, "pixi.exe")));
  writeFileSync(config, "original");
  const removed = uninstall(items);
  assert.equal(removed.status, 0, removed.stdout + removed.stderr);
  assert.ok(!existsSync(pixi));
});

test("a recorded directory beneath the runtime is not a deletion list", { skip: !shell }, (t) => {
  const { runtime, uninstall } = fixture(t);
  const userFolder = path.join(runtime, "user-data");
  mkdirSync(userFolder);
  writeFileSync(path.join(userFolder, "report.txt"), "user");
  const result = uninstall([{ type: "directory", path: userFolder }]);
  assert.equal(result.status, 10, result.stdout);
  assert.equal(readFileSync(path.join(userFolder, "report.txt"), "utf8"), "user");
  assert.ok(result.stdout.replace(/[\r\n]/g, "").includes(userFolder));
});

test("legacy shared .pixi keeps Pixi and its configuration but removes an identified app environment", { skip: !shell }, (t) => {
  const { root, identity, runtime, pixi, uninstall } = fixture(t);
  rmSync(identity);
  const bin = path.join(pixi, "bin");
  const own = path.join(pixi, "envs", "wgse", "conda-meta");
  for (const dir of [own, bin]) mkdirSync(dir, { recursive: true });
  writeFileSync(path.join(own, "pixi"), JSON.stringify({ manifest_path: path.join(runtime, "app", "pixi.toml") }));
  writeFileSync(path.join(pixi, "config.toml"), "shared");
  writeFileSync(path.join(bin, "pixi.exe"), "shared");
  const result = uninstall([{ type: "userPathEntry", path: bin }, { type: "directory", path: pixi }], { HOME: root, PIXI_HOME: "" });
  assert.equal(result.status, 10, result.stdout);
  assert.ok(!existsSync(own), "left this app's identified environment");
  assert.equal(readFileSync(path.join(bin, "pixi.exe"), "utf8"), "shared");
  assert.equal(readFileSync(path.join(pixi, "config.toml"), "utf8"), "shared");
  assert.match(result.stdout.replace(/[\r\n]/g, ""), /Kept .*\.pixi/i);
});

test("a current install cannot use the legacy fallback without its marker", { skip: !shell }, (t) => {
  const { local, uninstall } = fixture(t);
  const base = path.join(local, "WGSExtractPixi");
  mkdirSync(base, { recursive: true });
  const result = uninstall([{ type: "directory", path: base }]);
  assert.equal(result.status, 10, result.stdout);
  assert.ok(existsSync(base));
});

function legacyMsys(t) {
  const { root, identity, setup, uninstall } = fixture(t);
  // The SID fallback for a profile with spaces must also stay inside the fixture.
  const env = { WGSEXTRACT_MSYS2_ROOT: "", SystemDrive: root };
  const msys = setup(`
    . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "wgsextract-msys2.ps1")
    Get-WGSExtractMsys2Root
  `, env);
  assert.ok(msys.startsWith(root + path.sep), "MSYS2 test folder must be under the fixture root");
  rmSync(identity);
  const menu = path.join(root, "Roaming", "Microsoft", "Windows", "Start Menu", "Programs", "MSYS2");
  const bin = path.join(msys, "usr", "bin");
  for (const dir of [menu, bin]) mkdirSync(dir, { recursive: true });
  for (const name of ["bash.exe", "pacman.exe"]) writeFileSync(path.join(bin, name), "");
  // Never inspect or remove the machine's real MSYS2 registration.
  const remove = () => uninstall([{ type: "msys2Install", root: msys }], env, `
    function Test-Path {
      param([string]$LiteralPath, [string]$PathType)
      if ($LiteralPath -like "HKCU:*") { return $false }
      Microsoft.PowerShell.Management\\Test-Path @PSBoundParameters
    }
    function Remove-Item {
      param([string]$LiteralPath, [switch]$Force, [switch]$Recurse)
      if ($LiteralPath -like "HKCU:*") { throw "Unexpected registry access" }
    }
    & $env:UNINSTALL_SCRIPT
    exit $LASTEXITCODE
  `);
  return { msys, menu, remove };
}

test("legacy MSYS2 removal includes the default Start Menu folder", { skip: process.platform !== "win32" || !shell }, (t) => {
  const { msys, menu, remove } = legacyMsys(t);
  const result = remove();
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(msys));
  assert.ok(!existsSync(menu));
});

test("MSYS2 home, user files in usr/bin and unrelated Start Menu shortcuts survive", { skip: process.platform !== "win32" || !shell }, (t) => {
  const { msys, menu, remove } = legacyMsys(t);
  const personal = path.join(msys, "home", "project", "notes.txt");
  const custom = path.join(msys, "usr", "bin", "mine.exe");
  const shortcut = path.join(menu, "Mine.lnk");
  const installed = path.join(msys, "usr", "bin", "tool.exe");
  const pkg = path.join(msys, "var", "lib", "pacman", "local", "tool-1.0-1");
  mkdirSync(pkg, { recursive: true });
  writeFileSync(path.join(pkg, "files"), "%FILES%\nusr/\nusr/bin/\nusr/bin/tool.exe\nhome/project/notes.txt\n");
  writeFileSync(installed, "packaged");
  mkdirSync(path.dirname(personal), { recursive: true });
  for (const file of [personal, custom, shortcut]) writeFileSync(file, "keep");
  const result = remove();
  for (const file of [personal, custom, shortcut]) {
    assert.ok(existsSync(file), `deleted personal file: ${file}`);
    assert.equal(readFileSync(file, "utf8"), "keep");
  }
  assert.equal(result.status, 10, result.stdout);
  assert.ok(!existsSync(path.join(msys, "usr", "bin", "pacman.exe")));
  assert.ok(!existsSync(installed));
  assert.ok(result.stdout.replace(/[\r\n]/g, "").includes(path.join(msys, "home")));
});

test("legacy defaults do not authorize an overridden location or another install's marker", { skip: !shell }, (t) => {
  const { local, identity, setup, uninstall } = fixture(t);
  const base = path.join(local, "WGSExtractPixi");
  setup('New-SetupDirectory (Join-Path $env:LOCALAPPDATA "WGSExtractPixi") $id');
  rmSync(identity);
  const items = [{ type: "directory", path: base }];
  assert.equal(uninstall(items).status, 10);
  assert.ok(existsSync(base));
  rmSync(path.join(base, ".wgsextract-owner"));
  assert.equal(uninstall(items, { WGSEXTRACT_PIXI_BASE_DIR: base }).status, 10);
  assert.equal(uninstall(items, { PIXI_HOME: base }).status, 10);
  assert.ok(existsSync(base));
});

test("a launcher folder replaced after enumeration cannot redirect cleanup", { skip: !shell }, (t) => {
  const { root, runtime, run } = fixture(t);
  const outside = path.join(root, "data");
  mkdirSync(outside);
  const launcher = path.join(outside, "wgsextract.cmd");
  writeFileSync(launcher, "personal");
  mkdirSync(path.join(runtime, "bin"));
  const result = run(`
    $ErrorActionPreference = "Stop"
    $scripts = Split-Path $env:UNINSTALL_SCRIPT
    . (Join-Path $scripts "setup-transaction.ps1")
    . (Join-Path $scripts "uninstall-tree.ps1")
    function Write-Incomplete($Message) { Write-Warning $Message }
    function Get-SetupChildKind($Child, $Kind) {
        if ($Kind -eq "runtime") {
            [IO.Directory]::Move($Child.FullName, $Child.FullName + ".old")
            $null = New-Item -ItemType $env:LINK_TYPE -Path $Child.FullName -Target $env:OUTSIDE
            return "launcher"
        }
        return "file"
    }
    $root = [IO.DirectoryInfo]::new((Split-Path $env:TEST_MANIFEST))
    if (Remove-InstallTree $root runtime -KeepManifest) { throw "unexpected complete removal" }
  `, { OUTSIDE: outside, LINK_TYPE: process.platform === "win32" ? "Junction" : "SymbolicLink" });
  assert.ok(existsSync(launcher), "deleted a launcher in the replacement link's target");
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.match(result.stdout, /bin/i);
});

test("Windows cleanup distinguishes cloud placeholders from links and unknown reparse points", { skip: !shell }, (t) => {
  const { setup } = fixture(t);
  const output = setup(`
    . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "uninstall-handles.ps1")
    foreach ($tag in "9000001A", "9000F01A", "A0000003", "A000000C", "9000001B", "00000000") {
        [WgsUninstallEntry]::ReparseKind([Convert]::ToUInt32($tag, 16))
    }
  `);
  assert.deepEqual(output.split(/\r?\n/), [
    "cloud placeholder", "cloud placeholder", "junction", "symbolic link", "reparse point", "reparse point",
  ]);
});

// The lock must be on the junction itself, not on the directory it names.
const holdJunction = `
  $ErrorActionPreference = "Stop"
  Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class JunctionLock {
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern SafeFileHandle CreateFile(string path, uint access, uint share,
        System.IntPtr security, uint creation, uint flags, System.IntPtr template);
}
'@
  $held = [JunctionLock]::CreateFile($env:LINK, 1, 3, [IntPtr]::Zero, 3, 0x02200000, [IntPtr]::Zero)
  if ($held.IsInvalid) { throw "Could not lock the junction" }
`;

test("uninstall retries a recognized folder after a temporary Windows lock", { skip: process.platform !== "win32" || !shell }, (t) => {
  const { runtime, uninstall } = fixture(t);
  const bin = path.join(runtime, "bin");
  mkdirSync(bin);
  writeFileSync(path.join(bin, "wgsextract.cmd"), "installed");
  const result = uninstall([], { LINK: bin }, `${holdJunction}
    function Start-Sleep { $held.Dispose() }
    try { & $env:UNINSTALL_SCRIPT } finally { $held.Dispose() }
    exit $LASTEXITCODE
  `);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(!existsSync(runtime));
});

test("a locked junction leaves both uninstallers retryable without touching its target", { skip: process.platform !== "win32" || !shell }, (t) => {
  const { root, local, runtime, manifest, uninstall, run } = fixture(t);
  const data = path.join(root, "data");
  mkdirSync(data);
  const personal = path.join(data, "wgsextract.cmd");
  writeFileSync(personal, "personal");
  const link = path.join(runtime, "bin");
  symlinkSync(data, link, "junction");
  const first = uninstall([], { LINK: link }, `${holdJunction}
    try { & $env:UNINSTALL_SCRIPT } finally { $held.Dispose() }
    exit $LASTEXITCODE
  `);
  assert.equal(first.status, 10, first.stdout + first.stderr);
  assert.match(first.stdout, /junction/i);
  assert.ok(existsSync(manifest) && existsSync(link));
  assert.equal(readFileSync(personal, "utf8"), "personal");
  unlinkSync(link);
  assert.equal(uninstall([]).status, 0);

  const workspace = path.join(local, "locked-test", "BundleWorkspaces", "demo");
  mkdirSync(workspace, { recursive: true });
  const source = path.join(root, "source");
  mkdirSync(source);
  writeFileSync(path.join(source, "manifest.json"), JSON.stringify({
    id: "demo", displayName: "Demo", pages: [{ id: "main", title: "Main", sections: [] }],
  }));
  const nested = path.join(workspace, "linked");
  symlinkSync(data, nested, "junction");
  const env = { LINK: nested, DAEMON: ensureWgsextractd(), SOURCE: source };
  const command = "& $env:DAEMON uninstall-bundle --app-data-name locked-test $env:SOURCE";
  const locked = run(`${holdJunction}
    try { ${command} } finally { $held.Dispose() }
    exit $LASTEXITCODE
  `, env);
  assert.equal(locked.status, 2, locked.stdout + locked.stderr);
  assert.ok(locked.stdout.includes(`Kept ${nested}`));
  assert.ok(existsSync(nested));
  const retry = run(`${command}; exit $LASTEXITCODE`, env);
  assert.equal(retry.status, 0, retry.stdout + retry.stderr);
  assert.ok(!existsSync(workspace));
  assert.equal(readFileSync(personal, "utf8"), "personal");
});

test("uninstall confines manifest directories to the runtime", { skip: !shell }, (t) => {
  const { runtime, manifest, uninstall } = fixture(t);
  const outside = `${runtime}-other`;
  const owned = path.join(runtime, "bin");
  const linked = path.join(owned, "linked");
  const empty = path.join(outside, "empty");
  const nested = path.join(outside, "nested");
  for (const dir of [owned, empty, nested]) mkdirSync(dir, { recursive: true });
  writeFileSync(path.join(nested, "user.txt"), "user data");
  writeFileSync(path.join(owned, "wgsextract.cmd"), "app data");
  symlinkSync(outside, linked, process.platform === "win32" ? "junction" : "dir");
  const items = [
    { type: "directory", path: path.join(linked, "nested") },
    { type: "directoryIfEmpty", path: empty },
    { type: "directory", path: outside },
    { type: "directory", path: linked },
    { type: "directory", path: owned },
  ];
  const result = uninstall(items);
  assert.equal(existsSync(path.join(nested, "user.txt")), true, "uninstall removed a file outside the install root");
  assert.equal(readFileSync(path.join(nested, "user.txt"), "utf8"), "user data");
  assert.ok(existsSync(empty));
  assert.ok(!existsSync(path.join(owned, "wgsextract.cmd")));
  // Windows PowerShell can wrap warnings in the middle of a path.
  const warnings = result.stdout.replace(/[\r\n]/g, "");
  assert.match(warnings, /skipping.*wgsextract-cli-other/i);
  assert.match(warnings, /skipping.*linked/i);
  assert.equal(result.status, 10, result.stderr);
  assert.deepEqual(JSON.parse(readFileSync(manifest, "utf8")).items, items);
});

test("uninstall removes Setup's Pixi folders but never the user profile", { skip: !shell }, (t) => {
  const { root, runtime, identity, manifest, local, pixi, uninstall, setup } = fixture(t);
  const cache = path.join(local, "WGSExtractPixi");
  rmSync(identity);
  setup(`
    New-SetupDirectory $env:PIXI_HOME $id
    Initialize-SetupPixiDirectories (Join-Path $env:LOCALAPPDATA "WGSExtractPixi") $id
  `);
  assert.ok(existsSync(path.join(cache, "envs")));
  const profile = uninstall([{ type: "directory", path: root }], { PIXI_HOME: root });
  assert.equal(profile.status, 10, profile.stdout);
  assert.ok(existsSync(manifest));
  const result = uninstall([cache, pixi].map((dir) => ({ type: "directory", path: dir })));
  assert.equal(result.status, 0, result.stderr);
  for (const dir of [cache, pixi, runtime]) assert.ok(!existsSync(dir), result.stdout);
});

test("a shared Pixi base keeps existing folders and removes only marked children", { skip: !shell }, (t) => {
  const { root, setup, uninstall } = fixture(t);
  const base = path.join(root, "Documents");
  const cache = path.join(base, "cache");
  const envs = path.join(base, "envs");
  mkdirSync(cache, { recursive: true });
  const config = { WGSEXTRACT_PIXI_BASE_DIR: base };
  const initialize = "Initialize-SetupPixiDirectories $env:WGSEXTRACT_PIXI_BASE_DIR $id";
  assert.equal(setup(initialize, config), envs);
  assert.equal(setup(initialize, config), envs, "a rerun must keep the same ownership");
  for (const dir of [cache, base]) assert.ok(!existsSync(path.join(dir, ".wgsextract-owner")));
  writeFileSync(path.join(cache, "personal.txt"), "shared");
  const result = uninstall([{ type: "directory", path: envs }], config);
  assert.equal(result.status, 0, result.stdout);
  assert.ok(!existsSync(envs));
  assert.ok(existsSync(path.join(cache, "personal.txt")));
});

test("an external marker from another install cannot authorize removal", { skip: !shell }, (t) => {
  const { pixi, setup, uninstall } = fixture(t);
  setup('New-SetupDirectory $env:PIXI_HOME ([guid]::NewGuid().ToString("N"))');
  const result = uninstall([{ type: "directory", path: pixi }]);
  assert.equal(result.status, 10, result.stdout);
  assert.ok(existsSync(pixi));
});

test("a skipped link leaves the ownership marker and install ID for a retry", { skip: !shell }, (t) => {
  const { root, pixi, identity, setup, uninstall } = fixture(t);
  setup("New-SetupDirectory $env:PIXI_HOME $id");
  const outside = path.join(root, "data");
  mkdirSync(outside);
  const link = path.join(pixi, "link");
  symlinkSync(outside, link, process.platform === "win32" ? "junction" : "dir");
  const items = [{ type: "directory", path: pixi }];
  const first = uninstall(items);
  assert.equal(first.status, 10, first.stdout);
  assert.ok(existsSync(identity));
  assert.ok(existsSync(path.join(pixi, ".wgsextract-owner")));
  unlinkSync(link);
  const retry = uninstall(items);
  assert.equal(retry.status, 0, retry.stdout);
  assert.ok(!existsSync(pixi));
  assert.ok(existsSync(outside));
});

for (const [name, text] of [["malformed", "{ not json"], ["empty", ""], ["null", "null"], ["without items", "{}"]]) {
  test(`a manifest that is ${name} fails before any cleanup`, { skip: !shell }, (t) => {
    const { runtime, manifest, uninstall } = fixture(t);
    const launcher = path.join(runtime, "bin", "wgsextract.cmd");
    mkdirSync(path.dirname(launcher));
    writeFileSync(launcher, "app");
    const result = uninstall([], { BROKEN_MANIFEST: text }, `
      [IO.File]::WriteAllText($env:TEST_MANIFEST, [string]$env:BROKEN_MANIFEST)
      & $env:UNINSTALL_SCRIPT; exit $LASTEXITCODE
    `);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    assert.match(result.stderr, /could not read the install manifest/);
    assert.ok(existsSync(launcher), "removed files without a readable manifest");
    assert.equal(readFileSync(manifest, "utf8"), text);
  });
}

test("a runtime reached through a link fails instead of reporting partial cleanup", { skip: !shell }, (t) => {
  const { root, runtime, uninstall } = fixture(t);
  const linked = path.join(root, "linked");
  mkdirSync(linked);
  symlinkSync(path.dirname(runtime), path.join(linked, "runtime"), process.platform === "win32" ? "junction" : "dir");
  const result = uninstall([], { WGSEXTRACT_GUI_BUNDLE_WORKSPACE: linked });
  assert.equal(result.status, 1, result.stdout + result.stderr);
  assert.match(result.stderr, /could not read the install manifest/);
  assert.ok(existsSync(runtime));
});

test("files kept in the app's runtime stay partial when no older runtime exists", { skip: !shell }, (t) => {
  const { root, runtime, uninstall } = fixture(t);
  writeFileSync(path.join(runtime, "personal.txt"), "keep");
  const workspace = path.join(root, "workspace");
  mkdirSync(workspace);
  const custom = path.join(root, "Documents");
  mkdirSync(custom);
  const result = uninstall([{ type: "directory", path: custom }], {
    WGSEXTRACT_GUI_APP_DATA: root, WGSEXTRACT_GUI_BUNDLE_WORKSPACE: workspace,
  });
  assert.equal(result.status, 10, result.stdout + result.stderr);
  assert.ok(existsSync(custom) && existsSync(path.join(runtime, "personal.txt")));
});

test("an unknown manifest item fails but other items are still removed", { skip: !shell }, (t) => {
  const { pixi, manifest, setup, uninstall } = fixture(t);
  setup("New-SetupDirectory $env:PIXI_HOME $id");
  const result = uninstall([{ type: "future", path: pixi }, { type: "directory", path: pixi }]);
  assert.equal(result.status, 1, result.stdout);
  assert.match(result.stdout, /Unknown install-manifest item type 'future'/);
  assert.ok(!existsSync(pixi));
  assert.ok(existsSync(manifest));
});

test("a cleanup step that breaks is a failure, not a partial removal", { skip: !shell }, (t) => {
  const { runtime, uninstall } = fixture(t);
  const result = uninstall([], {}, `
    function Get-CimInstance { throw "cleanup broke" }
    & $env:UNINSTALL_SCRIPT; exit $LASTEXITCODE
  `);
  assert.equal(result.status, 1, result.stdout);
  assert.match(result.stdout, /cleanup broke/);
  assert.ok(existsSync(runtime));
});

test("UNC manifest removal reports partial and keeps the retry record", { skip: !shell }, (t) => {
  const { identity, manifest, uninstall } = fixture(t);
  rmSync(identity);
  const unc = String.raw`\\localhost\C$\Profiles\fixture`;
  const result = uninstall([{ type: "directory", path: unc }], { WGSEXTRACT_PIXI_BASE_DIR: unc });
  assert.equal(result.status, 10, result.stdout);
  assert.ok(result.stdout.replace(/[\r\n]/g, "").includes(`Kept ${unc}`));
  assert.ok(existsSync(manifest));
});

test("UNC and device paths are refused before any network lookup", { skip: !shell }, (t) => {
  const { setup } = fixture(t);
  // Exercise the path classifier, never any filesystem operations on these names.
  const output = setup(String.raw`
    foreach ($path in '\\localhost\C$\Profiles\fixture', '\\?\C:\Profiles\fixture', '\\.\C:\Profiles\fixture', '//localhost/C$/Profiles/fixture') {
      if (Test-LocalSetupPath $path) { Write-Output $path }
    }
  `);
  assert.equal(output, "");
});

test("uninstall keeps its manifest when an unlisted nested symlink prevents runtime removal", { skip: !shell }, (t) => {
  const { root, runtime, manifest, uninstall } = fixture(t);
  const outside = path.join(root, "data");
  mkdirSync(outside);
  writeFileSync(path.join(outside, "keep.txt"), "keep");
  try {
    symlinkSync(outside, path.join(runtime, "link"), "dir");
  } catch (err) {
    if (process.platform === "win32" && err.code === "EPERM") return t.skip("symlink privilege unavailable");
    throw err;
  }
  const result = uninstall([]);
  assert.equal(result.status, 10, result.stdout);
  assert.ok(existsSync(manifest));
  assert.equal(readFileSync(path.join(outside, "keep.txt"), "utf8"), "keep");
});

test("Setup's Pixi PATH and MSYS2 entries match only their own roots", { skip: !shell }, (t) => {
  const { pixi, msys, uninstall, setup } = fixture(t);
  const bin = path.join(pixi, "bin");
  setup("New-SetupDirectory $env:PIXI_HOME $id; New-SetupDirectory $env:WGSEXTRACT_MSYS2_ROOT $id");
  mkdirSync(bin);
  // Load the script's functions only. Neither the registry nor an actual MSYS2 install is touched.
  const result = uninstall([
    { type: "userPathEntry", path: bin },
    { type: "msys2Install", root: msys },
    { type: "directory", path: msys },
  ], {}, `
    $ErrorActionPreference = "Stop"
    . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "wgsextract-msys2.ps1")
    . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "install-ownership.ps1")
    . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "setup-transaction.ps1")
    . (Join-Path (Split-Path $env:UNINSTALL_SCRIPT) "uninstall-content.ps1")
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($env:UNINSTALL_SCRIPT, [ref]$null, [ref]$null)
    foreach ($node in $ast.EndBlock.Statements) {
      if ($node -is [System.Management.Automation.Language.FunctionDefinitionAst]) {
        . ([scriptblock]::Create($node.Extent.Text))
      }
    }
    function Remove-UserPathEntry([string]$Entry) { Write-Host "PATH matched"; return $true }
    function Invoke-Msys2Uninstall([string]$Root) { Write-Host "MSYS2 matched" }
    Invoke-ManifestItems -ManifestPath $env:TEST_MANIFEST
    if ($script:incomplete) { exit 10 }
  `);
  assert.match(result.stdout, /PATH matched/);
  assert.match(result.stdout, /MSYS2 matched/);
  assert.equal(result.status, 10, result.stderr);
  assert.ok(existsSync(msys));
});
