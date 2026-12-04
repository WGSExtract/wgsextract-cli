import { randomUUID } from "node:crypto";
import type { JobServer } from "./job-server.js";
import { followJob, getJob, startJob } from "./job-server-client.js";

type ToolStatus = "installed" | "missing" | "blocked" | "unavailable";
type Tool = { name: string; group: "mandatory" | "optional"; status: ToolStatus; version?: string };

function record(value: unknown): Record<string, unknown> {
    return value !== null && typeof value === "object" ? value as Record<string, unknown> : {};
}

function name(value: unknown): string | undefined {
    return typeof value === "string" && /^\w[\w .+()-]{0,47}$/.test(value) ? value : undefined;
}

// Accept the numeric version, not arbitrary probe stdout (which can include paths or errors).
function version(value: unknown): string | undefined {
    if (typeof value !== "string" || value.startsWith("Error:")) return undefined;
    return value.split("\n", 1)[0]?.match(/(?:^|[\s(v"'])(\d{1,4}(?:\.\d{1,8}){1,3})(?=$|[\s+()_"'-])/i)?.[1];
}

function tool(value: unknown, fallback?: Tool["group"]): Tool[] {
    const row = record(value);
    const toolName = name(row.name);
    const group = row.group === "mandatory" || row.group === "optional" ? row.group : fallback;
    if (!toolName || !group) return [];
    const status: ToolStatus = row.status === "unavailable" ? "unavailable"
        : typeof row.version === "string" && row.version.startsWith("Error:") ? "blocked"
        : row.path ? "installed" : "missing";
    const toolVersion = status === "installed" ? version(row.version) : undefined;
    return [{ name: toolName, group, status, ...(toolVersion ? { version: toolVersion } : {}) }];
}

export async function checkNextTools(server: JobServer | undefined) {
    const address = await server?.address().catch(() => undefined);
    if (!address) return { status: "runtime_unavailable" } as const;
    const started = await startJob(address, address.clientJobIDs ? randomUUID() : null, "deps/list", { network: "off" });
    if (started.kind !== "accepted") return { status: "check_rejected" } as const;
    const signal = AbortSignal.timeout(45_000);
    try {
        await followJob(address, started.job.id, () => {}, signal);
        const job = await getJob(address, started.job.id, signal);
        const result = record(job.result);
        const details = record(result.details);
        if (job.status !== "succeeded") return { status: "check_failed" } as const;
        const tools = Array.isArray(details.tools) ? details.tools.flatMap((row) => tool(row))
            : legacyTools(details);
        if (!tools.length) return { status: "check_failed" } as const;
        const cliVersion = tools.find((entry) => entry.name === "WGSExtract-cli")?.version;
        return { status: "ok", cliVersion, tools } as const;
    } catch {
        return { status: signal.aborted ? "check_timed_out" : "check_failed" } as const;
    }
}

function legacyTools(details: Record<string, unknown>): Tool[] {
    const groups = (["mandatory", "optional"] as const).flatMap((group) => {
        const rows = details[group];
        return Array.isArray(rows) ? rows.flatMap((row) => tool(row, group)) : [];
    });
    const unavailable = details.unavailable_on_platform;
    if (Array.isArray(unavailable)) {
        for (const value of unavailable) groups.push(...tool({ name: value, status: "unavailable" }, "optional"));
    }
    return groups;
}
