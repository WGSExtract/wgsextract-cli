import assert from "node:assert/strict";
import { test } from "node:test";
import { busyCpus, loadAwareCount, testConcurrencyArgs, testResources, testWorkerCount } from "../scripts/test-workers.mjs";

const GiB = 1024 ** 3;
const quiet = { env: {}, hostCpus: 64, busy: () => 0, load: () => 0 };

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
  for (const platform of ["linux", "win32"]) {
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
  assert.deepEqual(testConcurrencyArgs(["--test-name-pattern=example"], resources, quiet),
    ["--test-concurrency=4", "--test-name-pattern=example"]);
});

test("#2977: macOS uses reclaimable pages even with Node 22's free-only reading", () => {
  const resources = testResources({
    platform: "darwin", cores: 12, available: GiB,
    query: () => "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
      + "Pages free: 65536.\nPages inactive: 393216.\nPages speculative: 65536.\nPages purgeable: 65536.\n",
  });
  assert.equal(resources.available, 8 * GiB);
  assert.equal(testWorkerCount(resources), 9);
});

test("#2977: failed or malformed macOS probes retain the old core default", () => {
  for (const query of [() => { throw new Error("timeout"); }, () => "unrecognized output"]) {
    assert.equal(testWorkerCount(testResources({ platform: "darwin", cores: 12, available: 1, query })), 11);
  }
});

test("#2977: host MemAvailable cannot discard a native v1 container allowance", () => {
  const resources = testResources({
    platform: "linux", cores: 16, available: 2 * GiB,
    read: (file) => file === "/proc/meminfo" ? "MemAvailable: 67108864 kB\n" : "",
  });
  assert.equal(resources.available, 2 * GiB);
});

test("#2977: the chosen count is printed once, and vm_stat is bounded", (t) => {
  const messages = t.mock.method(console, "error", () => {});
  testConcurrencyArgs([], { cores: 4, available: 8 * GiB }, quiet);
  assert.equal(messages.mock.callCount(), 1);
  assert.match(messages.mock.calls[0].arguments[0], /Node test workers: 3 \(automatic\)/);
  const calls = [];
  testResources({ platform: "darwin", query: (...args) => {
    calls.push(args);
    return "invalid";
  } });
  assert.equal(calls.length, 1);
  const [command, args, options] = calls[0];
  assert.equal(command, "/usr/bin/vm_stat");
  assert.deepEqual(args, []);
  assert.equal(options.timeout, 1000);
  assert.equal(options.maxBuffer, 65536);
});

test("#2977: v2 file-cache headroom replaces native limit-minus-usage", () => {
  const files = {
    "/proc/meminfo": "MemAvailable: 8388608 kB\n",
    "/proc/self/cgroup": "0::/job\n",
    "/sys/fs/cgroup/job/cgroup.procs": "42\n",
    "/sys/fs/cgroup/job/memory.max": String(4 * GiB),
    "/sys/fs/cgroup/job/memory.current": String(3 * GiB),
    "/sys/fs/cgroup/job/memory.stat": `inactive_file ${2 * GiB}\n`,
  };
  const resources = testResources({
    platform: "linux", cores: 8, available: GiB,
    read: (file) => files[file] ?? "",
  });
  assert.equal(resources.available, 3 * GiB);
  assert.equal(testWorkerCount(resources), 2);
});

test("#2977: a v2 limit without readable usage keeps the native fallback", () => {
  for (const usage of ["", "invalid"]) {
    assert.equal(testResources({ platform: "linux", cores: 8, available: GiB,
      read: (file) => ({
        "/proc/meminfo": "MemAvailable: 8388608 kB\n",
        "/sys/fs/cgroup/memory.max": String(4 * GiB),
        "/sys/fs/cgroup/memory.current": usage,
      })[file] ?? "",
    }).available, GiB);
  }
});

test("#2977: a resource lease bounds cores and memory where the system does not", () => {
  const lease = (COMPUTE_LEASE_CORES, COMPUTE_LEASE_MEM) => testResources({
    platform: "win32", cores: 12, available: 9 * GiB, env: { COMPUTE_LEASE_CORES, COMPUTE_LEASE_MEM },
  });
  assert.deepEqual(lease("4", "2048"), { cores: 4, available: 2 * GiB });
  assert.equal(testWorkerCount(lease("4", "2048")), 1);
  assert.deepEqual(lease("64", "65536"), { cores: 12, available: 9 * GiB });
  assert.deepEqual(lease("", "unknown"), { cores: 12, available: 9 * GiB });
});

test("#3112: automatic counts leave busy CPUs alone, but never drop below two", (t) => {
  const messages = t.mock.method(console, "error", () => {});
  const count = (jobs, busy, load) => loadAwareCount(jobs, "Jobs", { env: {}, hostCpus: 10, busy: () => busy, load: () => load });
  assert.equal(count(9, 0.4, 0), 9);
  // The load average still counts work that has just ended.
  assert.equal(count(9, 0.4, 60), 9);
  assert.equal(messages.mock.callCount(), 0);
  assert.equal(count(9, 3, 12), 7);
  assert.match(messages.mock.calls[0].arguments[0], /Jobs reduced from 9 to 7: about 3\.0 of 10 CPUs are in use, load 12\.0/);
  // It also misses work that has just started.
  assert.equal(count(9, 10, 0), 5);
  assert.equal(count(9, 10, 23), 3);
  assert.equal(count(9, 10, 277), 2);
  assert.equal(count(1, 10, 277), 1);
});

test("#3112: leases, hosted CI and explicit counts do not look at the load", (t) => {
  t.mock.method(console, "error", () => {});
  const busy = () => { throw new Error("must not measure"); };
  for (const env of [{ COMPUTE_LEASE_CORES: "8" }, { GITHUB_ACTIONS: "true" }]) {
    assert.equal(loadAwareCount(7, "Jobs", { env, hostCpus: 10, busy }), 7);
  }
  assert.deepEqual(testConcurrencyArgs(["--test-concurrency=8"], { cores: 10, available: 32 * GiB }, { env: {}, hostCpus: 10, busy }),
    ["--test-concurrency=8"]);
});

test("#3112: CPU use is measured, with the load average as a fallback", () => {
  const sample = (idle, user) => Array.from({ length: 4 }, () => ({ times: { user, nice: 0, sys: 0, idle, irq: 0 } }));
  const busy = (readings, load) => {
    let waits = 0;
    return busyCpus({ read: () => readings[Math.min(waits, readings.length - 1)], load: () => load, wait: () => { waits += 1; } });
  };
  assert.equal(busy([sample(100, 100), sample(125, 175)], 0), 3);
  assert.equal(busy([sample(100, 100), sample(200, 100)], 40), 0);
  // macOS can repeat a reading before the counters move.
  assert.equal(busy([sample(100, 100), sample(100, 100), sample(150, 150)], 0), 2);
  assert.equal(busy([sample(100, 100)], 1.5), 1.5);
  assert.equal(busy([sample(100, 100)], 40), 4);
});
