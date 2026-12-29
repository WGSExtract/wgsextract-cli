import assert from "node:assert/strict";
import test from "node:test";
import { getEventListeners } from "node:events";
import { requestViewerInstall } from "../dist/web/src/client/genome-viewer-install.js";

globalThis.window = undefined;
globalThis.location = undefined;

for (const outcome of ["no-ack", "slow-success", "failure", "dispose"]) {
  test(`#3159 viewer install ${outcome} releases its listener and timer`, async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const host = new EventTarget();
    let request;
    host.parent = { postMessage: message => { request = message; } };
    t.mock.property(globalThis, "window", host);
    t.mock.property(globalThis, "location", { origin: "http://localhost" });
    const reply = (type, result) => host.dispatchEvent(Object.assign(new Event("message"), {
      origin: location.origin, source: host.parent, data: { type, requestID: request.requestID, result },
    }));
    const pending = requestViewerInstall("dbsnp", "hg38", "Install did not start");
    let result;
    void pending.then(value => { result = value; });
    if (outcome !== "no-ack") reply("genomeViewerInstallAccepted");
    t.mock.timers.tick(15_001);
    await Promise.resolve();
    if (outcome === "no-ack") assert.deepEqual(result, { ok: false, error: "Install did not start" });
    else {
      assert.equal(result, undefined, "an accepted download must not time out");
      if (outcome === "dispose") host.dispatchEvent(new Event("pagehide"));
      else reply("genomeViewerInstallResult", outcome === "failure" ? { ok: false, error: "disk full" } : { ok: true });
      await Promise.resolve();
      assert.equal(result?.ok, outcome === "slow-success");
      if (outcome === "failure") assert.equal(result.error, "disk full");
    }
    assert.equal(getEventListeners(host, "message").length, 0);
    assert.equal(getEventListeners(host, "pagehide").length, 0);
    reply("genomeViewerInstallResult", { ok: true });
    t.mock.timers.tick(15_001);
  });
}
