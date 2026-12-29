import { closeGenePage } from "./feature-modules.js";
import { viewerRequestProblem } from "../../../shared/genome-viewer.js";
import { state } from "./state.js";
import { setupPageID } from "./view/setup.js";
import type { Labels } from "../../../shared/types.js";
import type { AddLibraryTrackResult, LibraryTracksResponse, LibraryViewerResult, RsidLookupResult } from "./genome-viewer-library.js";
import { api } from "./api.js";
import { isViewerBuild } from "../../../shared/viewer-rows.js";
import { postViewerRemote, type RemoteViewerResult } from "./genome-viewer-remote.js";
import { clearDataSourceCache } from "./operations-data.js";
import { captureBundleToken, isBundleTokenCurrent, setAppOverlayInert } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";

let pane: HTMLElement | undefined;
let closeOpenViewer: ((restoreFocus?: boolean) => void) | undefined;

export function closeGenomeViewer() {
    closeOpenViewer?.(false);
}

/**
 * A sibling of #app survives command-output renders without unloading either document or its streams.
 * `host` is the page the viewer covers and returns to: #app, or the gene page.
 */
export function openGenomeViewer(locale: string, labels: Labels, opener: HTMLElement, inputPath = "", locus = "", options: { build?: string; host?: HTMLElement; backLabel?: string; extraTracks?: string[]; selectionLabel?: string } = {}) {
    const { build = "", host, backLabel, extraTracks = [], selectionLabel = "" } = options;
    const bundle = captureBundleToken();
    if (pane || !isBundleTokenCurrent(bundle)) {
        return;
    }
    const appRoot = document.querySelector<HTMLElement>("#app");
    const app = host ?? appRoot;
    if (!app || app.dataset?.bundleSwitching === "true") {
        return;
    }
    const setHostInert = (locked: boolean) => {
        if (app === appRoot) {
            setAppOverlayInert(locked);
        }
        else {
            app.inert = locked;
        }
    };
    const previousDisplay = app.style.display;
    const focusSelector = openerSelector(opener);
    const container = document.createElement("section");
    container.className = "genome-viewer-shell";
    const back = document.createElement("button");
    back.type = "button";
    back.className = "genome-viewer-close";
    back.textContent = backLabel ?? labels.viewerStrings?.back ?? "";
    const frame = document.createElement("iframe");
    frame.title = labels.viewerTitle ?? "";
    frame.setAttribute("sandbox", "allow-scripts allow-same-origin allow-forms allow-downloads");
    frame.src = "/viewer";
    const sessions = new Set<string>();
    const pending = new Map<string, AbortController>();
    let selection = 0;
    let closed = false;
    const cancelPending = (keepalive = false) => {
        for (const [id, controller] of pending) {
            controller.abort();
            void api("/api/viewer/close", { body: { id }, keepalive }).catch(() => {});
        }
        pending.clear();
    };
    const release = async (keepalive = false) => {
        selection++;
        cancelPending(keepalive);
        const ids = [...sessions];
        sessions.clear();
        await Promise.all(ids.map((id) => api("/api/viewer/close", { body: { id }, keepalive }).catch(() => {})));
    };
    const pagehide = () => { void release(true); };
    window.addEventListener("pagehide", pagehide);
    const rememberSession = (id: string) => {
        for (const old of sessions) void api("/api/viewer/close", { body: { id: old } }).catch(() => {});
        sessions.clear();
        if (closed) void api("/api/viewer/close", { body: { id } }).catch(() => {});
        else sessions.add(id);
    };
    const onMessage = (event: MessageEvent) => {
        if (event.origin !== location.origin || event.source !== frame.contentWindow || closed) return;
        if (event.data?.type === "genomeViewerSetup") {
            closeGenomeViewer();
            closeGenePage();
            state.activePageID = setupPageID();
            state.setupExpanded = true;
            scheduleRender(() => {
                const target = document.querySelector<HTMLElement>("#app [data-run-setup]:not(:disabled)")
                    ?? document.querySelector<HTMLElement>("#app .setup-status-card h3");
                if (target) {
                    if (target.tagName === "H3") target.tabIndex = -1;
                    target.focus();
                }
            });
            return;
        }
        if (event.data?.type === "genomeViewerRelease" && typeof event.data.requestID === "string") {
            void release(event.data.keepalive === true).then(() => {
                frame.contentWindow?.postMessage({ type: "genomeViewerReleased", requestID: event.data.requestID }, location.origin);
            });
            return;
        }
        if (event.origin === location.origin && event.source === frame.contentWindow && event.data?.type === "genomeViewerReady") {
            frame.contentWindow?.postMessage({
                type: "genomeViewerLabels",
                locale,
                direction: labels.layoutDirection ?? "ltr",
                strings: labels.viewerStrings ?? {},
                inputPath,
                extraTracks,
                locus,
                build,
                selectionLabel,
            }, location.origin);
        }
        if (event.origin === location.origin && event.source === frame.contentWindow && event.data?.type === "genomeViewerRemoteRequest"
            && typeof event.data.requestID === "string" && ["status", "import", "forget", "open"].includes(event.data.action)
            && event.data.body && typeof event.data.body === "object" && !Array.isArray(event.data.body)) {
            const opening = event.data.action === "open";
            if (opening) { selection++; cancelPending(); }
            const generation = selection;
            const controller = new AbortController();
            pending.set(event.data.requestID, controller);
            void postViewerRemote(event.data.action, { ...event.data.body, requestID: event.data.requestID }, controller.signal, bundle.bundleGeneration)
                .catch((): RemoteViewerResult => ({ problem: "remoteUnavailable" }))
                .then((result) => {
                    pending.delete(event.data.requestID);
                    if (closed || (opening && generation !== selection)) {
                        if ("files" in result && result.id) void api("/api/viewer/close", { body: { id: result.id } }).catch(() => {});
                        if (!closed) frame.contentWindow?.postMessage({ type: "genomeViewerRemoteResult", requestID: event.data.requestID, result: { cancelled: true } }, location.origin);
                        return;
                    }
                    if ("files" in result && result.id) rememberSession(result.id);
                    if (!closed) frame.contentWindow?.postMessage({ type: "genomeViewerRemoteResult", requestID: event.data.requestID, result }, location.origin);
                });
        }
        if (event.origin === location.origin && event.source === frame.contentWindow && event.data?.type === "genomeViewerOpenLibrary"
            && typeof event.data.requestID === "string" && typeof event.data.path === "string" && typeof event.data.locus === "string") {
            const generation = ++selection;
            cancelPending();
            void api<LibraryViewerResult>("/api/viewer/open", {
                bundleGeneration: bundle.bundleGeneration,
                body: {
                    path: event.data.path, locus: event.data.locus, tracks: event.data.tracks ?? [],
                    ...(isViewerBuild(event.data.build) ? { build: event.data.build } : {}),
                },
            })
                .catch((error): LibraryViewerResult => viewerRequestProblem(error, "libraryUnavailable"))
                .then((result) => {
                    if ("id" in result) {
                        if (closed || generation !== selection) {
                            void api("/api/viewer/close", { body: { id: result.id } }).catch(() => {});
                            return;
                        }
                        for (const id of sessions) {
                            void api("/api/viewer/close", { body: { id } }).catch(() => {});
                        }
                        sessions.clear();
                        sessions.add(result.id);
                    }
                    frame.contentWindow?.postMessage({ type: "genomeViewerLibrary", requestID: event.data.requestID, result }, location.origin);
                });
        }
        if (event.origin === location.origin && event.source === frame.contentWindow && event.data?.type === "genomeViewerLookupRsid"
            && typeof event.data.requestID === "string" && typeof event.data.id === "string" && typeof event.data.rsid === "string") {
            const send = (result: RsidLookupResult) => {
                if (!closed) frame.contentWindow?.postMessage({ type: "genomeViewerRsid", requestID: event.data.requestID, result }, location.origin);
            };
            if (!sessions.has(event.data.id)) {
                send({ problem: "rsidSearchUnavailable" });
                return;
            }
            void api<RsidLookupResult>("/api/viewer/rsid", {
                bundleGeneration: bundle.bundleGeneration,
                body: { id: event.data.id, rsid: event.data.rsid },
            })
                .catch((): RsidLookupResult => ({ problem: "rsidIndexInvalid" }))
                .then(send);
        }
        if (event.origin === location.origin && event.source === frame.contentWindow && event.data?.type === "genomeViewerListLibraryTracks"
            && typeof event.data.requestID === "string") {
            const send = (result: LibraryTracksResponse) => {
                if (!closed) frame.contentWindow?.postMessage({ type: "genomeViewerLibraryTracks", requestID: event.data.requestID, result }, location.origin);
            };
            void api<LibraryTracksResponse>("/api/viewer/library-tracks", {
                bundleGeneration: bundle.bundleGeneration,
                body: {},
            })
                .catch((): LibraryTracksResponse => ({ groups: [] }))
                .then(send);
        }
        if (event.origin === location.origin && event.source === frame.contentWindow && event.data?.type === "genomeViewerAddTrack"
            && typeof event.data.requestID === "string" && typeof event.data.id === "string" && typeof event.data.path === "string") {
            const send = (result: AddLibraryTrackResult) => {
                if (!closed) frame.contentWindow?.postMessage({ type: "genomeViewerTrackAdded", requestID: event.data.requestID, result }, location.origin);
            };
            if (!sessions.has(event.data.id)) {
                send({ problem: "libraryUnavailable" });
                return;
            }
            void api<AddLibraryTrackResult>("/api/viewer/add-track", {
                bundleGeneration: bundle.bundleGeneration,
                body: { id: event.data.id, path: event.data.path },
            })
                .catch((error): AddLibraryTrackResult => viewerRequestProblem(error, "loadFailed"))
                .then(send);
        }
        if (event.origin === location.origin && event.source === frame.contentWindow && event.data?.type === "genomeViewerInstallResource"
            && typeof event.data.requestID === "string" && typeof event.data.resource === "string") {
            const send = (result: { ok: boolean; error?: string }) => {
                if (!closed) frame.contentWindow?.postMessage({ type: "genomeViewerInstallResult", requestID: event.data.requestID, result }, location.origin);
            };
            frame.contentWindow?.postMessage({ type: "genomeViewerInstallAccepted", requestID: event.data.requestID }, location.origin);
            void api<{ ok: boolean; error?: string }>("/api/viewer/install", {
                bundleGeneration: bundle.bundleGeneration,
                body: { resource: event.data.resource, build: typeof event.data.build === "string" ? event.data.build : "" },
            })
                .catch((err: unknown) => ({ ok: false, error: err instanceof Error ? err.message : "Install failed." }))
                .then((result) => {
                    if (result.ok) {
                        clearDataSourceCache();
                        scheduleRender();
                    }
                    send(result);
                });
        }
    };
    window.addEventListener("message", onMessage);
    const closeViewer = (restoreFocus = true) => {
        if (closed) return;
        closed = true;
        void release();
        window.removeEventListener("message", onMessage);
        window.removeEventListener("pagehide", pagehide);
        container.remove();
        pane = undefined;
        closeOpenViewer = undefined;
        app.style.display = previousDisplay;
        setHostInert(false);
        app.removeAttribute("aria-hidden");
        if (restoreFocus) {
            (app.querySelector<HTMLElement>(focusSelector) ?? app.querySelector<HTMLElement>("[data-genome-viewer-open]"))?.focus();
        }
    };
    back.addEventListener("click", () => closeViewer(true));
    closeOpenViewer = closeViewer;
    container.append(back, frame);
    document.body.append(container);
    pane = container;
    app.style.display = "none";
    setHostInert(true);
    app.setAttribute("aria-hidden", "true");
    back.focus();
}

/** Background job renders may replace the clicked control while the viewer stays mounted. */
function openerSelector(opener: HTMLElement): string {
    if (opener.dataset.resultViewer != null) {
        return `[data-result-viewer="${CSS.escape(opener.dataset.resultViewer)}"][data-viewer-locus="${CSS.escape(opener.dataset.viewerLocus ?? "")}"]`;
    }
    if (opener.dataset.geneViewer != null) {
        return "[data-gene-viewer]";
    }
    if (opener.dataset.viewReads != null) {
        return `[data-view-reads="${CSS.escape(opener.dataset.viewReads)}"]`;
    }
    if (opener.dataset.actionId != null) {
        return `[data-action-id="${CSS.escape(opener.dataset.actionId)}"]`;
    }
    return "[data-genome-viewer-open]";
}
