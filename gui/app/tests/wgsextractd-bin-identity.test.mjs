import assert from "node:assert/strict";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import test from "node:test";
import * as binary from "../scripts/wgsextractd-bin.mjs";

// These two native indices collapse to the same JavaScript Number.
test("readBinaryIdentity retains distinct indices above 2^53", (t) => {
  assert.equal(typeof binary.readBinaryIdentity, "function");
  const indices = [9007199254740992n, 9007199254740993n];
  assert.equal(Number(indices[0]), Number(indices[1]));
  t.mock.method(fs, "statSync", (_path, options) => {
    const ino = indices.shift();
    const exact = options?.bigint === true;
    return { isFile: () => true, ino: exact ? ino : Number(ino), dev: exact ? 1n : 1,
      size: exact ? 8n : 8, mtimeNs: 42000000n, mtimeMs: exact ? 42n : 42 };
  });
  syncBuiltinESMExports();
  t.after(() => { t.mock.restoreAll(); syncBuiltinESMExports(); });
  const first = binary.readBinaryIdentity("first");
  const second = binary.readBinaryIdentity("second");
  assert.notEqual(first.ino, second.ino);
  assert.equal(first.ino, 9007199254740992n);
  assert.equal(second.ino, 9007199254740993n);
});
