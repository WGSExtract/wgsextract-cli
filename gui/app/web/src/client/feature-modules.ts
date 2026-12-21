import { lazyFeature } from "./lazy-feature.js";

const genePage = lazyFeature(() => import("./gene-page.js"), (feature) => feature.closeGenePage());
const genomeViewer = lazyFeature(() => import("./genome-viewer-launcher.js"), (feature) => feature.closeGenomeViewer());
const resultCard = lazyFeature(() => import("./result-card-dialog.js"), (feature) => feature.closeResultCard());

// Root overlays share navigation intent even while their separate imports load.
let rootOverlayGeneration = 0;

export function openGenePage(...args: Parameters<typeof import("./gene-page.js").openGenePage>) {
    const generation = ++rootOverlayGeneration;
    return genePage.run((feature) => {
        if (generation !== rootOverlayGeneration) return;
        feature.openGenePage(...args);
    });
}
export function closeGenePage() {
    genePage.close();
}
export function openGenomeViewer(...args: Parameters<typeof import("./genome-viewer-launcher.js").openGenomeViewer>) {
    const host = args[5]?.host;
    // A hosted viewer covers the gene page, rather than replacing its navigation.
    const generation = host ? rootOverlayGeneration : ++rootOverlayGeneration;
    return genomeViewer.run((feature) => {
        if (generation !== rootOverlayGeneration) return;
        // The gene page can close while the viewer module is still loading.
        if (host && !host.isConnected) return;
        feature.openGenomeViewer(...args);
    });
}
export function closeGenomeViewer() {
    genomeViewer.close();
}
export function openResultCard(...args: Parameters<typeof import("./result-card-dialog.js").openResultCard>) {
    return resultCard.run((feature) => feature.openResultCard(...args));
}
export function openHistoryResultCard(...args: Parameters<typeof import("./result-card-dialog.js").openHistoryResultCard>) {
    return resultCard.run((feature) => feature.openHistoryResultCard(...args));
}
export function closeResultCard() {
    resultCard.close();
}
