import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync, readlinkSync } from "node:fs";
import { mkdir, open, readFile, readlink, realpath, stat, unlink } from "node:fs/promises";
import { hostname } from "node:os";
import path from "node:path";
import { errnoCode } from "./errors.js";

// The CLI saves the same settings files. Node has no flock, so both take an O_EXCL lock file beside the
// real file; src/wgsextract_cli/core/file_lock.py (shared_file_lock) mirrors this protocol.
const pollMs = 20;
// A lock is written straight after it is made; still empty after this long, its maker stopped in between.
const unwrittenMs = 10_000;
/** 100ns ticks between 1601-01-01 (Windows FILETIME epoch) and 1970-01-01 (Unix epoch). */
const windowsFiletimeUnixEpoch = 116_444_736_000_000_000n;
const windowsCreationCacheTtlMs = 500;
/** The records of the locks this process holds, or is making. */
const held = new Set<string>();
/** Where Linux keeps the ID it gives this installation; containers may lack both. */
const machineIdFiles = ["/etc/machine-id", "/var/lib/dbus/machine-id"];
/** This process's `processIdentity()`, read once. */
let ownProcessIdentity: ProcessIdentity | null | undefined;
/** This process's Windows FILETIME creation timestamp, read once on Windows. */
let ownWindowsCreationTime: string | null | undefined;
/** Short-lived cache of queried Windows creation times for other PIDs while polling a live lock. */
const windowsCreationTimeCache = new Map<number, { value: string | null; checkedAt: number }>();

interface ProcessIdentity {
    machineId: string | null;
    pidNamespace: string;
}

/**
 * Runs one read-modify-write of `filePath` while holding `.<name>.lock` beside the real file behind it, and
 * passes that real path to `action`. Every alias of the file takes the same lock, as do the CLI's saves.
 */
export async function withSettingsFileLock<T>(filePath: string, action: (target: string) => Promise<T>, timeoutMs = 60_000): Promise<T> {
    const target = await realPathAllowingMissing(filePath);
    await mkdir(path.dirname(target), { recursive: true });
    const lock = path.join(path.dirname(target), `.${path.basename(target)}.lock`);
    const deadline = Date.now() + timeoutMs;
    let busySince: number | undefined;
    let record: string;
    for (;;) {
        // A new record each try: one left by a failed try is reclaimable.
        record = lockRecord();
        try {
            if (await create(lock, record)) {
                break;
            }
            busySince = undefined;
            await reclaimIfAbandoned(lock);
        }
        catch (error) {
            // A lock being deleted is busy for moments; a denial that lasts is the folder refusing writes.
            busySince ??= Date.now();
            if (!windowsBusy(error) || Date.now() - busySince > 2_000) {
                throw error;
            }
        }
        if (Date.now() >= deadline) {
            throw new Error(`Timed out waiting for ${lock}: another WGS Extract window or command is saving this file. If none is, delete the lock and try again.`);
        }
        await delay(pollMs);
    }
    try {
        return await action(target);
    }
    finally {
        await release(lock, record);
    }
}

/** Like Python's non-strict Path.resolve(): follows links, a dangling one too, as far as the path exists. */
export async function realPathAllowingMissing(filePath: string, links = 0): Promise<string> {
    try {
        return await realpath(filePath);
    }
    catch (error) {
        const parent = path.dirname(filePath);
        if (errnoCode(error) !== "ENOENT" || parent === filePath) {
            throw error;
        }
        const resolved = path.join(await realPathAllowingMissing(parent, links), path.basename(filePath));
        const link = await readlink(resolved).catch(() => null);
        if (link == null) {
            return resolved;
        }
        if (links >= 40) {
            throw error;
        }
        // Joined, not resolved: `..` after a linked folder in the link's target leaves the folder it links to.
        return realPathAllowingMissing(path.isAbsolute(link) ? link : `${path.dirname(resolved)}${path.sep}${link}`, links + 1);
    }
}

