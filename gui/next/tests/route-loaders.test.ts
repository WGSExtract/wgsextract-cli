import assert from "node:assert/strict";
import test from "node:test";
import { makeLazy } from "../src/route-loaders.ts";

test("makeLazy defers a view until requested, shares in-flight loads and caches reopening", async () => {
  let loads = 0;
  let finish: ((value: { default: object }) => void) | undefined;
  const pending = new Promise<{ default: object }>((resolve) => {
    finish = resolve;
  });
  const view = makeLazy(() => {
    loads += 1;
    return pending;
  });
  assert.equal(view.current, undefined);
  assert.equal(loads, 0);

  const first = view.load();
  const concurrent = view.load();
  assert.equal(first, concurrent);
  assert.equal(loads, 1);
  assert.equal(view.current, undefined);

  const component = {};
  assert.ok(finish);
  finish({ default: component });
  assert.equal(await first, component);
  assert.equal(view.current, component);
  assert.equal(await view.load(), component);
  assert.equal(loads, 1);
});

test("makeLazy allows a failed view load to be retried", async () => {
  let loads = 0;
  const component = {};
  const view = makeLazy(() => {
    loads += 1;
    return loads === 1 ? Promise.reject(new Error("Unavailable chunk")) : Promise.resolve({ default: component });
  });
  await assert.rejects(view.load(), /Unavailable chunk/);
  assert.equal(view.current, undefined);
  assert.equal(await view.load(), component);
  assert.equal(loads, 2);
});
