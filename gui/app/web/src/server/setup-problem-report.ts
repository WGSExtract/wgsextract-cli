import os from "node:os";
import type { ProblemReportSpec } from "../../../shared/types.js";

/** Browsers and GitHub accept longer links, but about 8 KB is safe everywhere (the CLI's report uses the same). */
const MAX_URL_LENGTH = 8000;
const TRIMMED = "\n[... trimmed ...]\n";

export interface SetupProblem {
    title: string;
    details: string;
}

export interface ReportEnvironment {
    appVersion?: string | undefined;
    bundleVersion?: string | undefined;
    platform?: string;
    home?: string;
    user?: string;
}

/**
 * A pre-filled new-issue link about a setup that failed or never ran. It needs only the app, so it works before
 * setup has installed the CLI that makes the full bug report. Home folders and the user name are removed.
 */
export function setupProblemReportURL(spec: ProblemReportSpec | undefined, problem: SetupProblem, environment = reportEnvironment()) {
    const base = issueFormURL(spec?.url);
    if (!base) return undefined;
    const redact = redactor(environment);
    const title = redact(problem.title).slice(0, 200);
    const header = [
        `App version: ${environment.appVersion || "unknown"}`,
        `Bundle version: ${environment.bundleVersion || "unknown"}`,
        `System: ${environment.platform || "unknown"}`,
        "",
    ].join("\n");
    const details = redact(problem.details);
    const field = spec?.field || "body";
    const url = (text: string) => {
        const link = new URL(base);
        link.searchParams.set("title", title);
        link.searchParams.set(field, `${header}${text}`);
        return link.href;
    };
    if (url(details).length <= MAX_URL_LENGTH) return url(details);
    // The end of the output says why setup failed, so the middle goes first.
    const head = details.slice(0, 400);
    for (let tail = details.length - head.length; tail > 0; tail = Math.floor(tail * 0.8)) {
        const link = url(`${head}${TRIMMED}${details.slice(details.length - tail)}`);
        if (link.length <= MAX_URL_LENGTH) return link;
    }
    return url(TRIMMED.trim());
}

function issueFormURL(value: unknown) {
    if (typeof value !== "string") return undefined;
    try {
        const url = new URL(value);
        return url.protocol === "https:" && url.hostname === "github.com" && /^\/[^/]+\/[^/]+\/issues\/new\/?$/.test(url.pathname)
            ? url
            : undefined;
    } catch {
        return undefined;
    }
}

export function reportEnvironment(): ReportEnvironment {
    let user = "";
    try { user = os.userInfo().username; } catch { /* no user name to remove */ }
    return { platform: `${os.type()} ${os.release()} ${os.arch()}`, home: os.homedir(), user };
}

function redactor({ home, user }: ReportEnvironment) {
    const homes = home ? [...new Set([home, home.replaceAll("\\", "/"), home.replaceAll("/", "\\")])] : [];
    const patterns = homes.map((value) => new RegExp(escapeRegExp(value), "gi"));
    const name = user && user.length >= 3 ? new RegExp(`(?<![\\p{L}\\p{N}_])${escapeRegExp(user)}(?![\\p{L}\\p{N}_])`, "giu") : undefined;
    return (text: string) => {
        let result = text;
        for (const pattern of patterns) result = result.replace(pattern, "~");
        return name ? result.replace(name, "<user>") : result;
    };
}

function escapeRegExp(value: string) {
    return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