function readProcessStartTicks(pid: number): number | null {
    if (process.platform !== "linux") {
        return null;
    }
    let raw: string;
    try {
        raw = readFileSync(`/proc/${pid}/stat`, "utf8");
    }
    catch {
        // Including ENOENT under Linux hidepid=2 for another user's live process:
        // never treat unreadable procfs data as proof that the PID exited.
        return null;
    }
    const rparen = raw.lastIndexOf(")");
    if (rparen === -1) {
        return null;
    }
    const fields = raw.slice(rparen + 1).trim().split(/\s+/);
    const token = fields[19];
    if (!token || !/^\d+$/.test(token)) {
        return null;
    }
    const ticks = Number(token);
    return Number.isSafeInteger(ticks) ? ticks : null;
}

function queryWindowsProcessCreationTime(pid: number): string | null {
    if (process.platform !== "win32" || !Number.isSafeInteger(pid) || pid <= 0) {
        return null;
    }
    const systemRoot = process.env.SystemRoot || "C:\\Windows";
    const powershell = path.win32.join(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
    const script = `try { [System.Diagnostics.Process]::GetProcessById(${pid}).StartTime.ToFileTimeUtc() } catch { exit 1 }`;
    try {
        const stdout = execFileSync(powershell, ["-NoProfile", "-NonInteractive", "-Command", script], {
            encoding: "utf8",
            windowsHide: true,
            timeout: 5_000,
            stdio: ["ignore", "pipe", "ignore"],
        }).trim();
        return /^\d+$/.test(stdout) && BigInt(stdout) > 0n ? stdout : null;
    }
    catch {
        return null;
    }
}

/**
 * Exact 64-bit Windows FILETIME creation timestamp of `pid` as a decimal string,
 * matching the CLI's `_windows_process_creation_time`.
 */
function readWindowsProcessCreationTime(pid: number): string | null {
    if (process.platform !== "win32") {
        return null;
    }
    if (pid === process.pid) {
        if (ownWindowsCreationTime === undefined) {
            ownWindowsCreationTime = queryWindowsProcessCreationTime(pid);
        }
        return ownWindowsCreationTime;
    }
    const now = Date.now();
    const cached = windowsCreationTimeCache.get(pid);
    if (cached && now - cached.checkedAt < windowsCreationCacheTtlMs) {
        return cached.value;
    }
    const value = queryWindowsProcessCreationTime(pid);
    windowsCreationTimeCache.set(pid, { value, checkedAt: now });
    return value;
}

/**
 * Independently checks PID liveness via `process.kill(pid, 0)`:
 * only `ESRCH` proves the process does not exist; `EPERM` means a live
 * process owned by another user exists and must keep its lock.
 */
function pidIsAbsent(pid: number): boolean {
    if (!Number.isSafeInteger(pid) || pid <= 0) {
        return true;
    }
    try {
        process.kill(pid, 0);
        return false;
    }
    catch (error) {
        return errnoCode(error) === "ESRCH";
    }
}

function lockRecord() {
    const identity = processIdentity();
    const startTicks = readProcessStartTicks(process.pid);
    const winCreated = readWindowsProcessCreationTime(process.pid);
    return JSON.stringify({
        pid: process.pid,
        host: hostname(),
        token: randomUUID(),
        ...(typeof startTicks === "number" ? { proc_start_ticks: startTicks } : {}),
        ...(winCreated == null ? {} : { win_proc_creation_time: winCreated }),
        ...(identity?.machineId == null ? {} : { machine_id: identity.machineId }),
        ...(identity == null ? {} : { pid_namespace: identity.pidNamespace }),
    });
}

/**
 * Which machine and process table this process's ID is in: on Linux, the machine ID, or null where the machine has
 * none, and this boot and PID namespace; null where the boot or namespace can't be told. Machines, or containers, that
 * share this computer's name and a library number their processes apart, so a lock record carries these and a process
 * ID from another table is never checked here. The CLI's `_process_identity` reads the same values.
 */
function processIdentity(): ProcessIdentity | null {
    if (ownProcessIdentity === undefined) {
        ownProcessIdentity = readProcessIdentity();
    }
    return ownProcessIdentity;
}

function readProcessIdentity(): ProcessIdentity | null {
    if (process.platform !== "linux") {
        return null;
    }
    let bootId: string;
    let namespace: string;
    try {
        bootId = readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim();
        namespace = readlinkSync("/proc/self/ns/pid");
    }
    catch {
        return null;
    }
    return bootId ? { machineId: readMachineId(), pidNamespace: `${bootId}/${namespace}` } : null;
}

function readMachineId(): string | null {
    for (const source of machineIdFiles) {
        let text: string;
        try {
            text = readFileSync(source, "utf8");
        }
        catch {
            continue;
        }
        if (text.trim()) {
            return text.trim();
        }
    }
    return null;
}

type ProcessTableRelation = "same" | "previous_boot" | "other";

/**
 * Classifies an owner's process table relative to this process, mirroring the CLI's
 * `_process_table_relation`:
 * - `"same"`: same machine and PID namespace (or legacy record without them).
 * - `"previous_boot"`: same machine ID from an earlier boot (every process from that boot has exited).
 * - `"other"`: another machine, another PID namespace on this boot, or an uncheckable identity.
 */
function processTableRelation(machineId: unknown, namespace: unknown): ProcessTableRelation {
    if (machineId == null && namespace == null) {
        return "same";
    }
    const ours = processIdentity();
    if (ours == null || (machineId ?? null) !== ours.machineId || typeof namespace !== "string") {
        return "other";
    }
    if (namespace === ours.pidNamespace) {
        return "same";
    }
    if (machineId == null) {
        return "other";
    }
    const slash = namespace.indexOf("/");
    if (slash > 0 && namespace.slice(0, slash) !== ours.pidNamespace.slice(0, ours.pidNamespace.indexOf("/"))) {
        return "previous_boot";
    }
    return "other";
}

/** Windows refuses to create or delete a file another process is deleting or reading. */
function windowsBusy(error: unknown) {
    return process.platform === "win32" && ["EPERM", "EACCES", "EBUSY"].includes(errnoCode(error) ?? "");
}

/** Creates `lock` holding `record`; false if another holds it. One this leaves behind on failing, this process reclaims. */
async function create(lock: string, record: string): Promise<boolean> {
    held.add(record);
    let created = false;
    try {
        created = await publish(lock, record);
    }
    finally {
        if (!created) {
            held.delete(record);
        }
    }
    return created;
}

async function publish(lock: string, record: string): Promise<boolean> {
    let handle;
    try {
        handle = await open(lock, "wx");
    }
    catch (error) {
        if (errnoCode(error) === "EEXIST") {
            return false;
        }
        throw error;
    }
    try {
        await handle.writeFile(record, "utf8");
    }
    catch (error) {
        // Never unlink by pathname after a failed write: another saver may have
        // reclaimed and replaced an empty lock during a stall. The guarded
        // reclaimer removes an unwritten file safely once it ages out.
        await handle.close().catch(() => undefined);
        throw error;
    }
    await handle.close();
    // A maker that stalled before writing may have lost its empty lock.
    try {
        return await readFile(lock, "utf8") === record;
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT" || windowsBusy(error)) {
            return false;
        }
        throw error;
    }
}

