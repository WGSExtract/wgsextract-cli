import type { ManifestResponse, StringMap } from "../../../shared/types.js";
import type { ViewerPresentation } from "../../../shared/genome-viewer.js";
import { api } from "./api.js";
import { isViewerBuild, type ViewerBuild } from "../../../shared/viewer-rows.js";

interface ViewerLabels {
    locale: string;
    direction: string;
    strings: StringMap;
    inputPath?: string;
    extraTracks?: string[];
    locus?: string;
    selectionLabel?: string;
    build?: ViewerBuild;
    session?: ViewerPresentation;
    theme?: "light" | "dark";
}

/** Embedded viewers receive labels, never a token: launcher token injection is not portable across subframes. */
export async function genomeViewerLabels(): Promise<ViewerLabels> {
    if (window.parent === window) {
        const locale = new URLSearchParams(location.search).get("locale");
        const bundle = await api<ManifestResponse>(`/api/manifest${locale ? `?locale=${encodeURIComponent(locale)}` : ""}`);
        return {
            locale: bundle.localizationCode || "en",
            direction: bundle.labels.layoutDirection || "ltr",
            strings: bundle.labels.viewerStrings ?? {},
        };
    }
    return new Promise((resolve, reject) => {
        const timeout = window.setTimeout(() => {
            window.removeEventListener("message", onMessage);
            reject(new Error("Viewer labels were not received."));
        }, 10_000);
        const onMessage = (event: MessageEvent) => {
            if (event.origin !== location.origin || event.source !== window.parent || event.data?.type !== "genomeViewerLabels") {
                return;
            }
            const data = event.data;
            if (typeof data.locale !== "string" || typeof data.direction !== "string" || !data.strings || typeof data.strings !== "object") {
                return;
            }
            window.clearTimeout(timeout);
            window.removeEventListener("message", onMessage);
            resolve({
                locale: data.locale,
                direction: data.direction,
                strings: Object.fromEntries(Object.entries(data.strings).filter((entry): entry is [string, string] => typeof entry[1] === "string")),
                ...(typeof data.inputPath === "string" ? { inputPath: data.inputPath } : {}),
                ...(Array.isArray(data.extraTracks) ? { extraTracks: data.extraTracks.filter((item: unknown): item is string => typeof item === "string" && item.trim().length > 0) } : {}),
                ...(typeof data.locus === "string" ? { locus: data.locus } : {}),
                ...(typeof data.selectionLabel === "string" && data.selectionLabel.trim() ? { selectionLabel: data.selectionLabel.trim() } : {}),
                ...(isViewerBuild(data.build) ? { build: data.build } : {}),
                ...(data.session && typeof data.session === "object" ? { session: data.session as ViewerPresentation } : {}),
                ...(data.theme === "light" || data.theme === "dark" ? { theme: data.theme } : {}),
            });
        };
        window.addEventListener("message", onMessage);
        window.parent.postMessage({ type: "genomeViewerReady" }, location.origin);
    });
}
