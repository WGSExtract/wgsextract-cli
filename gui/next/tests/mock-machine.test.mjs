import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

function machine(profile) {
  const state = {
    doc: { machine: profile },
    flag: () => false,
    generated: () => ({ files: {} }),
  };
  const context = {
    window: {
      WGSM: { v2state: state },
      WGSMMock: { machineSpec: { systemPath: () => "/" } },
    },
  };
  vm.runInNewContext(
    readFileSync(new URL("../dev-mock/shared/shells/v2/machine.js", import.meta.url), "utf8"),
    context
  );
  return context.window.WGSM.v2machine;
}

test("Linux ARM mock supports qualified PharmCAT and Cyrius", () => {
  const arm = machine("linux-arm");
  for (const tool of ["pharmcat", "cyrius"]) {
    assert.equal(arm.unavailable(tool), null);
    assert.equal(arm.env(tool), tool);
  }
  for (const tool of ["t1k", "expansionhunter"]) {
    assert.match(arm.unavailable(tool), /isn’t qualified on Linux ARM64/);
  }
});

test("Windows mock still excludes Cyrius", () => {
  assert.match(machine("windows").unavailable("cyrius"), /isn’t available on Windows/);
});