async function readAbandonedRecord(lock: string): Promise<string | undefined> {
    let record: string;
    let modifiedMs: number;
    try {
        record = await readFile(lock, "utf8");
        modifiedMs = (await stat(lock)).mtimeMs;
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT" || windowsBusy(error)) {
            return undefined;
        }
        throw error;
    }
    const exited = ownerExited(record) ?? Date.now() - modifiedMs > unwrittenMs;
    return exited ? record : undefined;
}

async function reclaimIfAbandoned(lock: string) {
    // Avoid creating the reclaim guard while the main lock is held by a live saver.
    if (await readAbandonedRecord(lock) === undefined) {
        return;
    }
    // One reclaimer at a time, so none deletes the lock a saver has just made in place of the abandoned one
    // another reclaimer removed. Never unlink another process's reclaim guard: two waiters racing to unlink a
    // stale guard can delete each other's fresh guard and overlap on the main lock.
    const guard = `${lock}.reclaim`;
    const record = lockRecord();
    try {
        if (!await create(guard, record)) {
            if (await readAbandonedRecord(guard) !== undefined) {
                throw new Error(
                    `Abandoned lock reclaim guard ${guard} prevents automatic recovery of ${lock}. `
                    + `If no other WGS Extract window or command is saving this file, delete ${guard} and ${lock} and try again.`,
                );
            }
            return;
        }
    }
    catch (error) {
        if (windowsBusy(error)) {
            return;
        }
        throw error;
    }
    try {
        await removeIfAbandoned(lock);
    }
    finally {
        await release(guard, record);
    }
}

