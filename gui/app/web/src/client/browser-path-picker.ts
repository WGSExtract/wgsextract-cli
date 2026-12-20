import type { BrowseLocation, BrowsePickerListing, PathPickResponse } from "../../../shared/types.js";

export type BrowserPathSelection = BrowseLocation | BrowseLocation[] | string | string[];
export const bundlePickerFile = (name: string) => name === "manifest.json" || /\.(?:zip|tar|tgz|gz|gzip)$/i.test(name);
export const viewerConnectionFile = (name: string) => /\.toml$/i.test(name);

type PickerOptions = {
    title: string;
    text: (key: `desktop.picker.${string}`) => string;
    browse: (url: `/v1/browse?${string}`, signal: AbortSignal) => Promise<BrowsePickerListing>;
    directory?: boolean;
    multiple?: boolean;
    defaultPath?: string;
    matchesFile?: (name: string) => boolean;
    signal?: AbortSignal | undefined;
};

/** Classic and the native-backed Next actions use the same guarded listing as the Next PathPicker. */
export function openBrowserPathPicker(picker: NonNullable<PathPickResponse["picker"]>, options: PickerOptions) {
    const { title, text, browse, directory, multiple, defaultPath, matchesFile, signal } = options;
    if (signal?.aborted) return Promise.resolve(null);
    const dialog = document.createElement("dialog");
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
    dialog.setAttribute("aria-label", title);
    dialog.style.width = "min(30rem, calc(100vw - 2rem))";
    dialog.style.maxHeight = "85vh";
    dialog.style.overflowWrap = "anywhere";
    const heading = document.createElement("h2");
    heading.textContent = title;
    const content = document.createElement("div");
    content.style.maxHeight = "55vh";
    content.style.overflow = "auto";
    const actions = document.createElement("div");
    const paragraph = (label: string) => {
        const p = document.createElement("p");
        p.textContent = label;
        return p;
    };
    const button = (label: string, click: () => void) => {
        const element = document.createElement("button");
        element.type = "button";
        element.textContent = label;
        element.addEventListener("click", click);
        return element;
    };
    let chosen: BrowserPathSelection | null = null;
    const accept = (selection: BrowserPathSelection) => { chosen = selection; dialog.close(); };
    const cancel = () => dialog.close();
    const cancelled = button(text("desktop.picker.cancel"), cancel);
    let activeLoad: AbortController | undefined;
    let loadSeq = 0;
    const selected = new Map<string, BrowseLocation>();
    const useSelected = button(text("desktop.picker.useSelection"), () => accept([...selected.values()]));
    useSelected.disabled = true;
    actions.append(cancelled);
    if (multiple && picker === "browse") actions.append(useSelected);
    dialog.append(heading, content, actions);

    async function load(trail: Array<BrowseLocation & { name: string }>) {
        activeLoad?.abort();
        const request = new AbortController();
        activeLoad = request;
        const seq = ++loadSeq;
        const location = trail.at(-1);
        const up = location ? button(text("desktop.picker.up"), () => void load(trail.slice(0, -1))) : undefined;
        const loading = paragraph(text("desktop.picker.loading"));
        loading.setAttribute("role", "status");
        content.replaceChildren(loading);
        const query = new URLSearchParams({ picker: "1", files: "all",
            ...(location ? { root: location.root, path: location.path } : {}) });
        try {
            const listing = await browse(`/v1/browse?${query}`, request.signal);
            if (request.signal.aborted || seq !== loadSeq) return;
            content.replaceChildren(paragraph(location ? trail.map(({ name }) => name).join(" / ") : text("desktop.picker.allowedFolders")));
            if (up) content.append(up);
            const entries = listing.entries.filter((entry) => entry.kind === "directory" || (!directory && (!matchesFile || matchesFile(entry.name))));
            if (!entries.length) content.append(paragraph(text(location ? "desktop.picker.noEntries" : "desktop.picker.noRoots")));
            if (listing.truncated) content.append(paragraph(text("desktop.picker.truncated")));
            if (directory && location && listing.folder) {
                content.append(button(text("desktop.picker.useFolder"), () => accept({ root: location.root, path: location.path })));
            }
            const list = document.createElement("ul");
            for (const entry of entries) {
                const target = { root: entry.root, path: entry.path };
                const item = document.createElement("li");
                if (entry.kind === "directory") item.append(button(entry.name, () => void load([...trail, entry])));
                else if (multiple) {
                    const label = document.createElement("label");
                    const input = document.createElement("input");
                    const key = `${target.root}/${target.path}`;
                    input.type = "checkbox";
                    input.checked = selected.has(key);
                    input.addEventListener("change", () => {
                        if (input.checked) selected.set(key, target);
                        else selected.delete(key);
                        useSelected.disabled = selected.size === 0;
                    });
                    label.append(input, entry.name);
                    item.append(label);
                } else item.append(button(entry.name, () => accept(target)));
                list.append(item);
            }
            content.append(list);
            if (directory) {
                const manualWrap = document.createElement("div");
                manualWrap.style.marginTop = "0.75rem";
                manualWrap.style.paddingTop = "0.75rem";
                manualWrap.style.borderTop = "1px solid var(--border, #d0d7de)";
                const manualLabel = document.createElement("label");
                manualLabel.style.display = "block";
                manualLabel.textContent = text("desktop.picker.manualPath");
                const manualRow = document.createElement("div");
                manualRow.style.display = "flex";
                manualRow.style.gap = "0.5rem";
                manualRow.style.marginTop = "0.25rem";
                const manualInput = document.createElement("input");
                manualInput.type = "text";
                manualInput.style.flex = "1 1 auto";
                manualInput.placeholder = "/path/to/folder";
                if (defaultPath) manualInput.value = defaultPath;
                const submitManual = () => {
                    const value = manualInput.value.trim();
                    if (value) accept(value);
                };
                manualInput.addEventListener("keydown", (event) => {
                    if (event.key === "Enter") {
                        event.preventDefault();
                        submitManual();
                    }
                });
                const manualUse = button(text("desktop.picker.useFolder"), submitManual);
                manualRow.append(manualInput, manualUse);
                manualWrap.append(manualLabel, manualRow);
                content.append(manualWrap);
            }
            (up ?? list.querySelector("button") ?? cancelled).focus();
        } catch {
            if (request.signal.aborted || seq !== loadSeq) return;
            const error = paragraph(text("desktop.picker.browseFailed"));
            error.setAttribute("role", "alert");
            content.replaceChildren(error);
            if (up) content.append(up);
            (up ?? cancelled).focus();
        }
    }

    return new Promise<BrowserPathSelection | null>((resolve) => {
        dialog.addEventListener("close", () => {
            loadSeq += 1;
            activeLoad?.abort();
            activeLoad = undefined;
            signal?.removeEventListener("abort", cancel);
            dialog.remove();
            if (opener?.isConnected && !document.querySelector("dialog[open]:modal")) opener.focus();
            resolve(chosen);
        }, { once: true });
        signal?.addEventListener("abort", cancel, { once: true });
        document.body.append(dialog);
        if (picker === "manual") {
            const label = document.createElement("label");
            label.textContent = text(multiple ? "desktop.picker.manualPaths" : "desktop.picker.manualPath");
            const input = document.createElement(multiple ? "textarea" : "input");
            label.append(input);
            const use = button(text("desktop.picker.useSelection"), () => {
                if (input.value.trim()) accept(multiple ? input.value.split(/\r?\n/).filter((line) => line.trim()) : input.value);
            });
            content.append(paragraph(text("desktop.picker.manualHelp")), label);
            actions.append(use);
            dialog.showModal();
            input.focus();
        } else {
            dialog.showModal();
            void loadInitial();
        }
    });

    async function loadInitial() {
        const request = new AbortController();
        activeLoad = request;
        const seq = ++loadSeq;
        try {
            const listing = await browse("/v1/browse?picker=1&files=all", request.signal);
            if (request.signal.aborted || seq !== loadSeq) return;
            const dirEntries = listing.entries.filter((entry) => entry.kind === "directory");
            if (!directory && dirEntries.length > 0) {
                const normDefault = String(defaultPath ?? "").replace(/\\/g, "/").replace(/\/+$/, "");
                const matchedRoot = normDefault
                    ? dirEntries.find((entry) => normDefault === entry.name || normDefault.endsWith(`/${entry.name}`) || normDefault.includes(`/${entry.name}/`))
                    : undefined;
                const autoRoot = matchedRoot ?? (dirEntries.length === 1 ? dirEntries[0] : undefined);
                if (autoRoot) {
                    await load([autoRoot]);
                    return;
                }
            }
        } catch {
            // Fall back to root listing below.
        }
        await load([]);
    }
}
