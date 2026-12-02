import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmod, mkdir, mkdtemp, readdir, readFile, realpath, rm, stat, symlink, truncate, writeFile } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { crc32, deflateRawSync, gzipSync } from "node:zlib";

const { bundleArchiveFormat, extractBundleArchive, safeEntryPath } = await import("../dist/web/src/server/bundle-archive.js");

const MANIFEST = JSON.stringify({ id: "archived", displayName: "Archived", summary: "From an archive." });
const SCRIPT = "#!/bin/sh\necho ok\n";

function tarHeader(name, size, type = "0", mode = 0o644) {
  const header = Buffer.alloc(512);
  header.write(name, 0, 100, "utf8");
  header.write(`${mode.toString(8).padStart(7, "0")}\0`, 100);
  header.write(`${size.toString(8).padStart(11, "0")}\0`, 124);
  header.write(type, 156);
  header.write("ustar\0", 257);
  header.fill(" ", 148, 156);
  let sum = 0;
  for (const byte of header) sum += byte;
  header.write(`${sum.toString(8).padStart(6, "0")}\0 `, 148);
  return header;
}

function tarArchive(files) {
  const blocks = [];
  for (const [name, content, mode] of files) {
    const data = Buffer.from(content);
    blocks.push(tarHeader(name, data.length, "0", mode), data, Buffer.alloc((512 - (data.length % 512)) % 512));
  }
  blocks.push(Buffer.alloc(1024));
  return Buffer.concat(blocks);
}

function zipArchive(files) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const [index, [name, content, mode]] of files.entries()) {
    const data = Buffer.from(content);
    const deflate = index % 2 === 0;
    const stored = deflate ? deflateRawSync(data) : data;
    const nameBytes = Buffer.from(name);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(deflate ? 8 : 0, 8);
    local.writeUInt32LE(crc32(data), 14);
    local.writeUInt32LE(stored.length, 18);
    local.writeUInt32LE(data.length, 22);
    local.writeUInt16LE(nameBytes.length, 26);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(0x031e, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(deflate ? 8 : 0, 10);
    central.writeUInt32LE(crc32(data), 16);
    central.writeUInt32LE(stored.length, 20);
    central.writeUInt32LE(data.length, 24);
    central.writeUInt16LE(nameBytes.length, 28);
    central.writeUInt32LE(((mode ?? 0o644) << 16) >>> 0, 38);
    central.writeUInt32LE(offset, 42);
    locals.push(local, nameBytes, stored);
    centrals.push(central, nameBytes);
    offset += local.length + nameBytes.length + stored.length;
  }
  const centralDirectory = Buffer.concat(centrals);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(files.length, 8);
  end.writeUInt16LE(files.length, 10);
  end.writeUInt32LE(centralDirectory.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, centralDirectory, end]);
}

async function withTempDir(run) {
  const parent = process.platform === "win32" ? homedir() : tmpdir();
  const directory = await mkdtemp(path.join(await realpath(parent), "wgsextract-gui-archive-"));
  try {
    await run(directory);
  }
  finally {
    await rm(directory, { recursive: true, force: true });
  }
}

const BUNDLE_FILES = [
  ["bundle/manifest.json", MANIFEST],
  ["bundle/scripts/run.sh", SCRIPT, 0o755],
];

test("recognizes bundle archive formats by extension", () => {
  assert.equal(bundleArchiveFormat("b.ZIP"), "zip");
  assert.equal(bundleArchiveFormat("b.tar"), "tar");
  assert.equal(bundleArchiveFormat("b.tar.gz"), "tgz");
  assert.equal(bundleArchiveFormat("b.tgz"), "tgz");
  assert.equal(bundleArchiveFormat("manifest.json.gz"), "gzipManifest");
  assert.equal(bundleArchiveFormat("b.txt"), null);
});

for (const [format, build] of [
  ["zip", (files) => zipArchive(files)],
  ["tar", (files) => tarArchive(files)],
  ["tgz", (files) => gzipSync(tarArchive(files))],
]) {
  test(`extracts a ${format} bundle with a single top-level folder`, async () => {
    await withTempDir(async (directory) => {
      const archive = path.join(directory, `bundle.${format}`);
      await writeFile(archive, build(BUNDLE_FILES));

      const root = await extractBundleArchive(archive, format, path.join(directory, "cache"));

      assert.equal(path.basename(root), "bundle");
      assert.equal(await readFile(path.join(root, "manifest.json"), "utf8"), MANIFEST);
      assert.equal(await readFile(path.join(root, "scripts", "run.sh"), "utf8"), SCRIPT);
      if (process.platform !== "win32") {
        assert.equal((await stat(path.join(root, "scripts", "run.sh"))).mode & 0o111, 0o111);
      }
    });
  });
}

