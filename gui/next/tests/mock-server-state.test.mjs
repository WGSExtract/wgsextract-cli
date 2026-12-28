import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileStorage, createMockServer } from "../dev-mock/mock-server/server.mjs";

for (const value of [null, [], 1, "state"]) {
  test(`file storage rejects ${JSON.stringify(value)}`, (t) => {
    const dir = mkdtempSync(path.join(tmpdir(), "mock-state-"));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const file = path.join(dir, "state.json");
    writeFileSync(file, JSON.stringify(value));
    const storage = fileStorage(file);
    assert.equal(storage.get("missing"), null);
    storage.set("saved", true);
    storage.flush();
    assert.deepEqual(JSON.parse(readFileSync(file, "utf8")), { saved: true });
  });
}

test("invalid clock update leaves clock and speed unchanged", async (t) => {
  const { server } = createMockServer({ speed: 0 });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const url = `http://127.0.0.1:${server.address().port}/v1/clock`;
  const before = await (await fetch(url)).json();
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ now: "not a date", speed: 60 }),
  });
  assert.equal(response.status, 400);
  assert.deepEqual(await (await fetch(url)).json(), before);
});

for (const advance_s of ["x", null, {}, 1e308]) {
  test(`invalid clock advance ${JSON.stringify(advance_s)} leaves state unchanged`, async (t) => {
    const { server } = createMockServer({ speed: 0 });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    t.after(() => new Promise((resolve) => server.close(resolve)));
    const url = `http://127.0.0.1:${server.address().port}/v1/clock`;
    const before = await (await fetch(url)).json();
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ advance_s, speed: 60, now: "2020-01-01" }),
    });
    assert.equal(response.status, 400);
    assert.deepEqual(await (await fetch(url)).json(), before);
  });
}
