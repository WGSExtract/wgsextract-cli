import { readFileSync } from "node:fs";
import { availableParallelism } from "node:os";
import path from "node:path";

const GiB = 1024 ** 3;
// Unit-test workers peaked near 600 MiB. Allow 0.75 GiB each and 1 GiB for
// the controller/children; compare the Python rule in tests/worker_resources.py.
const workerBytes = 0.75 * GiB;
const controllerBytes = GiB;

export function testResources({
  read = readFileSync,
  platform = process.platform,
  cores = availableParallelism(),
  available = process.availableMemory(),
} = {}) {
  const text = (file) => {
    try { return read(file, "utf8"); } catch { return ""; }
  };
  if (platform === "linux") {
    const physical = /^MemAvailable:\s+(\d+) kB$/m.exec(text("/proc/meminfo"));
    if (physical) available = Number(physical[1]) * 1024;
    const root = "/sys/fs/cgroup";
    const membership = /^0::(.*)$/m.exec(text("/proc/self/cgroup"));
    let group = path.join(root, membership?.[1] ?? "");
    // Container namespaces may expose only the mount root.
    if (!group.startsWith(`${root}/`) || !text(`${group}/cgroup.procs`)) group = root;
    for (;;) {
      const limit = Number(text(`${group}/memory.max`).trim());
      const current = Number(text(`${group}/memory.current`).trim());
      const inactive = /^inactive_file (\d+)$/m.exec(text(`${group}/memory.stat`));
      if (limit > 0 && Number.isFinite(limit) && Number.isFinite(current)) {
        available = Math.min(available, Math.max(0, limit - current + Number(inactive?.[1] ?? 0)));
      }
      const [quota, period] = text(`${group}/cpu.max`).trim().split(/\s+/).map(Number);
      if (quota > 0 && period > 0) cores = Math.min(cores, Math.max(1, Math.floor(quota / period)));
      if (group === root) break;
      group = path.dirname(group);
    }
  }
  return { cores, available };
}

export function testWorkerCount({ cores, available }) {
  return Math.max(1, Math.min(cores - 1, Math.floor((available - controllerBytes) / workerBytes)));
}

export function testConcurrencyArgs(args, resources = testResources()) {
  const explicit = args.findLastIndex((arg) => arg === "--test-concurrency" || arg.startsWith("--test-concurrency="));
  if (explicit !== -1) {
    const count = Number(args[explicit].split("=")[1] ?? args[explicit + 1]);
    const needed = controllerBytes + count * workerBytes;
    if (count > 0 && needed > resources.available) {
      console.warn(`${count} explicit Node test workers need about ${(needed / GiB).toFixed(2)} GiB; `
        + `${(resources.available / GiB).toFixed(2)} GiB is available. Keeping the override; `
        + "omit --test-concurrency for memory-aware worker selection.");
    }
    return args;
  }
  return [`--test-concurrency=${testWorkerCount(resources)}`, ...args];
}
