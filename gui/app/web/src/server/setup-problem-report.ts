import os from "node:os";
import { defaultPolicy } from "../../../shared/policy.js";
import type { ProblemReportSpec } from "../../../shared/types.js";

const problemReportPolicy = defaultPolicy().privacy_redaction.problem_report;
/** Browsers and GitHub accept longer links, but about 8 KB is safe everywhere (the CLI's report uses the same). */
const MAX_URL_LENGTH = problemReportPolicy.max_url_length;
const MAX_TITLE_LENGTH = problemReportPolicy.max_title_length;
const ALLOWED_URL_PROTOCOL = `${problemReportPolicy.allowed_url_scheme}:`;
const ALLOWED_URL_HOST = problemReportPolicy.allowed_url_host;
const ALLOWED_URL_PATH_RE = new RegExp(problemReportPolicy.allowed_url_path_regex);
const MIN_USERNAME_LENGTH = problemReportPolicy.min_username_length;
const REDACT_HOME_DIR = problemReportPolicy.redact_home_dir;
const REDACT_USERNAME = problemReportPolicy.redact_username;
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
    const title = redact(problem.title).slice(0, MAX_TITLE_LENGTH);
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
        return url.protocol === ALLOWED_URL_PROTOCOL
            && url.hostname === ALLOWED_URL_HOST
            && !url.username
            && !url.password
            && !url.port
            && !url.hash
            && ALLOWED_URL_PATH_RE.test(url.pathname)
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
    const homes = REDACT_HOME_DIR && home ? [...new Set([home, home.replaceAll("\\", "/"), home.replaceAll("/", "\\")])] : [];
    const patterns = homes.map((value) => new RegExp(escapeRegExp(value), "gi"));
    const name = REDACT_USERNAME && user && user.length >= MIN_USERNAME_LENGTH
        ? new RegExp(`(?<![\\p{L}\\p{N}_])${escapeRegExp(user)}(?![\\p{L}\\p{N}_])`, "giu")
        : undefined;
    return (text: string) => {
        let result = text;
        for (const pattern of patterns) result = result.replace(pattern, "~");
        return name ? result.replace(name, "<user>") : result;
    };
}

function escapeRegExp(value: string) {
    return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
