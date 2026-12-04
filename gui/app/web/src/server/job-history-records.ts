import { maxClassicRecentActions, type JobSummary, type SavedResultCard } from "../../../shared/job-history.js";
import path from "node:path";

export function normalizeJobHistory(value: unknown): JobSummary[] {
    return Array.isArray(value) ? value.slice(-maxClassicRecentActions).flatMap(normalizeJob) : [];
}

function normalizeJob(value: unknown): JobSummary[] {
    if (!isRecord(value)) return [];
    const { id, title, primaryFile, kind, startedAt, finishedAt, warningCount, resultDocumentPath } = value;
    if (typeof id !== "string" || typeof title !== "string" ||
        (kind !== "success" && kind !== "warning" && kind !== "error" && kind !== "unknown" && kind !== "cancelled") ||
        !isTimestamp(startedAt) || !isTimestamp(finishedAt) ||
        typeof warningCount !== "number" || !Number.isSafeInteger(warningCount) || warningCount < 0) return [];
    const resultCard = normalizeCard(value.resultCard);
    return [{
        id, title, kind, startedAt, finishedAt, warningCount,
        ...(typeof primaryFile === "string" ? { primaryFile } : {}),
        ...(typeof resultDocumentPath === "string" && path.isAbsolute(resultDocumentPath) ? { resultDocumentPath } : {}),
        ...(resultCard ? { resultCard } : {}),
    }];
}

function normalizeCard(value: unknown): SavedResultCard | undefined {
    if (!isRecord(value)) return;
    const { path: file, sha256 } = value;
    if (typeof file === "string" && path.isAbsolute(file) && typeof sha256 === "string" && /^[a-f0-9]{64}$/.test(sha256)) {
        return { path: file, sha256 };
    }
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isTimestamp(value: unknown): value is number {
    return typeof value === "number" && Number.isFinite(value) && Math.abs(value) <= 8.64e15;
}
