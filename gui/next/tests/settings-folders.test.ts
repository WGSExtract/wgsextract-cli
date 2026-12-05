import assert from "node:assert/strict";
import test from "node:test";
import { samePickedFolder } from "../src/settings/folders.ts";

test("choosing the currently displayed workspace folder does not request a move", () => {
  assert.equal(samePickedFolder("/work/out/", "{{usersWorkspace}}/out", "/work", "/app"), true);
  assert.equal(samePickedFolder("D:\\app\\LOGS\\", "{{bundleWorkspace}}/logs", "C:\\wgs", "D:\\App"), true);
  assert.equal(samePickedFolder("/work/OUT", "{{usersWorkspace}}/out", "/work", "/app"), false);
});
