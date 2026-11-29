import { resolveWorkspaceDisplayPath } from "../../../../shared/workspace-paths.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { workspaceRoots } from "../model.js";
import { state } from "../state.js";

const scratchAndReferenceSettings = new Set(["temp_directory", "reference_library", "reference_genome_library"]);
const cloudFolder = /^(?:onedrive(?: - .+)?|dropbox(?: \(.+\)|-.+)?|google drive(?: - .+)?|googledrive(?:-.+)?|icloud ?drive)$/;

export function renderStorageAdvisory(setting: string, value: unknown, id?: string): string {
    if (typeof value !== "string" || (!scratchAndReferenceSettings.has(setting) && setting !== "output_directory")) {
        return "";
    }
    const parts: string[] = [];
    for (const part of resolveWorkspaceDisplayPath(value.trim(), workspaceRoots()).toLowerCase().split(/[\\/]+/)) {
        if (part === "..") {
            parts.pop();
        }
        else if (part && part !== ".") {
            parts.push(part);
        }
    }
    if (!parts.some((part, index) => cloudFolder.test(part) || (part === "mobile documents" && parts[index - 1] === "library"))) {
        return "";
    }
    const note = setting === "output_directory" ? state.labels.cloudOutputAdvice : state.labels.cloudWorkloadAdvice;
    return `<span class="field-note" role="status" data-storage-advisory${id ? ` id="${escapeAttribute(id)}"` : ""}>${escapeHTML(note)}</span>`;
}
