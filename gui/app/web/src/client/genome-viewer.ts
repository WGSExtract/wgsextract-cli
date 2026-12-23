import { viewerRequestProblem, localViewerFiles, localViewerLocus, ViewerFileError, viewerNavigationCopy, type LocalViewerFiles } from "../../../shared/genome-viewer.js";
import { addLibraryTrack, listLibraryTracks, lookupLibraryRsid, releaseLibraryViewer, requestLibraryViewer, type LibraryTrackGroup } from "./genome-viewer-library.js";
import type { StringMap } from "../../../shared/types.js";
import { genomeViewerLabels } from "./genome-viewer-labels.js";
import { escapeAttribute, escapeHTML } from "./dom.js";
import { disablePopupLookups, localPopupHTML, type IgvLocalTrack } from "./genome-viewer-privacy.js";
import { bindScopedViewerControls } from "./genome-viewer-scoped.js";
import { validatedBedGraphTrack, type ViewerTrackConfig } from "../../../shared/viewer-track-records.js";
import { viewerGeneLookup, viewerNavigationLocus, type ViewerGene } from "../../../shared/viewer-genes.js";
import { viewerCytobandSource, type ViewerCytoband } from "../../../shared/viewer-cytobands.js";
import { bindRemoteViewer, remoteViewerForm } from "./genome-viewer-remote-form.js";
import { createCfastaTrack } from "./genome-viewer-cfasta.js";
import {
    decodeTrackLabel,
    findCytobandAtFraction,
    formatCytobandTooltip,
    indexCytobandsByChr,
    renderLibraryTrackList,
    renderTrackBar,
    setTrackViewVisible,
    type IgvTrackViewLike,
    type ManagedTrackEntry,
} from "./genome-viewer-tracks.js";

interface IgvChromAlias {
    aliasRecordCache?: Map<string, Record<string, string>>;
}

interface IgvBrowser {
    root?: HTMLElement;
    referenceFrameList?: { chr?: string; getLocusString(): string }[];
    genome: {
        cytobandSource?: ReturnType<typeof viewerCytobandSource>;
        chromAlias?: IgvChromAlias;
        getSequence?(chr: string, start: number, end: number): Promise<string | undefined>;
    };
    trackViews?: IgvTrackViewLike[];
    addTrack?(track: IgvLocalTrack & Record<string, unknown>): Promise<IgvLocalTrack | undefined>;
    updateViews?(): Promise<void>;
    loadTrack(track: ViewerTrackConfig<File | string>
        | { name: string; type: "annotation"; features: ViewerGene[]; searchable: false }
        | { name: string; type: "annotation"; format: "bed"; url: string; indexURL: string; indexed: true; headers?: Record<string, string>; displayMode: "EXPANDED"; searchable: false }): Promise<IgvLocalTrack | undefined>;
    on(event: "trackclick", handler: typeof localPopupHTML): void;
    on(event: "locuschange", handler: (frames: { getLocusString(): string }[]) => void): void;
    removeTrack(track: IgvLocalTrack): void;
    search(locus: string): Promise<boolean>;
    toSVG?(): string;
    zoomIn(): void;
    zoomOut(): void;
}

interface IgvRuntime {
    createBrowser(host: HTMLElement, options: LocalViewerFiles<File | string> & Record<string, unknown>): Promise<IgvBrowser>;
    removeBrowser(browser: IgvBrowser): void;
}

declare global {
    interface Window {
        igv: IgvRuntime;
    }
}

let browser: IgvBrowser | undefined;
let releaseScopedControls: (() => void) | undefined;
let releaseHeightResize: (() => void) | undefined;
let reapplyHeightResize: (() => void) | undefined;
let remoteActive = false;
let activeSessionID: string | undefined;
let rsidSearchAvailable = false;
let trackProblem: ViewerFileError | undefined;
let geneLookup = new Map<string, string>();
let ideogramVisible = true;
let cytobandIndex = new Map<string, { bands: ViewerCytoband[]; length: number }>();
let managedTracks: ManagedTrackEntry[] = [];
let loadedTrackPaths = new Set<string>();
let trackCounter = 0;
let cachedLibraryGroups: LibraryTrackGroup[] = [];
let cachedLibraryTruncated = false;
let currentPrimaryPath = "";
let currentExtraTrackPaths: string[] = [];
let setRemoteViewerBusy: ((busy: boolean) => void) | undefined;
// A result row's build holds only for the file and position it opened with; editing either drops it.
let requiredBuild = "";
const root = document.querySelector<HTMLElement>("#genome-viewer");
if (!root) {
    throw new Error("Missing genome viewer root.");
}
let strings: StringMap = {};
const text = (key: string) => strings[key] ?? key;

