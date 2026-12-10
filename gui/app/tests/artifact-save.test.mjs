import assert from "node:assert/strict";
import { mkdir, mkdtemp, readdir, realpath, readFile, rename, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { Readable } from "node:stream";
import test from "node:test";

const { saveArtifact } = await import("../dist/web/src/server/artifact-save.js");

test("#2603: saveArtifact refuses a parent replaced between the destination check and open", async (t) => {
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-save-race-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const root = await realpath(temp);
  const folder = path.join(root, "allowed");
  const moved = path.join(root, "moved");
  const outside = path.join(root, "outside");
  await mkdir(folder);
  await mkdir(outside);
  const source = Readable.from(["must not be copied"]);
  t.after(() => source.destroy());

  await assert.rejects(saveArtifact(path.join(folder, "artifact.html"), source, AbortSignal.timeout(5_000), true, {
    beforeOpen: async () => {
      await rename(folder, moved);
      await symlink(outside, folder, "junction");
    },
  }), { status: 403, message: /destination changed/ });
  assert.equal(source.readableDidRead, false);
  assert.deepEqual(await readdir(outside), []);
  assert.deepEqual(await readdir(moved), []);
});


test("#2603: saveArtifact publishes without hard links and refuses an occupied final path", async (t) => {
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-save-no-links-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const folder = await realpath(temp);
  const signal = AbortSignal.timeout(5_000);
  const unsupported = () => Object.assign(new Error("Hard links are not supported"), { code: "ENOTSUP" });
  const destination = path.join(folder, "artifact.html");
  await saveArtifact(destination, Readable.from(["complete new file"]), signal, true, {
    publishLink: async () => { throw unsupported(); },
  });
  assert.equal(await readFile(destination, "utf8"), "complete new file");

  const occupied = path.join(folder, "occupied.html");
  await assert.rejects(saveArtifact(occupied, Readable.from(["must not overwrite"]), signal, true, {
    publishLink: async () => {
      await writeFile(occupied, "original file");
      throw unsupported();
    },
  }), { status: 409, code: "save_destination_exists" });
  assert.equal(await readFile(occupied, "utf8"), "original file");
  assert.deepEqual((await readdir(folder)).sort(), ["artifact.html", "occupied.html"]);
});
