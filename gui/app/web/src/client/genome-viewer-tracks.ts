import { escapeAttribute, escapeHTML } from "./dom.js";
import type { IgvLocalTrack } from "./genome-viewer-privacy.js";
import type { ViewerCytoband } from "../../../shared/viewer-cytobands.js";
import type { LibraryTrackGroup, LibraryTrackItem } from "./genome-viewer-library.js";

export interface IgvTrackViewLike {
    track?: IgvLocalTrack & { id?: string; name?: string; height?: number; maxHeight?: number; autoHeight?: boolean };
    axis?: HTMLElement;
    outerScroll?: HTMLElement;
    dragHandle?: HTMLElement;
    gearContainer?: HTMLElement;
    sampleInfoViewport?: { viewport?: HTMLElement };
    sampleNameViewport?: { viewport?: HTMLElement };
    viewports?: { viewportElement?: HTMLElement; repaint?: () => void }[];
    setTrackHeight?(height: number, force?: boolean): void;
    updateViews?(): Promise<void> | void;
}

/** Toggle every DOM column element owned by an igv.js TrackView without discarding track state. */
export function setTrackViewVisible(trackView: IgvTrackViewLike | undefined, visible: boolean): void {
    if (!trackView) return;
    const display = visible ? "" : "none";
    const elements: (HTMLElement | undefined)[] = [
        trackView.axis,
        trackView.outerScroll,
        trackView.dragHandle,
        trackView.gearContainer,
        trackView.sampleInfoViewport?.viewport,
        trackView.sampleNameViewport?.viewport,
        ...(trackView.viewports ?? []).map((vp) => vp.viewportElement),
    ];
    for (const el of elements) {
        if (el) el.style.display = display;
    }
    if (visible) {
        for (const vp of trackView.viewports ?? []) {
            vp.repaint?.();
        }
    }
}

const HTML_ENTITY_DECODE: Record<string, string> = {
    "&#38;": "&",
    "&#60;": "<",
    "&#62;": ">",
    "&#34;": '"',
    "&#39;": "'",
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&quot;": '"',
};