test("extracts a gzipped manifest and reuses the cached extraction", async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "manifest.json.gz");
    await writeFile(archive, gzipSync(MANIFEST));
    const cache = path.join(directory, "cache");

    const root = await extractBundleArchive(archive, "gzipManifest", cache);
    await writeFile(path.join(root, "marker"), "kept");
    const again = await extractBundleArchive(archive, "gzipManifest", cache);

    assert.equal(again, root);
    assert.equal(await readFile(path.join(again, "marker"), "utf8"), "kept");
  });
});

test("bundle cache and cached extraction are private on POSIX (#1902)", { skip: process.platform === "win32" }, async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "manifest.json.gz");
    await writeFile(archive, gzipSync(MANIFEST));
    const cache = path.join(directory, "cache");

    const root = await extractBundleArchive(archive, "gzipManifest", cache);
    assert.equal((await stat(cache)).mode & 0o777, 0o700);
    assert.equal((await stat(root)).mode & 0o777, 0o700);

    // On Linux the setgid bit can be inherited from a parent without granting group access.
    await chmod(cache, 0o2700);
    await chmod(root, 0o2700);
    assert.equal((await stat(cache)).mode & 0o2777, 0o2700);
    assert.equal(await extractBundleArchive(archive, "gzipManifest", cache), root);

    await chmod(cache, 0o755);
    await assert.rejects(() => extractBundleArchive(archive, "gzipManifest", cache), /private/);
  });
});

test("Windows rejects a cached bundle with a nonprivate ACL (#1902)", { skip: process.platform !== "win32" }, async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "manifest.json.gz");
    const cache = path.join(directory, "cache");
    await writeFile(archive, gzipSync(MANIFEST));
    const root = await extractBundleArchive(archive, "gzipManifest", cache);

    execFileSync("icacls.exe", [path.join(root, "manifest.json"), "/grant", "*S-1-1-0:(RX)"]);
    await assert.rejects(() => extractBundleArchive(archive, "gzipManifest", cache), /cache directory.*untrusted access rule/);
  });
});

test("macOS rejects an ACL grant on an otherwise private cache (#1902)", { skip: process.platform !== "darwin" }, async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "manifest.json.gz");
    const cache = path.join(directory, "cache");
    await writeFile(archive, gzipSync(MANIFEST));
    await extractBundleArchive(archive, "gzipManifest", cache);

    execFileSync("/bin/chmod", ["+a", "everyone allow search", cache]);
    assert.equal((await stat(cache)).mode & 0o777, 0o700);
    await assert.rejects(() => extractBundleArchive(archive, "gzipManifest", cache), /extended ACL grant/);
  });
});

test("rejects links at both bundle cache directory levels (#1902)", async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "manifest.json.gz");
    await writeFile(archive, gzipSync(MANIFEST));
    const cache = path.join(directory, "cache");
    const root = await extractBundleArchive(archive, "gzipManifest", cache);

    const cacheLink = path.join(directory, "cache-link");
    await symlink(cache, cacheLink, "junction");
    await assert.rejects(() => extractBundleArchive(archive, "gzipManifest", cacheLink), /cache directory/);

    const unrelated = path.join(directory, "unrelated");
    await mkdir(unrelated);
    await rm(root, { recursive: true });
    await symlink(unrelated, root, "junction");
    await assert.rejects(() => extractBundleArchive(archive, "gzipManifest", cache), /cache directory/);
    assert.deepEqual(await readdir(unrelated), []);
  });
});

test("rejects oversized archive input (#1902)", async () => {
  await withTempDir(async (directory) => {
    const cache = path.join(directory, "cache");
    const archive = path.join(directory, "bundle.tar");
    await writeFile(archive, tarArchive([["manifest.json", MANIFEST]]));
    await truncate(archive, 64 * 1024 * 1024 + 1);
    await assert.rejects(() => extractBundleArchive(archive, "tar", cache), /size limit/);
  });
});

