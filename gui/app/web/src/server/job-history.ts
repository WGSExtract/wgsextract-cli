import { randomUUID } from "node:crypto";
import path from "node:path";
import { actionOutcome, jobPrimaryFile, maxClassicSessionEntries, type JobSummary, type SavedResultCard } from "../../../shared/job-history.js";
import { resultCardOutput } from "../../../shared/result-document.js";
import type { ActionSpec, BundleManifest, CommandContext } from "../../../shared/types.js";
import type { ActionRunResult } from "./action-runner.js";
import { effectiveExitCodeReference } from "./bundle-loader.js";
import { loadBundleState, saveBundleState } from "./bundle-state.js";
import { errorMessage, HttpError } from "./errors.js";
import { readSavedResultCard, savedResultCard } from "./result-card.js";

type SummaryBase = Pick<JobSummary, "id" | "title" | "primaryFile" | "startedAt">;

/** Keeps links for live Classic rows after they age out of the shorter action list on disk. */
export class LiveJobResultCards {
    private readonly cards = new Map<string, { bundleRoot: string; card?: SavedResultCard }>();

    start(bundleRoot: string, id: string) {
        this.cards.set(id, { bundleRoot });
        if (this.cards.size > maxClassicSessionEntries) {
            const oldest = this.cards.keys().next().value;
            if (oldest !== undefined) this.cards.delete(oldest);
        }
    }

    remember(bundleRoot: string, id: string, card: SavedResultCard) {
        const entry = this.cards.get(id);
        // A late completion must not evict a newer row: Jobs retains runs in start order.
        if (entry?.bundleRoot === bundleRoot) entry.card = card;
    }

    find(bundleRoot: string, id: string): SavedResultCard | undefined {
        const entry = this.cards.get(id);
        return entry?.bundleRoot === bundleRoot ? entry.card : undefined;
    }
}

export function newJobSummary(action: ActionSpec, context: CommandContext, manifest: BundleManifest): SummaryBase {
    const primaryFile = historyFile(jobPrimaryFile(action, context, manifest));
    return { id: randomUUID(), title: action.title ?? "", startedAt: Date.now(), ...(primaryFile ? { primaryFile } : {}) };
}

/** Returns the verified result card's job ID, if any. */
export async function rememberJob(bundleRoot: string, job: SummaryBase, result: ActionRunResult | "error" | "unknown" | "cancelled", manifest: BundleManifest, liveCards: LiveJobResultCards): Promise<string | undefined> {
    let historyCardID: string | undefined;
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
        if (resultCard) {
            liveCards.remember(bundleRoot, job.id, resultCard);
            historyCardID = job.id;
        }
        const resultDocumentPath = document?.manifestPath ? path.resolve(bundleRoot, document.manifestPath) : undefined;
        const finishedJob: JobSummary = {
            ...job, kind, startedAt: Date.parse(result.startedAt), finishedAt: Date.parse(result.finishedAt),
            warningCount: result.exitCode === 0 ? document?.warnings.length ?? 0 : 0,
            ...(resultCard ? { resultCard } : {}),
            ...(resultDocumentPath ? { resultDocumentPath } : {}),
        };
        await saveBundleState({ finishedJob }, bundleRoot);
    }
    catch (error) {
        // A state write failure must not change the command's outcome or hide its live result.
        console.warn(`Could not save job history: ${errorMessage(error)}`);
    }
    return historyCardID;
}

export async function readJobResultCard(bundleRoot: string, id: string, liveCards: LiveJobResultCards) {
    // On-disk paths may have been updated by a workspace move.
    const saved = (await loadBundleState(bundleRoot)).jobHistory.find((job) => job.id === id)?.resultCard;
    const card = saved ?? liveCards.find(bundleRoot, id);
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
