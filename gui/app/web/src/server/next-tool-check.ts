import { randomUUID } from "node:crypto";
import path from "node:path";
import type { JobServer } from "./job-server.js";
import { acquireJobResultLease, withJobSubmission } from "./job-admission-gate.js";
import { followJob, getJob, startJob } from "./job-server-client.js";
import { nextLocalPath } from "./next-local-path.js";

type ToolStatus = "installed" | "missing" | "blocked" | "unavailable";
type ToolLicense = { name: string; terms: string; url: string };
export type ToolCheckProgress = {
    checked: number;
    total: number;
    group?: "mandatory" | "optional";
    fraction?: number;
};
type Tool = {
    name: string; group: "mandatory" | "optional"; status: ToolStatus; version?: string;
    location?: string; note?: string; environment?: string; canInstall?: boolean; canUninstall?: boolean;
    licenseAcceptanceRequired?: boolean; license?: ToolLicense;
    environmentTools?: string[]; downloadSize?: string;
};

const probeCountPattern = /\((\d+)\/(\d+)\)/;

function parseProbeProgress(data: Record<string, unknown>): ToolCheckProgress | undefined {
    if (data.stage !== "probe") return undefined;
    const message = typeof data.message === "string" ? data.message : "";
    const match = probeCountPattern.exec(message);
    if (!match?.[1] || !match[2]) return undefined;
    const checked = Number.parseInt(match[1], 10);
    const total = Number.parseInt(match[2], 10);
    if (!Number.isSafeInteger(checked) || !Number.isSafeInteger(total) || total <= 0 || checked < 0 || checked > total) {
        return undefined;
    }
    const group = data.step === "mandatory" || data.step === "optional" ? data.step : undefined;
    const fraction = typeof data.fraction === "number" && Number.isFinite(data.fraction) && data.fraction >= 0 && data.fraction <= 1
        ? data.fraction
        : checked / total;
    return { checked, total, ...(group && { group }), fraction };
}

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

function toolLicense(value: unknown): ToolLicense | undefined {
    const { name, terms, url } = record(value);
    if (typeof name !== "string" || !name.trim() || typeof terms !== "string" || !terms.trim() || typeof url !== "string") return;
    const page = URL.parse(url);
    if (page?.protocol !== "https:" || page.username || page.password) return;
    return { name, terms, url };
}

function tool(value: unknown, diagnostics: boolean, fallback?: Tool["group"]): Tool[] {
    const row = record(value);
    const toolName = name(row.name);
    const group = row.group === "mandatory" || row.group === "optional" ? row.group : fallback;
    if (!toolName || !group) return [];
    const status: ToolStatus = row.status === "unavailable" ? "unavailable"
        : typeof row.version === "string" && row.version.startsWith("Error:") ? "blocked"
        : row.path ? "installed" : "missing";
    const toolVersion = status === "installed" ? version(row.version) : undefined;
    const base = { name: toolName, group, status, ...(toolVersion && { version: toolVersion }) };
    if (!diagnostics) return [base];
    const location = typeof row.path === "string" && path.isAbsolute(row.path) ? nextLocalPath(row.path) : undefined;
    const note = typeof row.note === "string" ? row.note : undefined;
    const environment = typeof row.environment === "string" && /^[\w-]+$/.test(row.environment) ? row.environment : undefined;
    const license = toolLicense(row.license);
    const environmentTools = Array.isArray(row.environment_tools) ? row.environment_tools.flatMap((value) => name(value) ?? []) : undefined;
    const downloadSize = typeof row.download_size === "string" ? row.download_size : undefined;
    return [{
        ...base, ...(location && { location }), ...(note && { note }), ...(environment && { environment }),
        ...(environmentTools?.length && { environmentTools }), ...(downloadSize && { downloadSize }),
        canInstall: row.can_install === true, canUninstall: row.can_uninstall === true,
        ...(row.license_acceptance_required === true && { licenseAcceptanceRequired: true }), ...(license && { license }),
    }];
}

export async function checkNextTools(
    server: JobServer | undefined,
    diagnostics = false,
    onProgress?: (progress: ToolCheckProgress) => void,
    callerSignal?: AbortSignal,
) {
    if (!server) return { status: "runtime_unavailable" } as const;
    const timeoutSignal = AbortSignal.timeout(45_000);
    const signal = callerSignal ? AbortSignal.any([timeoutSignal, callerSignal]) : timeoutSignal;
    let releaseReader: (() => void) | undefined;
    try {
        const submitted = await withJobSubmission(server, async () => {
            const address = await server.address().catch(() => undefined);
            if (!address) return undefined;
            const started = await startJob(address, address.clientJobIDs ? randomUUID() : null, "deps/list", { network: "off" });
            const lease = started.kind === "accepted" ? acquireJobResultLease(server, address) : undefined;
            return { address, started, releaseReader: lease };
        }, { signal });
        if (!submitted) return { status: "runtime_unavailable" } as const;
        releaseReader = submitted.releaseReader;
        const { address, started } = submitted;
        if (started.kind !== "accepted") return { status: "check_rejected" } as const;
        await followJob(address, started.job.id, (event) => {
            if (!onProgress || event.type !== "progress") return;
            const progress = parseProbeProgress(record(event.data));
            if (progress) onProgress(progress);
        }, signal);
        const job = await getJob(address, started.job.id, signal);
        const result = record(job.result);
        const details = record(result.details);
        if (job.status !== "succeeded") return { status: "check_failed" } as const;
        const tools = Array.isArray(details.tools) ? details.tools.flatMap((row) => tool(row, diagnostics))
            : legacyTools(details, diagnostics);
        if (!tools.length) return { status: "check_failed" } as const;
        const cliVersion = tools.find((entry) => entry.name === "WGSExtract-cli")?.version;
        return { status: "ok", cliVersion, tools } as const;
    } catch {
        return { status: timeoutSignal.aborted ? "check_timed_out" : "check_failed" } as const;
    } finally {
        releaseReader?.();
    }
}

function legacyTools(details: Record<string, unknown>, diagnostics: boolean): Tool[] {
    const groups = (["mandatory", "optional"] as const).flatMap((group) => {
        const rows = details[group];
        return Array.isArray(rows) ? rows.flatMap((row) => tool(row, diagnostics, group)) : [];
    });
    const unavailable = details.unavailable_on_platform;
    if (Array.isArray(unavailable)) {
        for (const value of unavailable) groups.push(...tool({ name: value, status: "unavailable" }, diagnostics, "optional"));
    }
    return groups;
}
