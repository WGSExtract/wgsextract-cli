import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { availableParallelism } from "node:os";
// cgroup paths are POSIX paths even when a test models Linux on a Windows host.
import { posix as path } from "node:path";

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
  query = execFileSync,
  env = {},
} = {}) {
  const text = (file) => {
    try { return read(file, "utf8"); } catch { return ""; }
  };
  if (platform === "darwin") {
    // Node 22 reports only free pages here; match psutil's reclaimable estimate.
    // Purgeable pages overlap other queues and are not added a second time.
    try {
      const output = query("/usr/bin/vm_stat", [], { encoding: "utf8", timeout: 1000, maxBuffer: 65536 });
      const page = /page size of (\d+) bytes/.exec(output);
      const counts = ["free", "inactive", "speculative"].map((name) =>
        new RegExp(`^Pages ${name}:\\s+(\\d+)[.]$`, "m").exec(output));
      if (!page || Number(page[1]) <= 0 || counts.some((count) => !count)) throw new Error("Unrecognized vm_stat output");
      available = Number(page[1]) * counts.reduce((total, count) => total + Number(count[1]), 0);
    } catch {
      // An unknown memory budget must not serialize a roomy Mac. Keep Node's
      // previous core-based default if the bounded probe cannot complete.
      available = Infinity;
    }
  }
  if (platform === "linux") {
    const physical = /^MemAvailable:\s+(\d+) kB$/m.exec(text("/proc/meminfo"));
    const hostAvailable = physical ? Number(physical[1]) * 1024 : Infinity;
    let containerAvailable = Infinity;
    const root = "/sys/fs/cgroup";
    const membership = /^0::(.*)$/m.exec(text("/proc/self/cgroup"));
    let group = path.join(root, membership?.[1] ?? "");
    // Container namespaces may expose only the mount root.
    if (!group.startsWith(`${root}/`) || !text(`${group}/cgroup.procs`)) group = root;
    for (;;) {
      const limitText = text(`${group}/memory.max`).trim();
      const currentText = text(`${group}/memory.current`).trim();
      const limit = Number(limitText);
      const current = Number(currentText);
      const inactive = /^inactive_file (\d+)$/m.exec(text(`${group}/memory.stat`));
      if (/^\d+$/.test(limitText) && /^\d+$/.test(currentText)
        && limit > 0 && Number.isFinite(limit) && Number.isFinite(current)) {
        containerAvailable = Math.min(containerAvailable, limit, Math.max(0, limit - current + Number(inactive?.[1] ?? 0)));
      }
      const [quota, period] = text(`${group}/cpu.max`).trim().split(/\s+/).map(Number);
      if (quota > 0 && period > 0) cores = Math.min(cores, Math.max(1, Math.floor(quota / period)));
      if (group === root) break;
      group = path.dirname(group);
    }
    // Native remaining memory may count reclaimable v2 file cache as used.
    // Keep that native constraint only when no usable v2 headroom was read.
    available = Math.min(hostAvailable, Number.isFinite(containerAvailable) ? containerAvailable : available);
  }
  // macOS and Windows show neither limit of a resource-coordinator lease above.
  const leased = (name) => /^[1-9]\d*$/.test(env[name] ?? "") ? Number(env[name]) : Infinity;
  cores = Math.min(cores, leased("COMPUTE_LEASE_CORES"));
  available = Math.min(available, leased("COMPUTE_LEASE_MEM") * 1024 ** 2);
  return { cores, available };
}

export function testWorkerCount({ cores, available }) {
  return Math.max(1, Math.min(cores - 1, Math.floor((available - controllerBytes) / workerBytes)));
}

export function testConcurrencyArgs(args, resources = testResources({ env: process.env })) {
  const explicit = args.findLastIndex((arg) => arg === "--test-concurrency" || arg.startsWith("--test-concurrency="));
  if (explicit !== -1) {
    const count = Number(args[explicit].split("=")[1] ?? args[explicit + 1]);
    const needed = controllerBytes + count * workerBytes;
    if (Number.isInteger(count) && count > 0) console.error(`Node test workers: ${count} (explicit)`);
    if (count > 0 && needed > resources.available) {
      console.warn(`${count} explicit Node test workers need about ${(needed / GiB).toFixed(2)} GiB; `
        + `${(resources.available / GiB).toFixed(2)} GiB is available. Keeping the override; `
        + "omit --test-concurrency for memory-aware worker selection.");
    }
    return args;
  }
  const count = testWorkerCount(resources);
  console.error(`Node test workers: ${count} (automatic${Number.isFinite(resources.available) ? "" : "; memory probe unavailable"})`);
  return [`--test-concurrency=${count}`, ...args];
}