try {
    const labels = await genomeViewerLabels();
    strings = labels.strings;
    document.documentElement.lang = labels.locale;
    document.documentElement.dir = labels.direction;
    const embedded = window.parent !== window;
    const scoped = embedded && location.pathname === "/viewer/context";
    const fromNext = !embedded && new URLSearchParams(location.search).get("from") === "next";
    if (fromNext) {
        try {
            const theme = localStorage.getItem("wgse-next-theme");
            if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
        } catch { /* The system theme still works if browser storage is disabled. */ }
    }
    document.documentElement.toggleAttribute("data-viewer-embedded", embedded);
    document.documentElement.toggleAttribute("data-viewer-scoped", scoped);
    if (scoped) {
        if (labels.theme) document.documentElement.dataset.theme = labels.theme;
        window.addEventListener("message", (event) => {
            if (event.origin === location.origin && event.source === window.parent && event.data?.type === "genomeViewerTheme"
                && (event.data.theme === "light" || event.data.theme === "dark")) {
                document.documentElement.dataset.theme = event.data.theme;
            }
        });
    }
    document.documentElement.toggleAttribute("data-viewer-direct", embedded && Boolean(labels.inputPath));
    document.title = `${text("title")} · WGS Extract`;
    const annotationNotices = `
      <div class="viewer-notices-row">
        ${scoped ? '<div data-viewer-resources class="viewer-resource-bar" hidden></div>' : ""}
        <p data-gene-status class="viewer-notice-compact" role="status" aria-live="polite" hidden></p>
        <p data-rsid-status class="viewer-notice-compact" role="status" aria-live="polite" hidden></p>
        <p data-cytoband-status class="viewer-notice-compact" role="status" aria-live="polite" hidden></p>
      </div>`;
    root.innerHTML = `
      ${scoped ? "" : `<header class="page-header">
        <a class="genome-viewer-back" href="${fromNext ? "/next/viewer" : "/"}">${escapeHTML(text("back"))}</a>
        <h1 class="viewer-title-tip" title="${escapeAttribute(text("limits"))}">${escapeHTML(text("title"))}</h1>
        <p class="viewer-privacy">${escapeHTML(text("privacy"))}</p>
        ${fromNext ? '<p data-viewer-update-error class="inline-error" role="alert" hidden></p>' : ""}
      </header>`}
      ${labels.selectionLabel ? `<p class="viewer-selection-banner" data-viewer-selection>${escapeHTML(labels.selectionLabel)}</p>` : ""}
      ${scoped
        ? `<p data-viewer-status role="status" aria-live="polite">${escapeHTML(text("empty"))}</p>`
        : `<div class="viewer-status-row">
        <p data-viewer-status role="status" aria-live="polite">${escapeHTML(text("empty"))}</p>
        <div data-viewer-resources class="viewer-resource-bar" hidden></div>
      </div>${annotationNotices}`}
      <form data-locus class="viewer-navigation" hidden>
        <label>${escapeHTML(text("navigation"))}<input name="locus" autocomplete="off" spellcheck="false" maxlength="128" aria-describedby="gene-help"></label>
        <button type="submit">${escapeHTML(text("go"))}</button>
        <div class="viewer-zoom">
          <button type="button" data-zoom="in" aria-label="${escapeAttribute(text("zoomIn"))}">+</button>
          <button type="button" data-zoom="out" aria-label="${escapeAttribute(text("zoomOut"))}">−</button>
          <button type="button" data-snapshot title="${escapeAttribute(text("snapshotTooltip"))}">${escapeHTML(text("snapshot"))}</button>
          <button type="button" data-ideogram-toggle class="active" aria-pressed="true" title="${escapeAttribute(text("ideogramTooltip"))}">${escapeHTML(text("ideogram"))}</button>
        </div>
        <p id="gene-help" class="viewer-navigation-help">${escapeHTML(text("geneHelp"))}</p>
      </form>
      <div data-track-bar class="viewer-track-bar" role="toolbar" aria-label="${escapeAttribute(text("trackBarLabel"))}" hidden></div>
      <div data-igv class="viewer-tracks" role="region" aria-label="${escapeAttribute(text("title"))}" hidden></div>
      ${scoped ? `<details data-viewer-notices hidden><summary>${escapeHTML(text("annotationNotices"))}</summary>${annotationNotices}</details>` : ""}
      ${scoped ? "" : `<form data-library class="viewer-files">
        <label>${escapeHTML(text("libraryPath"))}
          <input type="text" name="library-path" dir="ltr" autocomplete="off" spellcheck="false" required aria-describedby="library-help">
        </label>
        <p id="library-help">${escapeHTML(text("libraryHelp"))}</p>
        <label>${escapeHTML(text("extraTracks"))}
          <textarea name="extra-tracks" rows="3" dir="ltr" autocomplete="off" spellcheck="false" aria-describedby="extra-tracks-help"></textarea>
        </label>
        <p id="extra-tracks-help">${escapeHTML(text("extraTracksHelp"))}</p>
        <label>${escapeHTML(text("locus"))}<input name="locus" placeholder="chr1:1000-2000" autocomplete="off" spellcheck="false"></label>
        <div><button type="submit" class="action-button primary">${escapeHTML(text("openLibrary"))}</button></div>
      </form>
      <form data-files class="viewer-files">
        <label>${escapeHTML(text("reference"))}
          <input type="file" name="reference" multiple accept=".fa,.fasta,.fna,.gz,.fai,.gzi" aria-describedby="reference-help">
        </label>
        <p id="reference-help">${escapeHTML(text("referenceHelp"))}</p>
        <label>${escapeHTML(text("tracks"))}
          <input type="file" name="tracks" multiple accept=".bam,.cram,.gz,.bgz,.bai,.csi,.crai,.tbi" aria-describedby="tracks-help">
        </label>
        <p id="tracks-help">${escapeHTML(text("tracksHelp"))}</p>
        <label>${escapeHTML(text("locus"))}
          <input type="text" name="locus" placeholder="chr1:1000-2000" autocomplete="off" spellcheck="false">
        </label>
        <div><button type="submit" class="action-button primary">${escapeHTML(text("open"))}</button></div>
      </form>
      ${remoteViewerForm(text)}`}
      <div data-cytoband-tooltip class="viewer-cytoband-tooltip" role="tooltip" hidden></div>
      <dialog data-add-track-dialog class="viewer-track-dialog" aria-labelledby="viewer-add-track-title">
        <div class="viewer-dialog-header">
          <h2 id="viewer-add-track-title">${escapeHTML(text("addTrackTitle"))}</h2>
          <button type="button" class="viewer-dialog-close" data-dialog-close aria-label="${escapeAttribute(text("close"))}">×</button>
        </div>
        <div class="viewer-dialog-body">
          <input type="search" data-dialog-filter class="viewer-dialog-filter" placeholder="${escapeAttribute(text("addTrackFilter"))}" autocomplete="off" spellcheck="false">
          <p data-dialog-error class="inline-error" role="alert" hidden></p>
          <p data-library-incomplete role="status" hidden></p>
          <div data-dialog-list class="viewer-dialog-groups"></div>
        </div>
        <div class="viewer-dialog-footer">
          <button type="button" data-dialog-close>${escapeHTML(text("close"))}</button>
        </div>
      </dialog>
      <footer><p><a href="/vendor/igv/LICENSE">igv.js 3.8.10 · MIT</a></p></footer>`;
    const navigation = required<HTMLFormElement>("[data-locus]");
    const host = required<HTMLElement>("[data-igv]");
    if (fromNext) bindNextUpdateMenu(required<HTMLElement>("[data-viewer-update-error]"));
    // igv's context menus contain BLAT actions that transmit read sequences. This slice exposes only local inspection.
    host.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        event.stopImmediatePropagation();
    }, true);
    host.addEventListener("click", (event) => {
        if (event.composedPath().some((element) => element instanceof HTMLAnchorElement)) {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    }, true);
    bindCytobandTooltip(host);
    bindTrackBarControls();
    navigation.addEventListener("submit", (event) => {
        event.preventDefault();
        void goToLocus(navigation.querySelector<HTMLInputElement>("input")?.value ?? "");
    });
    navigation.querySelectorAll<HTMLButtonElement>("[data-zoom]").forEach((button) => {
        button.addEventListener("click", () => button.dataset.zoom === "in" ? browser?.zoomIn() : browser?.zoomOut());
    });
    navigation.querySelector<HTMLButtonElement>("[data-snapshot]")?.addEventListener("click", () => {
        void captureViewerSnapshot(navigation.querySelector<HTMLInputElement>('[name="locus"]')?.value ?? "");
    });
    navigation.querySelector<HTMLButtonElement>("[data-ideogram-toggle]")?.addEventListener("click", () => {
        setIdeogramVisible(!ideogramVisible);
    });
    window.addEventListener("pagehide", dispose);
    if (scoped) {
        const resize = new ResizeObserver(() => {
            window.parent.postMessage({ type: "genomeViewerSize", height: Math.ceil(root.getBoundingClientRect().height) }, location.origin);
        });
        resize.observe(root);
        window.addEventListener("pagehide", () => resize.disconnect(), { once: true });
        const session = labels.session;
        if (session) void openTracks(session.files, session.locus, navigation, host, session.id);
        else status("libraryUnavailable", true);
    } else {
        bindManualForms(root, labels, navigation, host);
    }
} catch (error) {
    root.textContent = error instanceof Error ? error.message : String(error);
}

