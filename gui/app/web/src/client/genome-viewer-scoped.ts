import type { IgvLocalTrack } from "./genome-viewer-privacy.js";

interface ScopedBrowser {
    trackViews?: { track?: IgvLocalTrack; setTrackHeight?(height: number): void }[];
    on(event: "locuschange", handler: (frames: { getLocusString(): string }[]) => void): void;
    removeTrack(track: IgvLocalTrack): void;
    zoomIn(): void;
    zoomOut(): void;
}

export function bindScopedViewerControls(
    browser: ScopedBrowser, primary: IgvLocalTrack | undefined, controls: { locus: string; label: string; placeholder: string },
    search: (value: string) => Promise<void>, loadPrimary: () => Promise<IgvLocalTrack | undefined>, trackFailed: () => void,
    onSnapshot?: () => void,
    onIdeogramToggle?: (visible: boolean) => void,
    onPrimaryToggle?: (visible: boolean) => boolean,
): () => void {
    let active = true;
    let toggling = false;
    const send = (type: string, fields: object) => window.parent.postMessage({ type, ...fields }, location.origin);
    browser.on("locuschange", ([frame]) => {
        if (active && frame) send("genomeViewerLocus", { locus: frame.getLocusString().replaceAll(",", "") });
    });
    const abort = new AbortController();
    window.addEventListener("message", async (event) => {
        if (event.origin !== location.origin || event.source !== window.parent) return;
        const { type, locus, direction, visible, height } = event.data ?? {};
        if (type === "genomeViewerSearch" && typeof locus === "string" && locus.length <= 128) {
            await search(locus);
        } else if (type === "genomeViewerZoom" && direction === "in") {
            browser.zoomIn();
        } else if (type === "genomeViewerZoom" && direction === "out") {
            browser.zoomOut();
        } else if (type === "genomeViewerSnapshot") {
            onSnapshot?.();
        } else if (type === "genomeViewerIdeogram" && typeof visible === "boolean") {
            onIdeogramToggle?.(visible);
        } else if (type === "genomeViewerViewportHeight" && typeof height === "number" && Number.isFinite(height)) {
            const views = browser.trackViews ?? [];
            const primaryView = primary ? views.find((view) => view.track === primary) : views[views.length - 1];
            const target = Math.max(240, Math.floor(height - 160));
            primaryView?.setTrackHeight?.(target);
        } else if (type === "genomeViewerTrack" && typeof visible === "boolean" && !toggling) {
            if (onPrimaryToggle) {
                const nowVisible = onPrimaryToggle(visible);
                if (active) send("genomeViewerTrack", { visible: nowVisible });
                return;
            }
            toggling = true;
            try {
                if (!visible && primary) {
                    browser.removeTrack(primary);
                    primary = undefined;
                } else if (visible && !primary) {
                    primary = await loadPrimary();
                }
            } catch {
                if (active) trackFailed();
            } finally {
                toggling = false;
                if (active) send("genomeViewerTrack", { visible: !!primary });
            }
        }
    }, { signal: abort.signal });
    send("genomeViewerControls", controls);
    return () => { active = false; abort.abort(); };
}
