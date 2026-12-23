import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { earlierReleasesPath, packagedFiles, packageFoldersScript, packageListName, packageListText } from "../scripts/package-files.mjs";

const digest = (text) => createHash("sha256").update(text).digest("hex");

test("issue #2999: a Windows package lists the files that its resources install, and every folder of theirs", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-gui-package-files-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  await mkdir(path.join(root, "dist/next/assets"), { recursive: true });
  await writeFile(path.join(root, "dist/next/assets/index-1.js"), "script");
  await writeFile(path.join(root, "branding.json"), "{}");

  const files = await packagedFiles({ dist: "app/dist", "branding.json": "branding.json" }, root);

  assert.deepEqual(files, { "app/dist/next/assets/index-1.js": digest("script"), "branding.json": digest("{}") });
  const text = packageListText(files);
  assert.equal(text, `${digest("script")}  app/dist/next/assets/index-1.js\n${digest("{}")}  branding.json\n`);
  assert.equal(packageListName("1.2.3", text), `1.2.3-${digest(text).slice(0, 16)}.txt`);
  assert.deepEqual(packageFoldersScript(Object.keys(files)).trim().split("\n"), [
    '!insertmacro UnlinkFolder "app"',
    '!insertmacro UnlinkFolder "app\\dist"',
    '!insertmacro UnlinkFolder "app\\dist\\next"',
    '!insertmacro UnlinkFolder "app\\dist\\next\\assets"',
  ]);
});

test("issue #2999: the earlier releases' list has only digests with plain paths in the app's own folders", async () => {
  const lines = (await readFile(earlierReleasesPath, "utf8")).trimEnd().split(/\r?\n/).filter((line) => !line.startsWith("#"));

  assert.ok(lines.length > 1000);
  for (const line of lines) assert.match(line, /^[0-9a-f]{64} {2}(branding\.json|(app|examples|node|policy|resources)(\/[\w.-]+)+)$/);
  assert.deepEqual(lines.filter((line) => /(^|\/)\.\.?(\/|$)/.test(line)), []);
  // One of the hashed scripts that only earlier releases had.
  assert.ok(lines.some((line) => /app\/dist\/next\/assets\/index-[\w-]{8}\.js$/.test(line)));
});