function bindManualForms(root: HTMLElement, labels: Awaited<ReturnType<typeof genomeViewerLabels>>, navigation: HTMLFormElement, host: HTMLElement) {
    const filesForm = required<HTMLFormElement>("[data-files]");
    const libraryForm = required<HTMLFormElement>("[data-library]");
    setRemoteViewerBusy = bindRemoteViewer(root, text, status, async (session) => {
        currentPrimaryPath = "";
        currentExtraTrackPaths = [];
        await openTracks(session.files, session.locus, navigation, host);
    }, () => {
        if (!remoteActive) return;
        dispose();
        navigation.hidden = true;
        host.hidden = true;
    }, setBusy);
    // Extra tracks don't move the position, so they keep the build the row requires.
    libraryForm.addEventListener("input", (event) => {
        if (event.target instanceof HTMLInputElement && ["library-path", "locus"].includes(event.target.name)) requiredBuild = "";
    });
    libraryForm.addEventListener("submit", (event) => {
        event.preventDefault();
        void openLibrary(libraryForm, navigation, host);
    });
    filesForm.addEventListener("submit", (event) => {
        event.preventDefault();
        void openFiles(filesForm, navigation, host);
    });
    root.addEventListener("click", (event) => {
        const button = event.target instanceof Element ? event.target.closest<HTMLButtonElement>("[data-viewer-install]") : null;
        if (!button || button.disabled) return;
        const resource = button.dataset.viewerInstall ?? "";
        const build = button.dataset.viewerBuild ?? "";
        if (!resource) return;
        const pills = [...root.querySelectorAll<HTMLButtonElement>("[data-viewer-install]")];
        const prevLabel = button.textContent ?? "";
        pills.forEach((pill) => { pill.disabled = true; });
        button.textContent = `Installing ${prevLabel.replace(/^Missing\s+/i, "")}…`;
        status("loading");
        void requestViewerInstall(resource, build).then((res) => {
            if (!res.ok) {
                pills.forEach((pill) => { pill.disabled = false; });
                button.textContent = prevLabel;
                const el = required<HTMLElement>("[data-viewer-status]");
                el.textContent = res.error || "Could not install resource.";
                el.classList.add("inline-error");
                el.setAttribute("role", "alert");
                return;
            }
            const currentLocus = navigation.querySelector<HTMLInputElement>('[name="locus"]')?.value.trim();
            if (currentLocus) {
                const libLocus = libraryForm.querySelector<HTMLInputElement>('[name="locus"]');
                if (libLocus) libLocus.value = currentLocus;
            }
            void openLibrary(libraryForm, navigation, host, Boolean(labels.extraTracks?.length));
        });
    });
    if (labels.inputPath) {
        required<HTMLInputElement>('[name="library-path"]').value = labels.inputPath;
        if (labels.extraTracks?.length) {
            required<HTMLTextAreaElement>('[data-library] [name="extra-tracks"]').value = labels.extraTracks.join("\n");
        }
        required<HTMLInputElement>('[data-library] [name="locus"]').value = labels.locus ?? "";
        requiredBuild = labels.build ?? "";
        void openLibrary(libraryForm, navigation, host, Boolean(labels.extraTracks?.length));
    }
}

function bindNextUpdateMenu(problem: HTMLElement) {
    const tauri = (window as Window & { __TAURI__?: { core: { invoke: (name: string) => Promise<unknown> } } }).__TAURI__;
    if (!tauri) return;
    window.addEventListener("wgsextract-gui-check-for-updates", () => {
        problem.hidden = true;
        // The native menu command enforces the app's network settings.
        void tauri.core.invoke("gfc_update_check_from_menu").catch((error: unknown) => {
            problem.textContent = String(error);
            problem.hidden = false;
        });
    });
}

