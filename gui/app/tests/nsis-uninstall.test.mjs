import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync, readdirSync } from "node:fs";
import { copyFile, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { findExecutableOnPath } from "./support/path-lookup.mjs";

const run = promisify(execFile);
const hooksPath = fileURLToPath(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url));
const harness = fileURLToPath(new URL("./support/nsis-uninstall-harness.nsi", import.meta.url));
const makensis = process.platform === "win32" ? findMakensis() : null;
const skip = !makensis && "needs Windows and NSIS (makensis on PATH or in Program Files)";

// The files of the package being uninstalled, which Tauri's uninstaller deletes by name.
const packaged = [
  "wgsextract-gui.exe",
  "wgsextractd.exe",
  "branding.json",
  "app/dist/next/index.html",
  "app/dist/next/assets/index-C4rrent1.js",
  "app/web/index.html",
  "examples/EmbeddedBundle/manifest.json",
  "examples/EmbeddedBundle/pages/library.json",
  "resources/strings.en.toml",
];
const seven = ["About-Bd8gXyCJ", "Ancestry-xOCyUgV1", "Avatar-CjA9CIog", "Convert-Did3q766", "index-Aq2mPz0L", "Library-9fKx_21b", "Setup-DmN3-kQe"];

function findMakensis() {
  const installed = path.join(process.env["ProgramFiles(x86)"] ?? "", "NSIS", "makensis.exe");
  return findExecutableOnPath("makensis", { directExec: true }) ?? (existsSync(installed) ? installed : null);
}

async function put(root, name, contents = name) {
  const file = path.join(root, name);
  await mkdir(path.dirname(file), { recursive: true });
  await writeFile(file, contents);
}

/** Tauri's uninstall section for the package: each file by name, then each folder that is then empty. */
function packagedFilesScript() {
  const folders = new Set();
  for (const file of packaged) {
    for (let folder = path.posix.dirname(file); folder !== "."; folder = path.posix.dirname(folder)) folders.add(folder);
  }
  const deepestFirst = [...folders].sort((left, right) => right.split("/").length - left.split("/").length);
  const nsisPath = (name) => `"$INSTDIR\\${name.replaceAll("/", "\\")}"`;
  return [
    ...packaged.map((name) => `Delete ${nsisPath(name)}`),
    ...deepestFirst.map((name) => `RMDir ${nsisPath(name)}`),
    'RMDir "$INSTDIR"',
  ].join("\r\n");
}

/** Uninstalls the app in `installed` with the real hooks and the registry in a private file under root. */
async function uninstall(root, installed, { recordedFolder = installed } = {}) {
  const work = path.join(root, "work");
  await mkdir(work, { recursive: true });
  const files = {
    PRODUCTNAME: "WGSExtract hooks test",
    OUTFILE: path.join(work, "writer.exe"),
    UNINSTALLER: path.join(work, "uninstall.exe"),
    HIVE: path.join(work, "registry.dat"),
    REPORT: path.join(work, "report.ini"),
    HOOKS: path.join(work, "hooks.nsh"),
    PACKAGEDFILES: path.join(work, "packaged.nsh"),
    RECORDEDFOLDER: recordedFolder,
  };
  // Without /REBOOTOK a folder that can't be removed stays, rather than being put on the computer's own
  // list of deletions for its next restart.
  const hooks = (await readFile(hooksPath, "utf8")).replaceAll("/REBOOTOK ", "");
  await writeFile(files.HOOKS, hooks);
  await writeFile(files.PACKAGEDFILES, packagedFilesScript());
  await copyFile(harness, path.join(work, "harness.nsi"));
  await run(makensis, ["/V2", ...Object.entries(files).map(([name, value]) => `/D${name}=${value}`), path.join(work, "harness.nsi")]);
  await run(files.OUTFILE, ["/S"]);
  // _?= runs it in place, so this waits for it; it must be last and unquoted, even with spaces.
  const result = await run(files.UNINSTALLER, [`/S _?=${installed}`], { windowsVerbatimArguments: true })
    .catch((error) => error);
  // 2: the packaged wgsextractd.exe here isn't a program, so the hooks report its cleanup as failed.
  assert.equal(result.code, 2, result.message);
  const report = await readFile(files.REPORT, "utf8");
  return Object.fromEntries([...report.matchAll(/^(\w+)=(\w+)\r?$/gm)].map((match) => [match[1], match[2]]));
}

async function fixture(t) {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-nsis-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const installed = path.join(root, "My Apps", "WGSExtract");
  for (const name of packaged) await put(installed, name);
  const elsewhere = path.join(root, "elsewhere");
  await put(elsewhere, "genome.vcf", "the user's own file");
  return { root, installed, elsewhere };
}

test("issue #2999: uninstalling removes earlier versions' UI files and its own registration, and nothing behind a link", { skip }, async (t) => {
  const { root, installed, elsewhere } = await fixture(t);
  for (const name of seven) await put(installed, `app/dist/next/assets/${name}.js`);
  await put(installed, "app/dist/next/earlier-folder/part.js");
  await put(installed, "examples/EmbeddedBundle/pages/yfull.json");
  await symlink(elsewhere, path.join(installed, "app/dist/next/linked"), "junction");

  const keys = await uninstall(root, installed);

  assert.equal(existsSync(installed), false, existsSync(installed) ? readdirSync(installed, { recursive: true }).join("\n") : "");
  assert.deepEqual(keys, { uninstallEntry: "gone", installFolder: "gone", otherProduct: "kept" });
  assert.equal(await readFile(path.join(elsewhere, "genome.vcf"), "utf8"), "the user's own file");
});

for (const link of ["app", "app/dist"]) {
  test(`issue #2999: uninstalling keeps files the package didn't put there, those behind ${link} as a link, and another copy's registration`, { skip }, async (t) => {
    const { root, installed, elsewhere } = await fixture(t);
    await put(elsewhere, "dist/genome.vcf", "the user's own file");
    await rm(path.join(installed, link), { recursive: true });
    await symlink(elsewhere, path.join(installed, link), "junction");
    const own = ["notes.txt", "resources/mine.txt", "examples/EmbeddedBundle/config.toml"];
    if (link !== "app") own.push("app/notes.txt");
    for (const name of own) await put(installed, name);

    const keys = await uninstall(root, installed, { recordedFolder: path.join(root, "another copy") });

    for (const name of own) assert.equal(await readFile(path.join(installed, name), "utf8"), name);
    for (const name of ["genome.vcf", "dist/genome.vcf"]) {
      assert.equal(await readFile(path.join(elsewhere, name), "utf8"), "the user's own file");
    }
    assert.equal(existsSync(path.join(installed, "wgsextract-gui.exe")), false);
    assert.deepEqual(keys, { uninstallEntry: "gone", installFolder: "kept", otherProduct: "kept" });
  });
}
