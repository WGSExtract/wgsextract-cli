import assert from "node:assert/strict";
import test from "node:test";
import { parseJsonWithComments } from "../dist/shared/json-comments.js";

test("#3159 item 57: truncated block comments are rejected even after valid JSON", () => {
  assert.throws(() => parseJsonWithComments('{"ok": true} /* truncated'), SyntaxError);
  assert.deepEqual(parseJsonWithComments('{"ok": true} /* closed */ // EOF'), { ok: true });
  assert.equal(parseJsonWithComments('"/* string"'), "/* string");
});
