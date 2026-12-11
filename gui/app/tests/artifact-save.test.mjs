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

const unsupportedLink = () => Object.assign(new Error("Hard links are not supported"), { code: "ENOTSUP" });

test("#2603: saveArtifact publishes without hard links and refuses an occupied final path", async (t) => {
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-save-no-links-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const folder = await realpath(temp);
  const signal = AbortSignal.timeout(5_000);
  const destination = path.join(folder, "artifact.html");
  await saveArtifact(destination, Readable.from(["complete new file"]), signal, true, {
    publishLink: async () => { throw unsupportedLink(); },
  });
  assert.equal(await readFile(destination, "utf8"), "complete new file");

  const occupied = path.join(folder, "occupied.html");
  await assert.rejects(saveArtifact(occupied, Readable.from(["must not overwrite"]), signal, true, {
    publishLink: async () => {
      await writeFile(occupied, "original file");
      throw unsupportedLink();
    },
  }), { status: 409, code: "save_destination_exists" });
  assert.equal(await readFile(occupied, "utf8"), "original file");
  assert.deepEqual((await readdir(folder)).sort(), ["artifact.html", "occupied.html"]);
});

test("#2603: saveArtifact publishes one concurrent save to the same path and recovers after the conflict", { timeout: 5_000 }, async (t) => {
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-save-concurrent-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const folder = await realpath(temp);
  const destination = path.join(folder, "artifact.html");
  const signal = AbortSignal.timeout(5_000);
  const publishing = Promise.withResolvers();
  const competitorCheckedDestination = Promise.withResolvers();
  const publishLink = async () => { throw unsupportedLink(); };
  const first = saveArtifact(destination, Readable.from(["first copy"]), signal, true, {
    publishLink: async () => {
      publishing.resolve();
      await competitorCheckedDestination.promise;
      await publishLink();
    },
  });
  // Let both saves pass the initial absence check before either publishes.
  const second = Promise.race([publishing.promise, first]).then(() => saveArtifact(
    destination, Readable.from(["second copy"]), signal, true, {
      beforeOpen: async () => competitorCheckedDestination.resolve(),
      publishLink,
    },
  )).finally(competitorCheckedDestination.resolve);

  const [winner, loser] = await Promise.allSettled([first, second]);
  assert.equal(winner.status, "fulfilled");
  assert.equal(loser.status, "rejected");
  assert.equal(loser.reason.status, 409);
  assert.equal(loser.reason.code, "save_destination_exists");
  assert.equal(await readFile(destination, "utf8"), "first copy");

  const later = path.join(folder, "later.html");
  await saveArtifact(later, Readable.from(["later copy"]), signal, true, { publishLink });
  assert.equal(await readFile(later, "utf8"), "later copy");
  assert.deepEqual((await readdir(folder)).sort(), ["artifact.html", "later.html"]);
});
