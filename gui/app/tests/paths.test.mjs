import assert from "node:assert/strict";
import { mkdir, mkdtemp, realpath, rm, symlink } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

const { expandPathTokens, parseArgs } = await import("../dist/web/src/server/paths.js");
const { macCloudStorageAliases } = await import("../dist/web/src/server/storage-paths.js");

test("#1727 macOS finds a local iCloud Desktop alias without following it", {skip: process.platform === "win32"}, async () => {
  const home = await realpath(await mkdtemp(path.join(tmpdir(), "gfc-storage-")));
  const localMounts = "/dev/disk1 on / (apfs, local)";
  try {
    await symlink(path.join(home, "Library/Mobile Documents/com~apple~CloudDocs/Desktop"), path.join(home, "Desktop"), "dir");
    await mkdir(path.join(home, "Documents"));
    assert.deepEqual(await macCloudStorageAliases(home, localMounts), [path.join(home, "Desktop")]);
    assert.deepEqual(await macCloudStorageAliases(home, `${localMounts}\n//host/share on ${home} (smbfs, nodev)`), []);
  } finally {
    await rm(home, {recursive: true, force: true});
  }
});

test("path token expansion preserves unset environment variables", () => {
  const key = "WGSEXTRACT_GUI_MISSING_TEST_PATH_TOKEN";
  const previous = process.env[key];
  try {
    delete process.env[key];
    assert.equal(
      expandPathTokens(`\${${key}}/output`, "/bundle"),
      `\${${key}}/output`,
    );
  } finally {
    if (previous === undefined) {
      delete process.env[key];
    } else {
      process.env[key] = previous;
    }
  }
});

test("path token expansion resolves set environment variables", () => {
  const key = "WGSEXTRACT_GUI_SET_TEST_PATH_TOKEN";
  const previous = process.env[key];
  try {
    process.env[key] = "/resolved";
    assert.equal(
      expandPathTokens(`\${${key}}/output`, "/bundle"),
      "/resolved/output",
    );
  } finally {
    if (previous === undefined) {
      delete process.env[key];
    } else {
      process.env[key] = previous;
    }
  }
});

test("path token expansion exposes bundle workspace file URLs", () => {
  const workspace = path.resolve("tmp", "bundle workspace");

  assert.equal(
    expandPathTokens("{{bundleWorkspaceFileURL}}/fixture.txt", workspace),
    `${pathToFileURL(workspace).href}/fixture.txt`,
  );
});

test("path token expansion normalizes token path separators on Windows", (t) => {
  if (process.platform !== "win32") {
    t.skip("Windows path separator behavior is platform-specific.");
    return;
  }

  assert.equal(
    expandPathTokens("{{bundleWorkspace}}/reference/genomes/hg19.fa.gz", "C:\\bundle\\workspace"),
    path.join("C:\\bundle\\workspace", "reference", "genomes", "hg19.fa.gz"),
  );
});

test("Windows app data lives under LOCALAPPDATA, not a POSIX-style ~/.local/share", { skip: process.platform !== "win32" && "Windows-only" }, async () => {
  const { applicationSupportDirectory } = await import("../dist/web/src/server/paths.js");
  const previous = process.env.LOCALAPPDATA;
  process.env.LOCALAPPDATA = "C:\\Users\\me\\AppData\\Local";
  try {
    assert.equal(applicationSupportDirectory(), "C:\\Users\\me\\AppData\\Local");
  } finally {
    process.env.LOCALAPPDATA = previous;
  }
});

test("--port rejects values that are not a port from 0 to 65535 (#527)", () => {
  for (const value of ["banana", "-1", "65536", "80.5", "1e3", " 80", "+80", "0x50"]) {
    assert.throws(() => parseArgs(["--port", value]), /--port.*0 to 65535/, `--port ${JSON.stringify(value)}`);
  }
});

test("--port accepts the boundary ports 0 and 65535 (#527)", () => {
  assert.equal(parseArgs(["--port", "0"]).port, "0");
  assert.equal(parseArgs(["--port", "65535"]).port, "65535");
});

test("port validation keeps the omitted and missing --port behaviour (#527)", () => {
  assert.equal(parseArgs(["--bundle", "b"]).port, undefined);
  assert.throws(() => parseArgs(["--port"]), /Missing value for --port/);
});

test("{{appData}} and bundle scripts' WGSEXTRACT_GUI_APP_DATA are the app's data folder; a run the installed app did not start uses WGSExtract-gui-dev", async () => {
  const { appSupportDirectory, applicationSupportDirectory, bundleEnvironment } = await import("../dist/web/src/server/paths.js");
  const previous = process.env.WGSEXTRACT_GUI_APP_DATA_NAME;
  delete process.env.WGSEXTRACT_GUI_APP_DATA_NAME;
  try {
    // A checkout's server must not share the installed app's runtime and bundle copy (a dev bundle once replaced
    // the installed 0.8.9 app's pages, which then failed with "wgsextract: command not found").
    const appData = path.join(applicationSupportDirectory(), "WGSExtract-gui-dev");
    assert.equal(appSupportDirectory(), appData);
    assert.equal(expandPathTokens("{{appData}}/runtime/wgsextract-cli/bin/wgsextract", "/bundle"), path.join(appData, "runtime", "wgsextract-cli", "bin", "wgsextract"));
    assert.deepEqual(bundleEnvironment("/bundle"), {
      WGSEXTRACT_GUI_BUNDLE_ROOT: "/bundle",
      WGSEXTRACT_GUI_BUNDLE_WORKSPACE: "/bundle",
      // No users workspace was prepared for it: the bundle workspace stands in.
      WGSEXTRACT_GUI_USERS_WORKSPACE: "/bundle",
      WGSEXTRACT_GUI_APP_DATA: appData,
    });
    // The installed app always names its folder (main.rs).
    process.env.WGSEXTRACT_GUI_APP_DATA_NAME = "WGSExtract-gui";
    assert.equal(appSupportDirectory(), path.join(applicationSupportDirectory(), "WGSExtract-gui"));
    process.env.WGSEXTRACT_GUI_APP_DATA_NAME = "test.app";
    assert.equal(appSupportDirectory(), path.join(applicationSupportDirectory(), "test.app"));
  } finally {
    if (previous === undefined) {
      delete process.env.WGSEXTRACT_GUI_APP_DATA_NAME;
    } else {
      process.env.WGSEXTRACT_GUI_APP_DATA_NAME = previous;
    }
  }
});
