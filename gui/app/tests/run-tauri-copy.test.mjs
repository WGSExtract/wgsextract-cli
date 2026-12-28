import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { copyGitFiltered } from "../scripts/run-tauri.mjs";

test("#3159 item 49: packaging preserves git-quoted and whitespace filenames", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "tauri-copy-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  execFileSync("git", ["init", "-q", root]);
  const source = path.join(root, "bundle");
  const target = path.join(root, "packaged");
  await mkdir(source);
  const names = ["café.txt", "with spaces.txt",
    ...(process.platform === "win32" ? [] : ['quote".txt', "line\nbreak.txt", " trailing "])];
  for (const name of names) await writeFile(path.join(source, name), name);
  execFileSync("git", ["-C", root, "add", "bundle"]);
  assert.equal(await copyGitFiltered(source, target, root), true);
  for (const name of names) assert.equal(await readFile(path.join(target, name), "utf8"), name);
});
