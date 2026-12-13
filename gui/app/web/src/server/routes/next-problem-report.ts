import { randomUUID } from "node:crypto";
import { defaultPolicy } from "../../../../shared/policy.js";
import { HttpError } from "../errors.js";
import { localDiagnosticJSON } from "../next-local-diagnostics.js";
import { optionalString, requestObject, requiredString } from "../request-bodies.js";
import { openSystemBrowser } from "../system-browser.js";
import { requireViewerLoopback } from "../viewer-files.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute } from "./json.js";

const problemReportPolicy = defaultPolicy().privacy_redaction.problem_report;
const issuePage = problemReportPolicy.issues_url;
const draftLifetimeMs = problemReportPolicy.draft_ttl_seconds * 1000;
const maxDrafts = problemReportPolicy.max_drafts;
const minUrlLength = problemReportPolicy.min_url_length;
const maxUrlLength = problemReportPolicy.max_url_length;
const reportTemplate = problemReportPolicy.template;
const diagnosticsField = problemReportPolicy.diagnostics_field;
const descriptionField = problemReportPolicy.description_field;

function numericOption(body: Record<string, unknown>, key: string, min: number, max: number) {
    if (body[key] === undefined) return [];
    const value = body[key];
    if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min || value > max) {
        throw new HttpError(400, `Invalid ${key}.`);
    }
    return [`--${key}=${value}`];
}

function textOption(body: Record<string, unknown>, key: string, max: number) {
    const value = optionalString(body, key)?.trim();
    if (!value) return [];
    if (value.length > max || value.includes("\0")) throw new HttpError(400, `Invalid ${key}.`);
    return [`--${key}=${value}`];
}

export function nextProblemReportRoutes(context: RequestHandlerContext): PostRoutes {
    const drafts = new Map<string, { url: URL; expires: number; bundle: string }>();
    return {
        "/api/next/problem-report/preview": jsonRoute(context, async (body, request) => {
            requireViewerLoopback(request);
            if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
            if (body.lastFailed !== undefined && typeof body.lastFailed !== "boolean") {
                throw new HttpError(400, "Invalid report source.");
            }
            const options = [
                ...textOption(body, "title", 250), ...textOption(body, "description", 5000),
                ...numericOption(body, "log-lines", 0, 500), ...numericOption(body, "max-url-length", minUrlLength, maxUrlLength),
            ];
            const bundle = context.bundleRoot;
            const source = body.lastFailed ? ["--last-failed"] : [];
            // Always run the same offline, redacting CLI command as Classic's preview, never --open.
            const result = requestObject(await localDiagnosticJSON(context, "run-wgsextract.sh", [
                "report-issue", "--json", "--print", ...source, ...options,
            ]), "report result");
            const details = requestObject(result.details, "report details");
            const url = typeof details.url === "string" ? URL.parse(details.url) : null;
            if (!url || url.origin + url.pathname !== issuePage || url.username || url.password ||
                url.hash || url.searchParams.get("template") !== reportTemplate) {
                throw new HttpError(503, "localDiagnosticUnavailable");
            }
            const title = url.searchParams.get("title");
            const diagnostics = url.searchParams.get(diagnosticsField);
            const description = url.searchParams.get(descriptionField);
            if (!title || !diagnostics) throw new HttpError(503, "localDiagnosticUnavailable");
            const now = Date.now();
            for (const [id, draft] of drafts) if (draft.expires <= now) drafts.delete(id);
            const oldest = drafts.keys().next().value;
            if (drafts.size >= maxDrafts && oldest) drafts.delete(oldest);
            const id = randomUUID();
            drafts.set(id, { url, expires: now + draftLifetimeMs, bundle });
            return {
                id, title, diagnostics, description,
                shortened: diagnostics !== details.diagnostics || title !== details.title ||
                    (description ?? "") !== (details.description ?? ""),
            };
        }),
        "/api/next/problem-report/open": jsonRoute(context, async (body, request) => {
            requireViewerLoopback(request);
            if (body.confirmed !== true) throw new HttpError(400, "Report consent required.");
            const id = requiredString(body, "id");
            const draft = drafts.get(id);
            if (!draft || draft.expires <= Date.now() || draft.bundle !== context.bundleRoot) {
                throw new HttpError(409, "Report preview expired.");
            }
            drafts.delete(id);
            await (context.openBrowser ?? openSystemBrowser)(draft.url);
            return { ok: true };
        }),
    };
}
