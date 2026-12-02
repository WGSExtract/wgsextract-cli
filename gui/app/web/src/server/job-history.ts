import { randomUUID } from "node:crypto";
import path from "node:path";
import { actionOutcome, jobPrimaryFile, type JobSummary } from "../../../shared/job-history.js";
import { resultCardOutput } from "../../../shared/result-document.js";
import type { ActionSpec, BundleManifest, CommandContext } from "../../../shared/types.js";
import type { ActionRunResult } from "./action-runner.js";
import { effectiveExitCodeReference } from "./bundle-loader.js";
import { loadBundleState, saveBundleState } from "./bundle-state.js";
import { errorMessage, HttpError } from "./errors.js";
import { readSavedResultCard, savedResultCard } from "./result-card.js";

type SummaryBase = Pick<JobSummary, "id" | "title" | "primaryFile" | "startedAt">;

export function newJobSummary(action: ActionSpec, context: CommandContext, manifest: BundleManifest): SummaryBase {
    const primaryFile = historyFile(jobPrimaryFile(action, context, manifest));
    return { id: randomUUID(), title: action.title ?? "", startedAt: Date.now(), ...(primaryFile ? { primaryFile } : {}) };
}

/** Returns the saved result card's job ID, if any. */
export async function rememberJob(bundleRoot: string, job: SummaryBase, result: ActionRunResult | "error" | "unknown", manifest: BundleManifest): Promise<string | undefined> {
    try {
        if (typeof result === "string") {
            await saveBundleState({ finishedJob: { ...job, kind: result, finishedAt: Date.now(), warningCount: 0 } }, bundleRoot);
            return;
        }
        const document = result.resultDocument;
        const severity = effectiveExitCodeReference(manifest.exitCodeReference).find((entry) => entry.code === result.exitCode)?.severity;
        const kind = actionOutcome(result.exitCode, document, severity === "warning" ? severity : "error");
        const card = resultCardOutput(document);
        const resultCard = card ? await savedResultCard(card, bundleRoot) : undefined;
        const resultDocumentPath = document?.manifestPath ? path.resolve(bundleRoot, document.manifestPath) : undefined;
        const finishedJob: JobSummary = {
            ...job, kind, startedAt: Date.parse(result.startedAt), finishedAt: Date.parse(result.finishedAt),
            warningCount: result.exitCode === 0 ? document?.warnings.length ?? 0 : 0,
            ...(resultCard ? { resultCard } : {}),
            ...(resultDocumentPath ? { resultDocumentPath } : {}),
        };
        await saveBundleState({ finishedJob }, bundleRoot);
        return resultCard ? job.id : undefined;
    }
    catch (error) {
        // A state write failure must not change the command's outcome or hide its live result.
        console.warn(`Could not save job history: ${errorMessage(error)}`);
    }
}

export async function readJobResultCard(bundleRoot: string, id: string) {
    const card = (await loadBundleState(bundleRoot)).jobHistory.find((job) => job.id === id)?.resultCard;
    if (!card) throw new HttpError(404, "Saved result card is unavailable.");
    return readSavedResultCard(card);
}

function historyFile(file: string): string {
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(file)) return file;
    // Signed URLs and URL credentials are inputs, not part of a run summary.
    try {
        const url = new URL(file);
        url.username = "";
        url.password = "";
        url.search = "";
        url.hash = "";
        return url.href;
    }
    catch {
        return "";
    }
}
