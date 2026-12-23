import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { existsSync, readdirSync } from "node:fs";
import { copyFile, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { PACKAGE_FILES_DIR, packageFoldersScript, packageListName, packageListText } from "../scripts/package-files.mjs";
import { ensureWgsextractd } from "../scripts/wgsextractd-bin.mjs";
import { findExecutableOnPath } from "./support/path-lookup.mjs";

const run = promisify(execFile);
const hooksPath = fileURLToPath(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url));
const harness = fileURLToPath(new URL("./support/nsis-uninstall-harness.nsi", import.meta.url));
const answerNo = fileURLToPath(new URL("./support/answer-no.ps1", import.meta.url));
const holdFolder = fileURLToPath(new URL("./support/hold-folder.ps1", import.meta.url));
const makensis = process.platform === "win32" ? findMakensis() : null;
const skip = !makensis && "needs Windows and NSIS (makensis on PATH or in Program Files)";
const title = "WGSExtract hooks test";
const workspaceMarker = "WGS Extract users workspace\n";

// The files of the package being uninstalled, which Tauri's uninstaller deletes by name.
const packaged = {
  "app/dist/next/index.html": "page",
  "app/dist/next/assets/index-C4rrent1.js": "current",
  "app/web/index.html": "classic page",
  "branding.json": "{}",
  "examples/EmbeddedBundle/manifest.json": '{ "id": "hooks-test", "displayName": "Hooks test", "defaultUsersWorkspace": "~/hooks-test", "pages": [] }',
  "examples/EmbeddedBundle/pages/library.json": "{}",
  "resources/strings.en.toml": "",
};
const seven = ["About-Bd8gXyCJ", "Ancestry-xOCyUgV1", "Avatar-CjA9CIog", "Convert-Did3q766", "index-Aq2mPz0L", "Library-9fKx_21b", "Setup-DmN3-kQe"]
  .map((name) => `app/dist/next/assets/${name}.js`);
// The files of an earlier package: some that this one doesn't have, and one that it replaced.
const earlier = {
  ...Object.fromEntries([...seven, "app/dist/next/earlier-folder/part.js", "examples/EmbeddedBundle/pages/yfull.json", "node/node.exe"]
    .map((name) => [name, `earlier ${name}`])),
  "app/dist/next/index.html": "earlier page",
};

function findMakensis() {
  const installed = path.join(process.env["ProgramFiles(x86)"] ?? "", "NSIS", "makensis.exe");
  return findExecutableOnPath("makensis", { directExec: true }) ?? (existsSync(installed) ? installed : null);
}

async function put(root, name, contents) {
  const file = path.join(root, name);
  await mkdir(path.dirname(file), { recursive: true });
  await writeFile(file, contents);
}

/** The list of its files that a package installs, as scripts/package-files.mjs writes it: [path, text]. */
function fileList(label, files) {
  const digests = Object.fromEntries(Object.entries(files)
    .map(([name, contents]) => [name, createHash("sha256").update(contents).digest("hex")]));
  const text = packageListText(digests);
  return [`${PACKAGE_FILES_DIR}/${packageListName(label, text)}`, text];
}

/** Tauri's uninstall section for the package: each file by name, then each folder that is then empty. */
function packagedFilesScript(names) {
  const folders = new Set();
  for (const file of names) {
    for (let folder = path.posix.dirname(file); folder !== "."; folder = path.posix.dirname(folder)) folders.add(folder);
  }
  const deepestFirst = [...folders].sort((left, right) => right.split("/").length - left.split("/").length);
  const nsisPath = (name) => `"$INSTDIR\\${name.replaceAll("/", "\\")}"`;
  return [
    ...names.map((name) => `Delete ${nsisPath(name)}`),
    ...deepestFirst.map((name) => `RMDir ${nsisPath(name)}`),
    'RMDir "$INSTDIR"',
  ].join("\r\n");
}

/** The package installed over the earlier one, with the user's workspace in that folder of it, or elsewhere. */
async function fixture(t, workspace) {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-nsis-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const installed = path.join(root, "My Apps", "WGSExtract");
  const [list, listText] = fileList("2.0.0", packaged);
  const [earlierList, earlierListText] = fileList("1.0.0", earlier);
  const files = { ...earlier, ...packaged, [earlierList]: earlierListText, [list]: listText, "wgsextract-gui.exe": "" };
  for (const [name, contents] of Object.entries(files)) await put(installed, name, contents);
  await copyFile(ensureWgsextractd(), path.join(installed, "wgsextractd.exe"));

  const home = path.join(root, "home");
  const local = path.join(home, "local");
  const users = workspace ? path.join(installed, workspace) : path.join(home, "workspace");
  await put(local, "WGSExtract-gui/settings.json", JSON.stringify({ usersWorkspaces: { "hooks-test": users } }));
  await put(users, ".users-workspace", workspaceMarker);
  await put(users, "mygenomes/sample.vcf", "the user's genome");
  const env = { ...process.env, HOME: home, USERPROFILE: home, LOCALAPPDATA: local, APPDATA: path.join(home, "roaming") };
  return { root, installed, users, env, names: [...Object.keys(packaged), list, "wgsextract-gui.exe", "wgsextractd.exe"] };
}

/**
 * Uninstalls the app with the real hooks and wgsextractd, and the registry in a private file under root.
 * mode: "silent", "update" (as an installer removes another copy), or "no" (asked about the workspace, answered No).
 */
