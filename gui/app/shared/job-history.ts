import { defaultPolicy } from "./policy.js";
import { contextValue, firstPathValue } from "./rendering-context.js";
import { allControls } from "./rendering-controls.js";
import { placeholdersIn } from "./rendering-placeholders.js";
import type { ResultDocument } from "./result-document.js";
import type { ActionSpec, BundleManifest, CommandContext } from "./types.js";

export type JobOutcome = "success" | "warning" | "error" | "unknown" | "cancelled";

export interface SavedResultCard {
    path: string;
    sha256: string;
}

/** A finished action's local record, not a terminal tab or an executable job. */
export interface JobSummary {
    id: string;
    title: string;
    primaryFile?: string;
    kind: JobOutcome;
    startedAt: number;
    finishedAt: number;
    warningCount: number;
    resultDocumentPath?: string;
    resultCard?: SavedResultCard;
}

// Classic shell action recall and terminal caps, not CLI job history retention.
const jobLimits = defaultPolicy().limits.jobs;
export const maxClassicRecentActions = jobLimits.classic_max_recent_actions;
export const maxClassicSessionEntries = jobLimits.classic_max_session_entries;

export function actionOutcome(exitCode: number | null, result: ResultDocument | null | undefined, nonzero: "warning" | "error" = "error"): JobOutcome {
    if (exitCode !== 0) return nonzero;
    if (result?.status === "failed") return "error";
    return result?.warnings.length ? "warning" : "success";
}

/** The explicit primary input, or the first file path control used by the command. */
export function jobPrimaryFile(action: ActionSpec, context: CommandContext, manifest: BundleManifest | null): string {
    const command = action.command;
    if (action.primaryInput) return firstPathValue(contextValue(context, action.primaryInput)).trim();
    if (!command) return "";
    const fileControls = new Set(allControls(manifest ?? {}).filter((control) => control.kind === "path" && control.pathType !== "directory").map((control) => control.id));
    for (const placeholder of placeholdersIn([command.executable, ...(command.arguments ?? []), ...(command.optionalArguments ?? []).flat()])) {
        const key = fileControls.has(placeholder) ? placeholder : placeholder.replace(/\.[^.]+$/, "");
        if (fileControls.has(key)) {
            const value = firstPathValue(contextValue(context, key)).trim();
            if (value) return value;
        }
    }
    return "";
}
