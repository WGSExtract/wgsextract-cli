import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { tasks } from "../src/tasks/registry.ts";

test("#2907: the shared icon mapping covers every registered task and both pages use it", () => {
  const source = readFileSync(new URL("../src/tasks/icons.ts", import.meta.url), "utf8");
  const ids = [...source.matchAll(/^ {2}(?:"([^"\n]+)"|(\w+)):/gm)].map((match) => match[1] ?? match[2]);
  assert.deepEqual(ids.sort(), tasks.map(({ id }) => id).sort());
  for (const path of ["tasks/TasksPage.svelte", "routes/library/PersonTasks.svelte"]) {
    const page = readFileSync(new URL(`../src/${path}`, import.meta.url), "utf8");
    assert.match(page, /<TaskIcon/);
    assert.match(page, /taskIconFor\((?:entry|task)\.id\)/);
    assert.doesNotMatch(page, /const icons:/);
  }
  const quickTasks = readFileSync(new URL("../src/routes/library/PersonTasks.svelte", import.meta.url), "utf8");
  for (const id of ["pgs", "microarray", "variants", "convert", "raw-data"]) {
    assert.ok(quickTasks.includes(`taskIconFor("${id}")`), `${id} special-case row uses the registry icon`);
  }
  assert.doesNotMatch(quickTasks, /import.*(?:HeartPulse|ArrowRightLeft)/);
  const renderer = readFileSync(new URL("../src/tasks/TaskIcon.svelte", import.meta.url), "utf8");
  assert.match(renderer, /<WgseIcon name=\{icon\} size=\{16\} aria-hidden="true"/);
  assert.match(renderer, /<Lucide size=\{16\} aria-hidden="true"/);
});
