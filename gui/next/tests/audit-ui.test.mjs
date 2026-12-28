import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import test from "node:test";

for (const widths of ["garbage", "", "320,bad", "239", "320.5"]) {
  test(`#3159: audit-ui rejects invalid width list ${JSON.stringify(widths)} before launching`, () => {
    assert.throws(
      () =>
        execFileSync(process.execPath, ["scripts/audit-ui.mjs", "--widths", widths], {
          stdio: "pipe",
          timeout: 10_000,
        }),
      /--widths requires comma-separated integers/
    );
  });
}