async function removeIfAbandoned(lock: string) {
    const record = await readAbandonedRecord(lock);
    if (record !== undefined && await remove(lock, record)) {
        console.warn(`Removed abandoned lock ${lock}`);
    }
}

/**
 * Whether the process that wrote `record` has provably exited, or is this one and no longer holds the lock (its
 * removal failed). An owner from a prior boot on this machine has provably exited even if its PID was reused.
 * Within the same boot and PID namespace, `proc_start_ticks` (Linux) and `win_proc_creation_time`/`created`
 * (Windows) detect same-boot PID reuse. An owner on another computer or machine, in another PID namespace, or
 * whose same process is still alive (including a Linux `hidepid=2` PID yielding `EPERM`), keeps its lock until
 * it is released. Undefined for a record that is not one.
 */
function ownerExited(record: string): boolean | undefined {
    let owner: {
        pid?: unknown;
        host?: unknown;
        machine_id?: unknown;
        pid_namespace?: unknown;
        proc_start_ticks?: unknown;
        win_proc_creation_time?: unknown;
        created?: unknown;
    };
    try {
        owner = JSON.parse(record) as {
            pid?: unknown;
            host?: unknown;
            machine_id?: unknown;
            pid_namespace?: unknown;
            proc_start_ticks?: unknown;
            win_proc_creation_time?: unknown;
            created?: unknown;
        };
    }
    catch {
        return undefined;
    }
    if (
        owner == null
        || typeof owner !== "object"
        || Array.isArray(owner)
        || typeof owner.pid !== "number"
        || !Number.isSafeInteger(owner.pid)
        || owner.pid <= 0
        || typeof owner.host !== "string"
    ) {
        return undefined;
    }
    if (owner.host.toLowerCase() !== hostname().toLowerCase()) {
        return false;
    }
    const relation = processTableRelation(owner.machine_id, owner.pid_namespace);
    if (relation === "other") {
        return false;
    }
    if (relation === "previous_boot") {
        return true;
    }
    if (owner.pid === process.pid) {
        return !held.has(record);
    }
    // Independently check PID liveness first: only ESRCH proves absence; EPERM preserves the lock.
    if (pidIsAbsent(owner.pid)) {
        return true;
    }
    if (
        process.platform === "linux"
        && typeof owner.proc_start_ticks === "number"
        && Number.isSafeInteger(owner.proc_start_ticks)
    ) {
        const currentTicks = readProcessStartTicks(owner.pid);
        if (currentTicks !== null) {
            return currentTicks !== owner.proc_start_ticks;
        }
        return pidIsAbsent(owner.pid);
    }
    if (process.platform === "win32") {
        if (typeof owner.win_proc_creation_time === "string" && /^\d+$/.test(owner.win_proc_creation_time)) {
            const currentWinCreated = readWindowsProcessCreationTime(owner.pid);
            if (currentWinCreated !== null) {
                return currentWinCreated !== owner.win_proc_creation_time;
            }
            return pidIsAbsent(owner.pid);
        }
        if (typeof owner.created === "number" && Number.isFinite(owner.created)) {
            const currentWinCreated = readWindowsProcessCreationTime(owner.pid);
            if (currentWinCreated !== null) {
                const currentSeconds = Number(BigInt(currentWinCreated) - windowsFiletimeUnixEpoch) / 1e7;
                return Math.abs(currentSeconds - owner.created) > 0.05;
            }
            return pidIsAbsent(owner.pid);
        }
    }
    return false;
}

/** Deletes `lock` if it still holds `record`; false if the file is busy. */
async function remove(lock: string, record: string): Promise<boolean> {
    try {
        if (await readFile(lock, "utf8") === record) {
            await unlink(lock);
        }
        return true;
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT") {
            return true;
        }
        if (windowsBusy(error)) {
            return false;
        }
        throw error;
    }
}

async function release(lock: string, record: string) {
    try {
        for (let attempt = 0; attempt < 100; attempt++) {
            if (await remove(lock, record)) {
                return;
            }
            await delay(pollMs);
        }
        console.warn(`Could not remove lock ${lock}; the next save removes it`);
    }
    finally {
        held.delete(record);
    }
}

function delay(ms: number) {
    return new Promise((resolve) => setTimeout(resolve, ms));
}
