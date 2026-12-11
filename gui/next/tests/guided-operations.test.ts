import assert from "node:assert/strict";
import test from "node:test";
import { localPath } from "../src/guided/operations.ts";

test("#2552: desktop path validation rejects parent components before submission", () => {
  assert.equal(localPath("/refs/link/../ref.fa"), false);
  assert.equal(localPath("C:\\refs\\link\\..\\ref.fa"), false);
  assert.equal(localPath("C:/refs/link/../ref.fa"), false);
  assert.equal(localPath("/refs/../"), false);
  assert.equal(localPath("/refs/./ref.fa"), true);
  assert.equal(localPath("C:\\refs\\ref..fa"), true);
});
