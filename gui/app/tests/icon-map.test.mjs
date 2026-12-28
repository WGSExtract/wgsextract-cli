import assert from "node:assert/strict";
import test from "node:test";
import { parseIconMapToml } from "../dist/shared/icon-map.js";

test("#3159 item 56: icon map decodes all TOML basic-string escapes", () => {
  assert.equal(parseIconMapToml(String.raw`[emoji]
icon = "\b\f\t\n\r\"\\\u0041\U0001F600"`).emoji.icon, '\b\f\t\n\r"\\A😀');
});

test("#3159 item 56: Unicode escapes must be scalar values", () => {
  for (const escape of ["\\uD800", "\\uDFFF", "\\U00110000"]) {
    assert.throws(() => parseIconMapToml(`[emoji]\nicon = "${escape}"`), /Invalid icon map TOML/);
  }
});