function requestViewerInstall(resource: string, build: string): Promise<{ ok: boolean; error?: string }> {
    if (window.parent === window) {
        return Promise.resolve({ ok: false, error: "Install from the Reference Data page." });
    }
    const requestID = `viewer-install-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    return new Promise((resolve) => {
        const onMessage = (event: MessageEvent) => {
            if (event.origin !== location.origin || event.source !== window.parent
                || event.data?.type !== "genomeViewerInstallResult" || event.data.requestID !== requestID) {
                return;
            }
            window.removeEventListener("message", onMessage);
            const res = event.data.result as { ok?: boolean; error?: string } | undefined;
            resolve({ ok: Boolean(res?.ok), ...(typeof res?.error === "string" ? { error: res.error } : {}) });
        };
        window.addEventListener("message", onMessage);
        window.parent.postMessage({ type: "genomeViewerInstallResource", requestID, resource, build }, location.origin);
    });
}

function required<T extends Element>(selector: string): T {
    const element = root?.querySelector<T>(selector);
    if (!element) {
        throw new Error(`Missing viewer element: ${selector}`);
    }
    return element;
}

function showViewerProblem(element: HTMLElement, key: string, fileName = "") {
    element.textContent = text(key).replace("%{file}", fileName);
    if (key !== "setupRequired") return;
    const link = document.createElement("a");
    link.textContent = text("openSetup");
    link.href = new URLSearchParams(location.search).get("from") === "next" || location.pathname === "/viewer/context" ? "/next/setup" : "/classic/?setup=1";
    link.addEventListener("click", event => {
        if (window.parent === window) return;
        event.preventDefault();
        window.parent.postMessage({ type: "genomeViewerSetup" }, location.origin);
    });
    element.append(" ", link);
}

function status(key: string, isError = false, fileName = "") {
    const element = required<HTMLElement>("[data-viewer-status]");
    showViewerProblem(element, key, fileName);
    element.classList.toggle("inline-error", isError);
    element.setAttribute("role", isError ? "alert" : "status");
}

function readyStatus() {
    if (trackProblem) status(trackProblem.code, true, trackProblem.fileName);
    else status(remoteActive ? "remoteReady" : "ready");
}

async function openFiles(form: HTMLFormElement, navigation: HTMLFormElement, host: HTMLElement) {
    try {
        const files = localViewerFiles(
            [...(required<HTMLInputElement>('[name="reference"]').files ?? [])],
            [...(required<HTMLInputElement>('[name="tracks"]').files ?? [])],
        );
        const locus = localViewerLocus(form.querySelector<HTMLInputElement>('[name="locus"]')?.value ?? "");
        currentPrimaryPath = "";
        currentExtraTrackPaths = [];
        await releaseLibraryViewer();
        await openTracks(files, locus, navigation, host);
    } catch (error) {
        status(error instanceof ViewerFileError ? error.code : "loadFailed", true, error instanceof ViewerFileError ? error.fileName : "");
    }
}

async function openLibrary(form: HTMLFormElement, navigation: HTMLFormElement, host: HTMLElement, autoExtraTracks = false) {
    setBusy(true);
    dispose();
    navigation.hidden = true;
    host.hidden = true;
    status("loading");
    try {
        const primaryPath = required<HTMLInputElement>('[name="library-path"]').value;
        const requestedLocus = form.querySelector<HTMLInputElement>('[name="locus"]')?.value ?? "";
        let extraTracks = (form.querySelector<HTMLTextAreaElement>('[name="extra-tracks"]')?.value ?? "")
            .split(/\r?\n/).map((value) => value.trim()).filter(Boolean);
        let result = await requestLibraryViewer(primaryPath, requestedLocus, extraTracks, requiredBuild);
        // When extra tracks were auto-preselected from a library entry, skip any unindexed/unsupported extra track
        // rather than blocking the primary track from opening.
        while (autoExtraTracks && "problem" in result && result.problem.startsWith("track") && extraTracks.length > 0) {
            const badName = (result.fileName ?? "").toLowerCase();
            const filtered = badName
                ? extraTracks.filter((item) => !item.toLowerCase().endsWith(badName) && !`${item.toLowerCase()}.fai`.endsWith(badName) && !`${item.toLowerCase()}.gzi`.endsWith(badName))
                : [];
            extraTracks = filtered.length < extraTracks.length ? filtered : [];
            required<HTMLTextAreaElement>('[data-library] [name="extra-tracks"]').value = extraTracks.join("\n");
            result = await requestLibraryViewer(primaryPath, requestedLocus, extraTracks, requiredBuild);
        }
        if ("problem" in result) {
            status(result.problem, true, result.fileName ?? "");
            return;
        }
        const locusField = form.querySelector<HTMLInputElement>('[name="locus"]');
        if (locusField && !locusField.value.trim()) {
            locusField.value = result.locus;
        }
        currentPrimaryPath = primaryPath.trim();
        currentExtraTrackPaths = [...extraTracks];
        await openTracks(result.files, result.locus, navigation, host, result.id);
        window.scrollTo({ top: 0 });
    } catch (error) {
        status(viewerRequestProblem(error, "libraryUnavailable").problem, true);
    } finally {
        setBusy(false);
    }
}

function setBusy(busy: boolean) {
    root?.querySelectorAll<HTMLInputElement | HTMLButtonElement | HTMLTextAreaElement>("form:not([data-remote-form]) :is(input, button, textarea)").forEach((element) => { element.disabled = busy; });
    setRemoteViewerBusy?.(busy);
}

async function openTracks(files: LocalViewerFiles<File | string>, locus: string, navigation: HTMLFormElement, host: HTMLElement, sessionID?: string) {
    try {
        setBusy(true);
        navigation.hidden = true;
        host.hidden = false;
        host.setAttribute("aria-busy", "true");
        status("loading");
        dispose();
        remoteActive = files.reference.id === "remote";
        activeSessionID = sessionID;
        rsidSearchAvailable = Boolean(sessionID && files.rsids?.available);
        trackProblem = undefined;
        geneLookup = viewerGeneLookup(files.genes?.features ?? []);
        const genesAvailable = geneLookup.size > 0;
        const navCopy = viewerNavigationCopy(genesAvailable, rsidSearchAvailable);
        const navHelp = required<HTMLElement>("#gene-help");
        navHelp.textContent = text(navCopy.helpKey);
        const navLabel = navigation.querySelector<HTMLLabelElement>("label");
        const navInput = navigation.querySelector<HTMLInputElement>('[name="locus"]');
        if (navLabel && navInput) {
            if (navLabel.firstChild?.nodeType === Node.TEXT_NODE) {
                navLabel.firstChild.textContent = text(navCopy.labelKey);
            }
            navInput.placeholder = navCopy.placeholder;
        }
        const setCompactNotice = (el: HTMLElement, messages: string[]) => {
            const cleaned = messages.map((m) => m.trim()).filter(Boolean);
            if (!cleaned.length) {
                el.textContent = "";
                el.removeAttribute("title");
                el.hidden = true;
                return;
            }
            const summaries: string[] = [];
            const details: string[] = [];
            for (const msg of cleaned) {
                const match = /^(.+?\.)\s+(.+)$/s.exec(msg);
                const first = match?.[1];
                const rest = match?.[2];
                if (first && rest) {
                    summaries.push(first);
                    details.push(rest);
                } else {
                    summaries.push(msg);
                }
            }
            el.textContent = summaries.join(" ");
            if (details.length) el.title = details.join(" ");
            else el.removeAttribute("title");
            el.hidden = false;
        };
        const geneNotices = (files.genes?.notices ?? [])
            .map((notice) => text(notice.code).replace("%{file}", notice.fileName));
        const transcriptNotices = (files.transcripts?.notices ?? [])
            .map((notice) => text(notice.code).replace("%{file}", notice.fileName).replace("%{command}", notice.command));
        const rsidNotices = (files.rsids?.notices ?? [])
            .map((notice) => text(notice.code).replaceAll("%{file}", notice.fileName).replaceAll("%{build}", notice.build));
        const cytobandNotices = (files.cytobands?.notices ?? [])
            .map((notice) => text(notice.code).replace("%{file}", notice.fileName).replace("%{command}", notice.command));
        const inferredBuild = files.rsids?.notices?.find((n) => n.build)?.build
            || (requiredBuild === "hg19" || requiredBuild === "hg38" ? requiredBuild : "");
        const resourceBar = root?.querySelector<HTMLElement>("[data-viewer-resources]");
        const geneStatus = required<HTMLElement>("[data-gene-status]");
        const rsidStatus = required<HTMLElement>("[data-rsid-status]");
        const cytobandStatus = required<HTMLElement>("[data-cytoband-status]");
        const isLocalLibrary = Boolean(sessionID);
        if (resourceBar && isLocalLibrary) {
            geneStatus.hidden = true;
            rsidStatus.hidden = true;
            cytobandStatus.hidden = true;
            const genesInstalled = (files.genes?.features?.length ?? 0) > 0;
            const transcriptsInstalled = typeof files.transcripts?.url === "string";
            const rsidsInstalled = Boolean(files.rsids?.available);
            const cytobandsInstalled = (files.cytobands?.features?.length ?? 0) > 0;
            const pill = (resource: string, name: string, installed: boolean, tooltipText: string) => {
                if (installed) {
                    return `<button type="button" class="viewer-resource-pill installed" aria-disabled="true" data-tip="${escapeAttribute(tooltipText)}" title="${escapeAttribute(tooltipText)}">Installed ${escapeHTML(name)}</button>`;
                }
                const firstSentence = tooltipText.split(/(?<=\.)\s+/)[0]?.trim() ?? "";
                const prefix = firstSentence ? `${firstSentence} ` : `${name} is not installed. `;
                const tip = `${prefix}Click this button to install and reload now, or download it via Reference Data and reload the page.`;
                return `<button type="button" class="viewer-resource-pill missing" data-viewer-install="${escapeAttribute(resource)}" data-viewer-build="${escapeAttribute(inferredBuild)}" data-tip="${escapeAttribute(tip)}" title="${escapeAttribute(tip)}">Missing ${escapeHTML(name)}</button>`;
            };
            resourceBar.innerHTML = [
                pill("gene-map", "Gene Map", genesInstalled, genesInstalled ? "RefSeq gene spans installed." : geneNotices.join(" ")),
                pill("transcripts", "Transcripts", transcriptsInstalled, transcriptsInstalled ? "RefSeq transcripts installed." : transcriptNotices.join(" ")),
                pill("dbsnp", "dbSNP rsIDs", rsidsInstalled, rsidsInstalled ? "Offline dbSNP rsID search installed." : rsidNotices.join(" ")),
                pill("cytobands", "Cytobands", cytobandsInstalled, cytobandsInstalled ? "Chromosome cytobands installed." : cytobandNotices.join(" ")),
            ].join("");
            resourceBar.hidden = false;
        } else {
            if (resourceBar) {
                resourceBar.innerHTML = "";
                resourceBar.hidden = true;
            }
            setCompactNotice(geneStatus, [...geneNotices, ...transcriptNotices]);
            setCompactNotice(rsidStatus, rsidNotices);
            setCompactNotice(cytobandStatus, cytobandNotices);
        }
        const notices = root?.querySelector<HTMLElement>("[data-viewer-notices]");
        if (notices) notices.hidden = (resourceBar?.hidden ?? true) && geneStatus.hidden && rsidStatus.hidden && cytobandStatus.hidden;
        const cytobands = files.cytobands?.features ?? [];
        cytobandIndex = indexCytobandsByChr(cytobands);
        ideogramVisible = true;
        syncIdeogramButton();
        browser = await window.igv.createBrowser(host, {
            ...files,
            tracks: [],
            locus,
            loadDefaultGenomes: false,
            genomeList: [],
            queryParametersSupported: false,
            search: false,
            showNavigation: false,
            showIdeogram: true,
            showSVGButton: false,
        });
        registerSexChromosomeAliases(browser.genome.chromAlias);
        // igv skips URL cytobands when wholeGenomeView is false. Attach its
        // in-memory source before search rebuilds the ideogram's viewports.
        if (cytobands.length) browser.genome.cytobandSource = viewerCytobandSource(cytobands);
        browser.on("trackclick", localPopupHTML);
        browser.on("locuschange", ([frame]) => {
            hideCytobandTooltip();
            if (!frame) return;
            const nextLocus = frame.getLocusString().replaceAll(",", "");
            const locusInput = navigation.querySelector<HTMLInputElement>('[name="locus"]');
            if (locusInput && document.activeElement !== locusInput) {
                locusInput.value = nextLocus;
            }
        });
        if (!await browser.search(locus)) {
            dispose();
            throw new ViewerFileError("locusNotFound");
        }
        const [primaryTrack, ...secondaryTracks] = files.tracks;
        const scoped = document.documentElement.hasAttribute("data-viewer-scoped");
        const loadPrimary = () => primaryTrack ? loadLocalTrack(primaryTrack, scoped) : Promise.resolve(undefined);
        const primary = await loadPrimary();
        let primaryManagedID = "";
        if (primary && primaryTrack) {
            primaryManagedID = registerManagedTrack(primaryTrack.name, primary, currentPrimaryPath || undefined);
        }
        if (files.genes?.features.length) {
            const loaded = await browser.loadTrack({ name: text("geneTrack"), type: "annotation", features: files.genes.features, searchable: false });
            if (!loaded) throw new Error("Gene spans could not be loaded.");
            disablePopupLookups(loaded);
            registerManagedTrack(text("geneTrack"), loaded);
        }
        const transcripts = files.transcripts;
        if (typeof transcripts?.url === "string" && typeof transcripts.indexURL === "string") {
            const loaded = await browser.loadTrack({
                name: text("transcriptTrack"), type: "annotation", format: "bed", url: transcripts.url, indexURL: transcripts.indexURL,
                indexed: true, ...(transcripts.headers ? { headers: transcripts.headers } : {}), displayMode: "EXPANDED", searchable: false,
            });
            if (!loaded) throw new Error("Transcript models could not be loaded.");
            disablePopupLookups(loaded);
            registerManagedTrack(text("transcriptTrack"), loaded);
        }
        for (let i = 0; i < secondaryTracks.length; i++) {
            const track = secondaryTracks[i];
            if (!track) continue;
            const loaded = await loadLocalTrack(track);
            registerManagedTrack(track.name, loaded, currentExtraTrackPaths[i]);
        }
        for (const p of [currentPrimaryPath, ...currentExtraTrackPaths]) {
            if (p) loadedTrackPaths.add(p.toLowerCase());
        }
        refreshTrackBar();
        required<HTMLInputElement>('[data-locus] [name="locus"]').value = locus;
        navigation.hidden = scoped;
        readyStatus();
        if (scoped) {
            releaseScopedControls = bindScopedViewerControls(browser, primary, {
                locus, label: text(navCopy.labelKey), placeholder: navCopy.placeholder,
            }, goToLocus, async () => {
                const loaded = await loadPrimary();
                if (loaded) readyStatus();
                return loaded;
            }, () => status("loadFailed", true), () => {
                void captureViewerSnapshot(required<HTMLInputElement>('[data-locus] [name="locus"]').value || locus);
            }, (visible) => {
                setIdeogramVisible(visible);
            }, (visible) => setManagedTrackVisible(primaryManagedID, visible));
        } else {
            if (typeof files.reference.fastaURL === "string") {
                const info = document.createElement("span");
                info.textContent = ` ${text(remoteActive ? "remoteReferenceSelected" : "automaticReference").replace("%{file}", files.reference.name)}`;
                required<HTMLElement>("[data-viewer-status]").append(info);
            }
            const resizer = bindViewerHeightResize(host, browser, primary);
            releaseHeightResize = resizer.release;
            reapplyHeightResize = resizer.apply;
        }
    } catch (error) {
        status(error instanceof ViewerFileError ? error.code : "loadFailed", true, error instanceof ViewerFileError ? error.fileName : "");
        if (!(error instanceof ViewerFileError)) {
            dispose();
            console.error("Genome viewer:", error);
        }
    } finally {
        setBusy(false);
        host.setAttribute("aria-busy", "false");
        host.hidden = !browser;
    }
}

async function goToLocus(value: string) {
    try {
        const raw = value.trim();
        let locus: string;
        if (/^rs\d+$/i.test(raw) && activeSessionID) {
            const found = await lookupLibraryRsid(activeSessionID, raw);
            if ("problem" in found) {
                throw new ViewerFileError(found.problem);
            }
            locus = found.locus;
        } else {
            try {
                locus = viewerNavigationLocus(raw, geneLookup);
            } catch (navErr) {
                if (activeSessionID && /^[A-Za-z][A-Za-z0-9_.:-]{1,63}$/.test(raw)) {
                    const found = await lookupLibraryRsid(activeSessionID, raw);
                    if (!("problem" in found)) {
                        locus = found.locus;
                    } else {
                        throw navErr;
                    }
                } else {
                    throw navErr;
                }
            }
        }
        if (!await browser?.search(locus)) {
            throw new ViewerFileError("locusNotFound");
        }
        reapplyVisibilityState();
        required<HTMLInputElement>('[data-locus] [name="locus"]').value = locus;
        readyStatus();
    } catch (error) {
        status(error instanceof ViewerFileError ? error.code : "loadFailed", true);
    }
}

const NUCLEOTIDE_COLORS: Record<string, string> = {
    A: "rgb(0, 200, 0)",
    C: "rgb(0, 0, 200)",
    T: "rgb(255, 0, 0)",
    G: "rgb(209, 113, 5)",
    N: "rgb(80, 80, 80)",
};

function variantNucleotideColor(variant: {
    type?: string;
    referenceBases?: string;
    alternateBases?: string | string[];
    calls?: Record<string, { genotype?: (number | string)[] }>;
}): string {
    if (variant.type === "NONVARIANT") return "rgb(200, 200, 215)";
    const ref = (variant.referenceBases ?? "").trim();
    const rawAlts = typeof variant.alternateBases === "string"
        ? variant.alternateBases.split(",")
        : Array.isArray(variant.alternateBases)
            ? variant.alternateBases
            : [];
    const alts = rawAlts.map((a) => a.trim()).filter((a) => a && a !== "." && a !== "<NON_REF>" && a !== "*");
    if (!alts.length) return "rgb(200, 200, 215)";
    let chosenAlt = alts[0] ?? "";
    if (variant.calls && alts.length > 1) {
        for (const call of Object.values(variant.calls)) {
            const idx = call?.genotype?.find((g): g is number => typeof g === "number" && g > 0);
            const raw = idx !== undefined ? rawAlts[idx - 1] : undefined;
            if (raw) {
                const candidate = raw.trim();
                if (candidate && candidate !== "." && candidate !== "<NON_REF>" && candidate !== "*") {
                    chosenAlt = candidate;
                    break;
                }
            }
        }
    }
    if (ref.length === 1 && chosenAlt.length === 1) {
        return NUCLEOTIDE_COLORS[chosenAlt.toUpperCase()] ?? "rgb(0, 0, 150)";
    }
    if (chosenAlt.length > ref.length && !chosenAlt.startsWith("<")) return "rgb(148, 0, 211)";
    if (chosenAlt.length < ref.length || chosenAlt === "<DEL>") return "rgb(80, 80, 80)";
    return "rgb(0, 0, 150)";
}

function registerSexChromosomeAliases(chromAlias: IgvChromAlias | undefined) {
    const cache = chromAlias?.aliasRecordCache;
    if (!cache) return;
    for (const [ucsc, assembly] of [["chrX", "X"], ["chrY", "Y"], ["chrM", "MT"]] as const) {
        const record = cache.get(ucsc) ?? cache.get(assembly);
        if (!record) continue;
        const alias = record.chr === ucsc ? assembly : ucsc;
        if (!cache.has(alias)) {
            record.assembly = alias;
            cache.set(alias, record);
            cache.set(alias.toLowerCase(), record);
        }
    }
}

function bindViewerHeightResize(host: HTMLElement, activeBrowser: IgvBrowser, primary: IgvLocalTrack | undefined): { release: () => void; apply: () => void } {
    let raf = 0;
    const apply = () => {
        raf = 0;
        const footer = root?.querySelector("footer");
        const footerHeight = footer ? footer.getBoundingClientRect().height + 16 : 36;
        const available = Math.floor(window.innerHeight - host.getBoundingClientRect().top - footerHeight);
        if (available < 240) return;
        const views = activeBrowser.trackViews ?? [];
        const primaryView = primary ? views.find((view) => view.track === primary) : views[views.length - 1];
        if (!primaryView?.setTrackHeight) return;
        const primaryType = primaryView.track?.type;
        if (primaryType !== "alignment") return;
        const primaryHeight = primaryView.viewports?.[0]?.viewportElement?.getBoundingClientRect().height
            || primaryView.outerScroll?.getBoundingClientRect().height
            || primaryView.track?.height
            || 300;
        const contentEl = activeBrowser.root ?? host.shadowRoot?.querySelector<HTMLElement>(".igv-container");
        const contentHeight = contentEl?.getBoundingClientRect().height ?? 0;
        const otherChrome = contentHeight > primaryHeight
            ? Math.ceil(contentHeight - primaryHeight)
            : 160;
        const target = Math.max(240, available - otherChrome - 8);
        if (primaryView.track) {
            primaryView.track.autoHeight = false;
            primaryView.track.maxHeight = Math.max(target, primaryView.track.maxHeight ?? 0);
        }
        primaryView.setTrackHeight(target, true);
    };
    const schedule = () => {
        if (!raf) raf = requestAnimationFrame(apply);
    };
    schedule();
    const initialTimer = window.setTimeout(schedule, 200);
    window.addEventListener("resize", schedule);
    return {
        apply: schedule,
        release: () => {
            window.clearTimeout(initialTimer);
            if (raf) cancelAnimationFrame(raf);
            window.removeEventListener("resize", schedule);
        },
    };
}

async function loadLocalTrack(track: LocalViewerFiles<File | string>["tracks"][number], fixed = false): Promise<IgvLocalTrack> {
    if (track.type === "cfasta") {
        if (!browser?.addTrack) {
            throw new Error("Track could not be loaded.");
        }
        const custom = createCfastaTrack(browser, track, !fixed);
        await browser.addTrack(custom);
        await browser.updateViews?.();
        disablePopupLookups(custom);
        return custom;
    }
    const config = validatedBedGraphTrack(track, (error) => {
        trackProblem = error;
        status(error.code, true, error.fileName);
    });
    const variantColor = config.type === "variant" || config.format === "vcf" ? { color: variantNucleotideColor } : {};
    const loaded = await browser?.loadTrack({ ...config, ...variantColor, ...(fixed ? { removable: false } : {}) });
    if (!loaded) {
        throw new Error("Track could not be loaded.");
    }
    disablePopupLookups(loaded);
    return loaded;
}

function registerManagedTrack(rawName: string, track: IgvLocalTrack, path?: string): string {
    const id = `track-${++trackCounter}`;
    managedTracks.push({
        id,
        label: decodeTrackLabel(rawName),
        ...(path ? { path } : {}),
        track,
        visible: true,
    });
    return id;
}

function setManagedTrackVisible(id: string, visible: boolean): boolean {
    const entry = managedTracks.find((item) => item.id === id);
    if (!entry || !browser) return false;
    entry.visible = visible;
    const view = browser.trackViews?.find((tv) => tv.track === entry.track);
    setTrackViewVisible(view, entry.visible);
    if (entry.visible) void browser.updateViews?.();
    refreshTrackBar();
    reapplyHeightResize?.();
    return entry.visible;
}

function refreshTrackBar() {
    const bar = root?.querySelector<HTMLElement>("[data-track-bar]");
    if (!bar) return;
    renderTrackBar(bar, managedTracks, {
        canAddTrack: Boolean(activeSessionID && !remoteActive),
        addTrackLabel: text("addTrack"),
        addTrackTooltip: text("addTrackTooltip"),
        hideLabel: text("hideTrack"),
        showLabel: text("showTrack"),
    });
}

function syncIdeogramButton() {
    const button = root?.querySelector<HTMLButtonElement>("[data-ideogram-toggle]");
    if (!button) return;
    button.setAttribute("aria-pressed", ideogramVisible ? "true" : "false");
    button.classList.toggle("active", ideogramVisible);
}

function setIdeogramVisible(visible: boolean) {
    ideogramVisible = visible;
    syncIdeogramButton();
    if (!visible) hideCytobandTooltip();
    const ideogramView = browser?.trackViews?.find((view) => view.track?.id === "ideogram" || view.track?.type === "ideogram");
    setTrackViewVisible(ideogramView, visible);
    reapplyHeightResize?.();
}

function reapplyVisibilityState() {
    if (!browser) return;
    if (!ideogramVisible) {
        const ideogramView = browser.trackViews?.find((view) => view.track?.id === "ideogram" || view.track?.type === "ideogram");
        setTrackViewVisible(ideogramView, false);
    }
    for (const entry of managedTracks) {
        if (!entry.visible) {
            const view = browser.trackViews?.find((tv) => tv.track === entry.track);
            setTrackViewVisible(view, false);
        }
    }
}

function hideCytobandTooltip() {
    const tip = root?.querySelector<HTMLElement>("[data-cytoband-tooltip]");
    if (tip) {
        tip.hidden = true;
        tip.textContent = "";
    }
}

function bindCytobandTooltip(host: HTMLElement) {
    host.addEventListener("mousemove", (event) => {
        if (!ideogramVisible || cytobandIndex.size === 0 || !browser) {
            hideCytobandTooltip();
            return;
        }
        // igv.js renders inside host's shadow root, so event.target is retargeted to host.
        const canvas = event.composedPath().find(
            (el): el is HTMLCanvasElement => el instanceof HTMLCanvasElement && el.classList.contains("igv-ideogram-canvas"),
        );
        if (!canvas) {
            hideCytobandTooltip();
            return;
        }
        const chr = browser.referenceFrameList?.[0]?.chr ?? "";
        const rect = canvas.getBoundingClientRect();
        if (!chr || rect.width <= 0) {
            hideCytobandTooltip();
            return;
        }
        const band = findCytobandAtFraction(cytobandIndex, chr, (event.clientX - rect.left) / rect.width);
        const tip = root?.querySelector<HTMLElement>("[data-cytoband-tooltip]");
        if (!band || !tip) {
            hideCytobandTooltip();
            return;
        }
        tip.textContent = formatCytobandTooltip(chr, band);
        tip.hidden = false;
        const tipRect = tip.getBoundingClientRect();
        const left = Math.max(8, Math.min(window.innerWidth - tipRect.width - 8, event.clientX - tipRect.width / 2));
        const top = Math.min(window.innerHeight - tipRect.height - 8, rect.bottom + 6);
        tip.style.left = `${Math.round(left)}px`;
        tip.style.top = `${Math.round(top)}px`;
    });
    host.addEventListener("mouseleave", hideCytobandTooltip);
}

function addTrackDialogText() {
    return {
        title: text("addTrackTitle"),
        filterPlaceholder: text("addTrackFilter"),
        loading: text("addTrackLoading"),
        empty: text(cachedLibraryTruncated ? "addTrackNotListed" : "addTrackEmpty"),
        loaded: text("addTrackLoaded"),
        onlineOnly: text("addTrackOnlineOnly"),
        needsFix: text("addTrackNeedsFix"),
        close: text("close"),
    };
}

function bindTrackBarControls() {
    const bar = root?.querySelector<HTMLElement>("[data-track-bar]");
    const dialog = root?.querySelector<HTMLDialogElement>("[data-add-track-dialog]");
    const filterInput = dialog?.querySelector<HTMLInputElement>("[data-dialog-filter]");
    const listContainer = dialog?.querySelector<HTMLElement>("[data-dialog-list]");
    const dialogError = dialog?.querySelector<HTMLElement>("[data-dialog-error]");
    const incompleteNotice = dialog?.querySelector<HTMLElement>("[data-library-incomplete]");
    const setLibraryTruncated = (truncated: boolean) => {
        cachedLibraryTruncated = truncated;
        if (incompleteNotice) {
            incompleteNotice.hidden = !truncated;
            incompleteNotice.textContent = truncated ? text("addTrackIncomplete") : "";
        }
    };

    bar?.addEventListener("click", (event) => {
        const toggleBtn = event.target instanceof Element ? event.target.closest<HTMLButtonElement>("[data-track-toggle]") : null;
        if (toggleBtn) {
            const id = toggleBtn.dataset.trackToggle ?? "";
            const entry = managedTracks.find((item) => item.id === id);
            if (!entry || !browser) return;
            const nowVisible = setManagedTrackVisible(id, !entry.visible);
            if (document.documentElement.hasAttribute("data-viewer-scoped") && managedTracks[0]?.id === id) {
                window.parent.postMessage({ type: "genomeViewerTrack", visible: nowVisible }, location.origin);
            }
            return;
        }
        const addBtn = event.target instanceof Element ? event.target.closest<HTMLButtonElement>("[data-add-track]") : null;
        if (addBtn && dialog && listContainer) {
            setLibraryTruncated(false);
            if (dialogError) {
                dialogError.textContent = "";
                dialogError.hidden = true;
            }
            if (filterInput) filterInput.value = "";
            listContainer.innerHTML = `<p class="viewer-dialog-empty">${escapeHTML(text("addTrackLoading"))}</p>`;
            dialog.showModal();
            filterInput?.focus();
            void listLibraryTracks()
                .then((res) => {
                    cachedLibraryGroups = res.groups ?? [];
                    setLibraryTruncated(res.truncated === true);
                    renderLibraryTrackList(listContainer, cachedLibraryGroups, loadedTrackPaths, filterInput?.value ?? "", addTrackDialogText());
                })
                .catch(() => {
                    cachedLibraryGroups = [];
                    setLibraryTruncated(false);
                    renderLibraryTrackList(listContainer, [], loadedTrackPaths, "", addTrackDialogText());
                });
        }
    });

    filterInput?.addEventListener("input", () => {
        if (!listContainer) return;
        renderLibraryTrackList(listContainer, cachedLibraryGroups, loadedTrackPaths, filterInput.value, addTrackDialogText());
    });

    dialog?.addEventListener("click", (event) => {
        if (event.target === dialog) {
            dialog.close();
            return;
        }
        const closeBtn = event.target instanceof Element ? event.target.closest<HTMLButtonElement>("[data-dialog-close]") : null;
        if (closeBtn) {
            dialog.close();
            return;
        }
        const pickBtn = event.target instanceof Element ? event.target.closest<HTMLButtonElement>("[data-pick-track]") : null;
        if (!pickBtn || pickBtn.disabled || !activeSessionID || !browser) return;
        const path = pickBtn.dataset.pickTrack ?? "";
        if (!path) return;
        const reqSessionID = activeSessionID;
        const reqBrowser = browser;
        if (dialogError) {
            dialogError.textContent = "";
            dialogError.hidden = true;
        }
        pickBtn.disabled = true;
        void addLibraryTrack(reqSessionID, path)
            .then(async (result) => {
                if (activeSessionID !== reqSessionID || browser !== reqBrowser) return;
                if ("problem" in result) {
                    pickBtn.disabled = false;
                    if (dialogError) {
                        showViewerProblem(dialogError, result.problem, result.fileName ?? "");
                        dialogError.hidden = false;
                    }
                    return;
                }
                const loaded = await loadLocalTrack(result.track);
                if (activeSessionID !== reqSessionID || browser !== reqBrowser) {
                    reqBrowser.removeTrack(loaded);
                    return;
                }
                registerManagedTrack(result.track.name, loaded, path);
                loadedTrackPaths.add(path.toLowerCase());
                if (!currentExtraTrackPaths.includes(path)) {
                    currentExtraTrackPaths.push(path);
                    const extraField = root?.querySelector<HTMLTextAreaElement>('[data-library] [name="extra-tracks"]');
                    if (extraField) extraField.value = currentExtraTrackPaths.join("\n");
                }
                refreshTrackBar();
                reapplyHeightResize?.();
                dialog.close();
            })
            .catch((error) => {
                if (activeSessionID !== reqSessionID || browser !== reqBrowser) return;
                pickBtn.disabled = false;
                if (dialogError) {
                    showViewerProblem(dialogError, viewerRequestProblem(error, "loadFailed").problem);
                    dialogError.hidden = false;
                }
            });
    });
}

async function captureViewerSnapshot(locus: string): Promise<void> {
    if (!browser || typeof browser.toSVG !== "function") return;
    const hiddenTracks = new Set<unknown>(managedTracks.filter((item) => !item.visible).map((item) => item.track));
    const originalViews = browser.trackViews;
    let svgText = "";
    try {
        if (originalViews) {
            browser.trackViews = originalViews.filter((tv) => {
                if (!ideogramVisible && (tv.track?.id === "ideogram" || tv.track?.type === "ideogram")) return false;
                return !hiddenTracks.has(tv.track);
            });
        }
        svgText = browser.toSVG();
    } finally {
        if (originalViews) browser.trackViews = originalViews;
    }
    if (!svgText) return;
    const safeLocus = (locus || "view").replace(/[^a-zA-Z0-9._-]+/g, "_");
    const svgBlob = new Blob([svgText], { type: "image/svg+xml;charset=utf-8" });
    const url = URL.createObjectURL(svgBlob);
    const triggerDownload = (blob: Blob, ext: string) => {
        const href = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = href;
        link.download = `wgsextract-viewer-${safeLocus}.${ext}`;
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(href), 1000);
    };
    try {
        const img = await new Promise<HTMLImageElement>((resolve, reject) => {
            const image = new Image();
            image.onload = () => resolve(image);
            image.onerror = reject;
            image.src = url;
        });
        const width = img.naturalWidth || img.width || 1200;
        const height = img.naturalHeight || img.height || 600;
        const scale = Math.min(2, window.devicePixelRatio || 1);
        const canvas = document.createElement("canvas");
        canvas.width = Math.round(width * scale);
        canvas.height = Math.round(height * scale);
        const ctx = canvas.getContext("2d");
        if (!ctx) {
            triggerDownload(svgBlob, "svg");
            return;
        }
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.scale(scale, scale);
        ctx.drawImage(img, 0, 0, width, height);
        const png = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/png"));
        triggerDownload(png ?? svgBlob, png ? "png" : "svg");
    } catch {
        triggerDownload(svgBlob, "svg");
    } finally {
        URL.revokeObjectURL(url);
    }
}

function dispose() {
    releaseScopedControls?.();
    releaseScopedControls = undefined;
    releaseHeightResize?.();
    releaseHeightResize = undefined;
    reapplyHeightResize = undefined;
    remoteActive = false;
    activeSessionID = undefined;
    rsidSearchAvailable = false;
    ideogramVisible = true;
    cytobandIndex.clear();
    managedTracks = [];
    loadedTrackPaths.clear();
    geneLookup.clear();
    hideCytobandTooltip();
    const dialog = root?.querySelector<HTMLDialogElement>("[data-add-track-dialog]");
    if (dialog?.open) dialog.close();
    const trackBar = root?.querySelector<HTMLElement>("[data-track-bar]");
    if (trackBar) {
        trackBar.innerHTML = "";
        trackBar.hidden = true;
    }
    const geneStatus = root?.querySelector<HTMLElement>("[data-gene-status]");
    if (geneStatus) geneStatus.hidden = true;
    const rsidStatus = root?.querySelector<HTMLElement>("[data-rsid-status]");
    if (rsidStatus) rsidStatus.hidden = true;
    const cytobandStatus = root?.querySelector<HTMLElement>("[data-cytoband-status]");
    if (cytobandStatus) cytobandStatus.hidden = true;
    if (browser) {
        window.igv.removeBrowser(browser);
        browser = undefined;
    }
}
