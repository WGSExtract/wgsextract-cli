import assert from "node:assert/strict";
import { test } from "node:test";
import { testConcurrencyArgs, testResources, testWorkerCount } from "../scripts/test-workers.mjs";

const GiB = 1024 ** 3;

test("#2977: laptop memory limits workers without slowing roomy CI runners", () => {
  assert.equal(testWorkerCount({ cores: 18, available: 8 * GiB }), 9);
  assert.equal(testWorkerCount({ cores: 64, available: 128 * GiB }), 63);
  for (const cores of [2, 3, 4]) {
    assert.equal(testWorkerCount({ cores, available: 6 * GiB }), cores - 1);
  }
  assert.equal(testWorkerCount({ cores: 18, available: 0 }), 1);
});

test("#2977: cgroup ancestors constrain both CPU and reclaimable memory", () => {
  const files = {
    "/proc/meminfo": "MemAvailable: 10485760 kB\n",
    "/proc/self/cgroup": "0::/parent/run\n",
    "/sys/fs/cgroup/parent/run/cgroup.procs": "42\n",
    "/sys/fs/cgroup/parent/run/cpu.max": "400000 100000\n",
    "/sys/fs/cgroup/parent/cpu.max": "200000 100000\n",
    "/sys/fs/cgroup/parent/memory.max": String(4 * GiB),
    "/sys/fs/cgroup/parent/memory.current": String(GiB),
    "/sys/fs/cgroup/parent/memory.stat": `inactive_file ${GiB / 2}\n`,
  };
  const resources = testResources({
    platform: "linux", cores: 18, available: 12 * GiB,
    read: (file) => { if (!(file in files)) throw new Error("absent"); return files[file]; },
  });
  assert.deepEqual(resources, { cores: 2, available: 3.5 * GiB });
});

test("#2977: missing Linux probes and other platforms keep the OS fallback", () => {
  for (const platform of ["linux", "darwin", "win32"]) {
    assert.deepEqual(testResources({
      platform, cores: 8, available: 5 * GiB,
      read: () => { throw new Error("not available"); },
    }), { cores: 8, available: 5 * GiB });
  }
});

test("#2977: an explicit concurrency wins, with a warning rather than a clamp", (t) => {
  const warnings = t.mock.method(console, "warn", () => {});
  const resources = { cores: 18, available: 4 * GiB };
  for (const args of [["--test-concurrency=8"], ["--test-concurrency", "8"]]) {
    assert.deepEqual(testConcurrencyArgs(args, resources), args);
  }
  const lastWins = ["--test-concurrency=2", "--test-concurrency=8"];
  assert.deepEqual(testConcurrencyArgs(lastWins, resources), lastWins);
  const smallerLast = ["--test-concurrency=8", "--test-concurrency=2"];
  assert.deepEqual(testConcurrencyArgs(smallerLast, resources), smallerLast);
  assert.equal(warnings.mock.callCount(), 3);
  assert.match(warnings.mock.calls[0].arguments[0], /8 explicit.*7\.00 GiB.*4\.00 GiB/);
  assert.deepEqual(testConcurrencyArgs(["--test-name-pattern=example"], resources),
    ["--test-concurrency=4", "--test-name-pattern=example"]);
});