test("rejects overpopulated archives without publishing a cache entry (#1902)", async () => {
  await withTempDir(async (directory) => {
    const cache = path.join(directory, "cache");
    const archive = path.join(directory, "bundle.tar");
    const files = Array.from({ length: 4096 }, (_, index) => [`data/${index}.txt`, ""]);
    await writeFile(archive, tarArchive([["manifest.json", MANIFEST], ...files]));
    await assert.rejects(() => extractBundleArchive(archive, "tar", cache), /too many entries/);
    assert.deepEqual(await readdir(cache), []);
  });
});

test("rejects archive entries that escape the bundle", async () => {
  assert.throws(() => safeEntryPath("/dest", "../evil.sh"), /escapes the bundle/);
  assert.throws(() => safeEntryPath("/dest", "/etc/passwd"), /escapes the bundle/);
  assert.throws(() => safeEntryPath("/dest", "C:\\evil.exe"), /escapes the bundle/);
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "evil.zip");
    await writeFile(archive, zipArchive([["manifest.json", MANIFEST], ["../evil.sh", SCRIPT]]));
    await assert.rejects(() => extractBundleArchive(archive, "zip", path.join(directory, "cache")), /escapes the bundle/);
  });
});

test("ignores macOS metadata beside the bundle folder", async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "bundle.zip");
    await writeFile(archive, zipArchive([...BUNDLE_FILES, ["__MACOSX/bundle/._manifest.json", "meta"]]));

    const root = await extractBundleArchive(archive, "zip", path.join(directory, "cache"));

    assert.equal(path.basename(root), "bundle");
  });
});

test("rejects truncated tar archives", async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "cut.tar");
    const whole = tarArchive([...BUNDLE_FILES, ["bundle/data.bin", "x".repeat(2000)]]);
    await writeFile(archive, whole.subarray(0, whole.length - 1024 - 1024));
    const cache = path.join(directory, "cache");
    await assert.rejects(() => extractBundleArchive(archive, "tar", cache), /truncated/);
    assert.deepEqual(await readdir(cache), []);
  });
});

test("rejects archives without a manifest", async () => {
  await withTempDir(async (directory) => {
    const archive = path.join(directory, "empty.tar");
    await writeFile(archive, tarArchive([["a/readme.txt", "hi"], ["b/readme.txt", "hi"]]));
    await assert.rejects(() => extractBundleArchive(archive, "tar", path.join(directory, "cache")), /no manifest\.json/);
  });
});

test("bundle source resolver extracts into a private user cache, not temp (#1902)", async (t) => {
  try {
    execFileSync("tar", ["--version"], { stdio: "ignore" });
  }
  catch {
    t.skip("tar is not installed");
    return;
  }
  await withTempDir(async (directory) => {
    await mkdir(path.join(directory, "src", "my-bundle", "scripts"), { recursive: true });
    await writeFile(path.join(directory, "src", "my-bundle", "manifest.json"), MANIFEST);
    await writeFile(path.join(directory, "src", "my-bundle", "scripts", "run.sh"), SCRIPT);
    const archive = path.join(directory, "my-bundle.tgz");
    // Relative paths: MSYS tar, first on PATH in Git hook shells, reads C:\... as a remote host.
    execFileSync("tar", ["-czf", path.basename(archive), "-C", "src", "my-bundle"], { cwd: directory });

    const home = path.join(directory, "home");
    const homeLink = path.join(directory, "home-link");
    const appData = path.join(home, "app-data");
    const temp = path.join(directory, "temp");
    await mkdir(home, { mode: 0o700 });
    await symlink(home, homeLink, "junction");
    await mkdir(appData);
    if (process.platform !== "win32") await chmod(appData, 0o775);
    await mkdir(temp);
    const loader = new URL("../dist/web/src/server/bundle-loader.js", import.meta.url);
    const root = execFileSync(process.execPath, ["--input-type=module", "-e", `
      import { resolveBundleSourceRoot } from ${JSON.stringify(loader.href)};
      console.log(await resolveBundleSourceRoot(process.argv[1]));
    `, archive], {
      encoding: "utf8",
      env: {
        ...process.env, HOME: homeLink, USERPROFILE: homeLink, LOCALAPPDATA: appData, XDG_DATA_HOME: appData,
        TMPDIR: temp, TMP: temp, TEMP: temp,
      },
    }).trim();
    const support = process.platform === "win32" ? appData : home;

    assert.ok(root.startsWith(support + path.sep));
    assert.equal(path.basename(root), "my-bundle");
    assert.equal(await readFile(path.join(root, "manifest.json"), "utf8"), MANIFEST);
  });
});