async function uninstall({ root, installed, names, env }, { mode = "silent", recordedFolder = installed } = {}) {
  const work = path.join(root, "work");
  const files = {
    PRODUCTNAME: title,
    OUTFILE: path.join(work, "writer.exe"),
    UNINSTALLER: path.join(work, "uninstall.exe"),
    HIVE: path.join(work, "registry.dat"),
    REPORT: path.join(work, "report.ini"),
    HOOKS: path.join(work, "hooks.nsh"),
    PACKAGEDFILES: path.join(work, "packaged.nsh"),
    RECORDEDFOLDER: recordedFolder,
    UPDATEMODE: mode === "update" ? "1" : "0",
  };
  // Without /REBOOTOK a folder that can't be removed stays, rather than being put on the computer's own
  // list of deletions for its next restart.
  await put(work, "hooks.nsh", (await readFile(hooksPath, "utf8")).replaceAll("/REBOOTOK ", ""));
  await put(work, "resources/package-folders.nsh", packageFoldersScript(names));
  await put(work, "packaged.nsh", packagedFilesScript(names));
  await copyFile(harness, path.join(work, "harness.nsi"));
  await run(makensis, ["/V2", ...Object.entries(files).map(([name, value]) => `/D${name}=${value}`), path.join(work, "harness.nsi")]);
  await run(files.OUTFILE, ["/S"]);
  // _?= runs it in place, so this waits for it; it must be last and unquoted, even with spaces.
  const uninstalled = run(files.UNINSTALLER, [`${mode === "no" ? "" : "/S "}_?=${installed}`], { env, windowsVerbatimArguments: true, timeout: 90_000 })
    .catch((error) => error);
  if (mode === "no") {
    const { stdout } = await run("powershell", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", answerNo, "-Title", `${title} Uninstall`]);
    assert.match(stdout, /answered/);
  }
  const { code = 0 } = await uninstalled;
  const report = await readFile(files.REPORT, "utf8").catch(() => "");
  return { code, keys: Object.fromEntries([...report.matchAll(/^(\w+)=(\w+)\r?$/gm)].map((match) => [match[1], match[2]])) };
}

function filesIn(folder) {
  return readdirSync(folder, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => path.relative(folder, path.join(entry.parentPath, entry.name)).replaceAll("\\", "/"))
    .sort();
}

test("issue #2999: uninstalling removes earlier versions' files and its own registration", { skip }, async (t) => {
  const installation = await fixture(t);
  const { installed, users } = installation;

  const { code, keys } = await uninstall(installation);

  assert.equal(code, 0);
  assert.equal(existsSync(installed), false, existsSync(installed) ? filesIn(installed).join("\n") : "");
  assert.deepEqual(keys, { uninstallEntry: "gone", installFolder: "gone", otherProduct: "kept" });
  assert.deepEqual(filesIn(users), [".users-workspace", "mygenomes/sample.vcf"]);
});

for (const mode of ["silent", "update", "no"]) {
  test(`issue #2999: uninstalling keeps a workspace and other files in the app's folders (${mode})`, { skip }, async (t) => {
    const installation = await fixture(t, "app/dist/MyGenomes");
    const { root, installed } = installation;
    const own = {
      "app/dist/MyGenomes/.users-workspace": workspaceMarker,
      "app/dist/MyGenomes/mygenomes/sample.vcf": "the user's genome",
      "app/dist/next/assets/notes.txt": "mine",
      "app/web/site/index.html": "classic page",
      "examples/EmbeddedBundle/pages/mine.json": "mine",
      "notes.txt": "mine",
      // An earlier version's name, but not its contents.
      [seven[0]]: "changed by the user",
    };
    for (const [name, contents] of Object.entries(own)) await put(installed, name, contents);

    const { code, keys } = await uninstall(installation, { mode, recordedFolder: path.join(root, "another copy") });

    assert.equal(code, 0);
    assert.deepEqual(filesIn(installed), Object.keys(own).sort());
    for (const [name, contents] of Object.entries(own)) {
      assert.equal(await readFile(path.join(installed, name), "utf8"), contents, name);
    }
    assert.deepEqual(keys, { uninstallEntry: "gone", installFolder: "kept", otherProduct: "kept" });
  });
}

for (const link of ["app", "app/web", "examples/EmbeddedBundle/pages"]) {
  test(`issue #2999: uninstalling removes ${link} as a junction, and nothing it points to`, { skip }, async (t) => {
    const installation = await fixture(t);
    const { root, installed } = installation;
    const site = path.join(root, "site");
    for (const [name, contents] of Object.entries({ ...earlier, ...packaged })) {
      if (name.startsWith(`${link}/`)) await put(site, name.slice(link.length + 1), contents);
    }
    await put(site, "genome.vcf", "the user's genome");
    const before = filesIn(site);
    await rm(path.join(installed, link), { recursive: true });
    await symlink(site, path.join(installed, link), "junction");

    const { code } = await uninstall(installation);

    assert.equal(code, 0);
    assert.deepEqual(filesIn(site), before);
    assert.equal(existsSync(installed), false);
  });
}

test("issue #2999: uninstalling stops before it deletes through a junction it can't remove", { skip }, async (t) => {
  const installation = await fixture(t);
  const { root, installed } = installation;
  const site = path.join(root, "site");
  await put(site, "index.html", "another page");
  const link = path.join(installed, "app", "web");
  await rm(link, { recursive: true });
  await symlink(site, link, "junction");
  const holder = spawn("powershell", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", holdFolder, "-Path", link], { stdio: ["pipe", "pipe", "inherit"] });
  const [held] = await Promise.race([once(holder.stdout, "data"), once(holder, "exit")]);
  let result;
  try {
    assert.match(String(held), /held/);
    result = await uninstall(installation);
  } finally {
    holder.stdin.end();
    if (holder.exitCode === null) await once(holder, "exit");
  }

  assert.equal(result.code, 2);
  assert.equal(await readFile(path.join(site, "index.html"), "utf8"), "another page");
  assert.equal(await readFile(path.join(installed, "app/dist/next/index.html"), "utf8"), "page");
});
