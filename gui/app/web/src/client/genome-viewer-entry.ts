import { openGenePage } from "./gene-page.js";
import { firstPathValue } from "../../../shared/rendering.js";
import { openGenomeViewer } from "./genome-viewer-launcher.js";
import { commandContext } from "./model.js";
import { delegateControls } from "./delegated-controls.js";
import { captureBundleToken, isBundleTokenCurrent, runAction } from "./operations.js";
import { state } from "./state.js";

const ALIGNMENT_RE = /\.(bam|cram)$/i;
const VCF_RE = /\.(g\.?vcf|vcf)\.(gz|bgz)$/i;
const CFASTA_RE = /\.(cfa|bfa)(\.gz)?$/i;
const OVERLAY_RE = /\.(bed(\.gz)?|bedgraph(\.gz)?|bw|bigwig)$/i;

function selectedLibraryViewerSelection(): { inputPath: string; extraTracks: string[] } {
    const selectedEntry = String(state.fieldValues["mygenomes_entry"] ?? "").trim();
    const defaultBam = firstPathValue(state.fieldValues["bam_path"] ?? "");
    const defaultVcf = firstPathValue(state.fieldValues["vcf_path"] ?? "");
    const entryRows = state.dataSourcePayloads.get("control:mygenomes_entry_files")?.rows ?? [];

    const candidates: string[] = [];
    const seen = new Set<string>();
    const addCandidate = (raw: string) => {
        const value = raw.trim();
        if (!value || seen.has(value)) return;
        seen.add(value);
        candidates.push(value);
    };

    if (defaultBam) addCandidate(defaultBam);
    if (defaultVcf) addCandidate(defaultVcf);

    for (const row of entryRows) {
        const tags = (row.tags ?? []).map((t) => String(t.id ?? ""));
        if (tags.includes("missing") || tags.includes("online_only")) continue;
        const rowEntry = String(row.values?.entry ?? "").trim();
        if (selectedEntry && rowEntry && rowEntry !== selectedEntry) continue;
        const path = String(row.values?.path ?? "").trim();
        if (path) addCandidate(path);
    }

    if (!selectedEntry && !defaultBam && !defaultVcf) {
        return { inputPath: "", extraTracks: [] };
    }

    const primary = (defaultBam && ALIGNMENT_RE.test(defaultBam) ? defaultBam : "")
        || candidates.find((p) => ALIGNMENT_RE.test(p))
        || (defaultVcf && VCF_RE.test(defaultVcf) ? defaultVcf : "")
        || candidates.find((p) => VCF_RE.test(p))
        || candidates.find((p) => CFASTA_RE.test(p))
        || "";

    if (!primary) {
        return { inputPath: "", extraTracks: [] };
    }

    const extraTracks = candidates
        .filter((p) => p !== primary && (VCF_RE.test(p) || CFASTA_RE.test(p) || OVERLAY_RE.test(p)))
        .slice(0, 16);

    return { inputPath: primary, extraTracks };
}

function viewerActionFor(controlID: string) {
    for (const page of state.manifest?.pages ?? []) {
        for (const section of page.sections ?? []) {
            for (const action of section.actions ?? []) {
                if (action.viewerInput === controlID && action.prerequisiteArguments?.length) {
                    return {
                        action,
                        reference: { pageID: page.id, sectionID: String(section.id ?? ""), actionID: String(action.id ?? "") },
                    };
                }
            }
        }
    }
    return null;
}

export function bindGenomeViewerEvents(root: HTMLElement) {
    delegateControls(root, "click", {
        "[data-gene-page-open]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            openGenePage(button);
        },
        "[data-genome-viewer-open]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            const { inputPath, extraTracks } = selectedLibraryViewerSelection();
            openGenomeViewer(state.localizationCode, state.labels, button, inputPath, "", { extraTracks });
        },
        "[data-view-reads]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            const controlID = button.dataset.viewReads ?? "";
            const matched = viewerActionFor(controlID);
            if (matched && state.manifest?.prerequisites) {
                void runAction(matched.action, commandContext(), matched.reference, { opener: button });
                return;
            }
            openGenomeViewer(state.localizationCode, state.labels, button, firstPathValue(state.fieldValues[controlID]));
        },
        "[data-result-viewer]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            openGenomeViewer(state.localizationCode, state.labels, button, button.dataset.resultViewer ?? "", button.dataset.viewerLocus ?? "", { build: button.dataset.viewerBuild ?? "" });
        },
    });
}