export function decodeTrackLabel(raw: string): string {
    return raw.replace(/&(?:#38|#60|#62|#34|#39|amp|lt|gt|quot);/g, (entity) => HTML_ENTITY_DECODE[entity] ?? entity);
}

export interface ManagedTrackEntry {
    id: string;
    label: string;
    path?: string;
    track: unknown;
    visible: boolean;
}

export function renderTrackBar(
    bar: HTMLElement,
    tracks: readonly ManagedTrackEntry[],
    options: { canAddTrack: boolean; addTrackLabel: string; addTrackTooltip: string; hideLabel: string; showLabel: string },
): void {
    const active = typeof document !== "undefined" && typeof bar.contains === "function" && bar.contains(document.activeElement)
        ? document.activeElement
        : null;
    const activeEl = active && typeof HTMLElement !== "undefined" && active instanceof HTMLElement ? active : null;
    const focusedTrackID = activeEl?.dataset?.trackToggle;
    const focusedAdd = activeEl?.hasAttribute("data-add-track") ?? false;
    if (!tracks.length && !options.canAddTrack) {
        bar.innerHTML = "";
        bar.hidden = true;
        return;
    }
    const pills = tracks.map((entry) => {
        const actionTip = (entry.visible ? options.hideLabel : options.showLabel).replace("%{track}", entry.label);
        return `<button type="button" class="viewer-track-pill${entry.visible ? " active" : ""}" data-track-toggle="${escapeAttribute(entry.id)}" aria-pressed="${entry.visible ? "true" : "false"}" title="${escapeAttribute(actionTip)}"><span class="viewer-track-dot" aria-hidden="true"></span><span class="viewer-track-name">${escapeHTML(entry.label)}</span></button>`;
    });
    if (options.canAddTrack) {
        pills.push(`<button type="button" class="viewer-track-pill viewer-track-add" data-add-track title="${escapeAttribute(options.addTrackTooltip)}">+ ${escapeHTML(options.addTrackLabel)}</button>`);
    }
    bar.innerHTML = pills.join("");
    bar.hidden = false;
    if (typeof bar.querySelector === "function") {
        if (focusedTrackID) {
            const escaped = typeof CSS !== "undefined" && typeof CSS.escape === "function"
                ? CSS.escape(focusedTrackID)
                : focusedTrackID.replaceAll("\\", "\\\\").replaceAll('"', '\\"');
            bar.querySelector<HTMLButtonElement>(`[data-track-toggle="${escaped}"]`)?.focus();
        } else if (focusedAdd) {
            bar.querySelector<HTMLButtonElement>("[data-add-track]")?.focus();
        }
    }
}

export function formatCytobandPosition(bp: number): string {
    if (bp >= 1_000_000) return `${(bp / 1_000_000).toFixed(2)} Mb`;
    if (bp >= 1_000) return `${(bp / 1_000).toFixed(1)} kb`;
    return `${bp} bp`;
}

export function findCytobandAtFraction(
    byChr: Map<string, { bands: ViewerCytoband[]; length: number }>,
    chr: string,
    fraction: number,
): ViewerCytoband | undefined {
    const entry = byChr.get(chr)
        ?? byChr.get(chr.startsWith("chr") ? chr.slice(3) : `chr${chr}`)
        ?? byChr.get(chr.toLowerCase());
    if (!entry || !entry.bands.length || entry.length <= 0) return undefined;
    const clamped = Math.max(0, Math.min(1, fraction));
    const bp = Math.round(clamped * entry.length);
    return entry.bands.find((b) => bp >= b.start && bp <= b.end)
        ?? entry.bands[entry.bands.length - 1];
}

export function indexCytobandsByChr(features: readonly ViewerCytoband[]): Map<string, { bands: ViewerCytoband[]; length: number }> {
    const byChr = new Map<string, { bands: ViewerCytoband[]; length: number }>();
    for (const band of features) {
        let group = byChr.get(band.chr);
        if (!group) {
            group = { bands: [], length: 0 };
            byChr.set(band.chr, group);
        }
        group.bands.push(band);
        if (band.end > group.length) group.length = band.end;
    }
    for (const [chr, group] of [...byChr.entries()]) {
        const lower = chr.toLowerCase();
        if (!byChr.has(lower)) byChr.set(lower, group);
    }
    return byChr;
}

export function formatCytobandTooltip(chr: string, band: ViewerCytoband): string {
    const stain = band.gieStain === "acen" ? " · centromere" : "";
    return `${chr} · ${band.name}${stain} (${formatCytobandPosition(band.start)} – ${formatCytobandPosition(band.end)})`;
}

export interface AddTrackDialogText {
    title: string;
    filterPlaceholder: string;
    loading: string;
    empty: string;
    loaded: string;
    onlineOnly: string;
    needsFix: string;
    close: string;
}

export function renderLibraryTrackList(
    container: HTMLElement,
    groups: readonly LibraryTrackGroup[],
    loadedPaths: ReadonlySet<string>,
    filterText: string,
    labels: AddTrackDialogText,
): void {
    const query = filterText.trim().toLowerCase();
    const sections: string[] = [];
    for (const group of groups) {
        const matchesGroup = !query || group.label.toLowerCase().includes(query);
        const tracks = group.tracks.filter((item) =>
            matchesGroup
            || item.name.toLowerCase().includes(query)
            || item.kind.toLowerCase().includes(query)
            || (item.build ?? "").toLowerCase().includes(query),
        );
        if (!tracks.length) continue;
        const rows = tracks.map((item) => renderLibraryTrackRow(item, loadedPaths, labels)).join("");
        sections.push(`<section class="viewer-dialog-group"><h3>${escapeHTML(group.label)}</h3><ul class="viewer-dialog-list">${rows}</ul></section>`);
    }
    if (!sections.length) {
        container.innerHTML = `<p class="viewer-dialog-empty" role="status">${escapeHTML(labels.empty)}</p>`;
        return;
    }
    container.innerHTML = sections.join("");
}

function renderLibraryTrackRow(item: LibraryTrackItem, loadedPaths: ReadonlySet<string>, labels: AddTrackDialogText): string {
    const norm = item.path.toLowerCase();
    const alreadyLoaded = loadedPaths.has(norm);
    const unavailable = item.status === "online_only" || item.status === "needs_fix";
    const disabled = alreadyLoaded || unavailable;
    const statusBadge = alreadyLoaded
        ? `<span class="viewer-dialog-badge loaded">${escapeHTML(labels.loaded)}</span>`
        : item.status === "online_only"
            ? `<span class="viewer-dialog-badge muted">${escapeHTML(labels.onlineOnly)}</span>`
            : item.status === "needs_fix"
                ? `<span class="viewer-dialog-badge muted">${escapeHTML(labels.needsFix)}</span>`
                : "";
    const buildBadge = item.build ? `<span class="viewer-dialog-badge">${escapeHTML(item.build)}</span>` : "";
    return `<li><button type="button" class="viewer-dialog-item" data-pick-track="${escapeAttribute(item.path)}" data-pick-name="${escapeAttribute(item.name)}"${disabled ? " disabled" : ""}>
      <span class="viewer-dialog-item-name">${escapeHTML(item.name)}</span>
      <span class="viewer-dialog-badges"><span class="viewer-dialog-badge kind">${escapeHTML(item.kind)}</span>${buildBadge}${statusBadge}</span>
    </button></li>`;
}
