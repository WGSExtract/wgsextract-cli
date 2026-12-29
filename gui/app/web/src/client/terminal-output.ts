import { renderTextWithDocLinks } from "../../../shared/docs-links.js";
import type { TerminalEntry } from "../../../shared/types.js";
import { nextFrame } from "./rerender.js";
import { state } from "./state.js";

// Scrollback kept per tab (in memory and in the DOM); old output is dropped in large steps.
const maxScrollbackChars = 1_000_000;
const trimmedScrollbackChars = 750_000;
const renderChunkChars = 32_768;
const truncatedNotice = "[earlier output trimmed]";
const pendingOutput = new Map<string, string>();
const renderedCharCounts = new WeakMap<Element, number>();
let flushScheduled = false;

/**
 * Renders terminal text as line-aligned block chunks plus a trailing partial line, so streamed output
 * can be appended and old output dropped by touching a few small nodes instead of one huge text node.
 */
export function renderTerminalText(entry: TerminalEntry | undefined): string {
    if (!entry) {
        return "";
    }
    const lineEnd = entry.body.lastIndexOf("\n") + 1;
    const chunks: string[] = [];
    for (let start = 0; start < lineEnd;) {
        const newline = entry.body.indexOf("\n", Math.min(start + renderChunkChars, lineEnd) - 1);
        const end = newline < 0 || newline >= lineEnd ? lineEnd : newline + 1;
        chunks.push(entry.body.slice(start, end));
        start = end;
    }
    return [
        entry.truncated ? `<span class="terminal-notice">${truncatedNotice}</span>` : "",
        ...chunks.map((chunk) => `<span class="terminal-chunk">${renderTextWithDocLinks(chunk)}</span>`),
        `<span class="terminal-tail">${renderTextWithDocLinks(entry.body.slice(lineEnd))}</span>`,
    ].join("");
}

/** A tab's entry, or a job's whose tab is gone: a run keeps updating its Jobs row after its tab is dropped. */
export function findTerminalEntry(id: string): TerminalEntry | undefined {
    return state.terminalEntries.find((entry) => entry.id === id) ?? state.jobHistory.find((entry) => entry.id === id);
}

/**
 * Appends streamed process output to a tab. The visible terminal is updated in place once per frame,
 * without re-rendering the app, so chatty commands neither stall the UI nor disturb form focus.
 */
export function appendTerminalOutput(entryID: string, text: string) {
    const entry = findTerminalEntry(entryID);
    if (!entry || !text) {
        return;
    }
    entry.body += text;
    if (entry.body.length > maxScrollbackChars) {
        entry.body = entry.body.slice(-trimmedScrollbackChars);
        entry.truncated = true;
    }
    pendingOutput.set(entryID, ((pendingOutput.get(entryID) ?? "") + text).slice(-maxScrollbackChars));
    if (!flushScheduled) {
        flushScheduled = true;
        nextFrame(flushTerminalOutput);
    }
}

/** A full render already shows every entry's current body. */
export function discardPendingTerminalOutput() {
    pendingOutput.clear();
}

/** Extracts the latest percentage or stage label from a running transfer/install/remove command's output. */
export function parseTransferProgress(text: string | undefined, command?: string): { label: string; pct: number | null } {
    const lines = String(text ?? "").split(/\r?\n|\r/).map((l) => l.trim()).filter(Boolean);
    for (let i = lines.length - 1; i >= 0; i -= 1) {
        const line = lines[i]!;
        const pctMatch = line.match(/(\d{1,3}(?:\.\d+)?)%/);
        if (pctMatch?.[1]) {
            const pct = Math.max(0, Math.min(100, Number(pctMatch[1])));
            const detail = line.match(/\(([^)]+)\)/)?.[1];
            return { label: detail ? `${pctMatch[1]}% · ${detail}` : `${pctMatch[1]}%`, pct };
        }
        if (/indexing|downloading|verifying|building|extracting|processing|installing|removing|uninstalling|resolving|unpacking|fetching|checking|deleting|cleaning/i.test(line)) {
            const clean = line.replace(/^\[[^\]]+\]\s*\S*:\s*/, "");
            return { label: clean.length > 48 ? `${clean.slice(0, 47)}…` : clean, pct: null };
        }
    }
    const cmd = String(command ?? "");
    if (/\b(?:remove|delete|uninstall)\b/i.test(cmd)) return { label: "Removing…", pct: null };
    if (/\btools\s+install\b/i.test(cmd)) return { label: "Installing…", pct: null };
    if (/\b(?:get|download)\b/i.test(cmd)) return { label: "Downloading…", pct: null };
    return { label: "Running…", pct: null };
}

function flushTerminalOutput() {
    flushScheduled = false;
    const doc = globalThis.document;
    if (!doc) {
        pendingOutput.clear();
        return;
    }
    const log = doc.querySelector<HTMLElement>(".terminal-log");
    const terminalText = log?.dataset.terminalLogId ? pendingOutput.get(log.dataset.terminalLogId) : undefined;
    const updatedIDs = new Set(pendingOutput.keys());
    pendingOutput.clear();
    if (log && terminalText) {
        const pre = log.querySelector<HTMLElement>("pre");
        if (pre) {
            appendToLogElement(log, pre, terminalText);
        }
    }
    for (const bar of doc.querySelectorAll?.<HTMLElement>("[data-transfer-entry-id]") ?? []) {
        const id = bar.dataset.transferEntryId;
        if (!id || !updatedIDs.has(id)) continue;
        const entry = findTerminalEntry(id);
        if (!entry) continue;
        const info = parseTransferProgress(entry.body, entry.command);
        const track = bar.querySelector<HTMLElement>(".library-progress-track");
        const fill = bar.querySelector<HTMLElement>(".library-progress-fill");
        const label = bar.querySelector<HTMLElement>(".library-transfer-progress");
        if (track && fill) {
            if (info.pct !== null) {
                track.classList.remove("indeterminate");
                fill.style.width = `${info.pct.toFixed(1)}%`;
            } else {
                track.classList.add("indeterminate");
                fill.style.width = "";
            }
        }
        if (label) {
            label.textContent = info.label;
        }
    }
}

function appendToLogElement(scrollContainer: HTMLElement, pre: HTMLElement, text: string) {
    const tail = pre.querySelector<HTMLElement>(".terminal-tail");
    if (!tail) {
        return;
    }
    const pinnedToBottom = scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight < 24;
    const combined = (tail.textContent ?? "") + text;
    const lineEnd = combined.lastIndexOf("\n") + 1;
    if (lineEnd > 0) {
        tail.before(terminalSpan("terminal-chunk", combined.slice(0, lineEnd)));
    }
    setTerminalContent(tail, combined.slice(lineEnd));
    trimRenderedScrollback(pre, text.length);
    if (pinnedToBottom) {
        scrollContainer.scrollTop = scrollContainer.scrollHeight;
    }
}

function trimRenderedScrollback(pre: HTMLElement, addedChars: number) {
    let count = renderedCharCounts.has(pre) ? (renderedCharCounts.get(pre) ?? 0) + addedChars : pre.textContent?.length ?? 0;
    if (count > maxScrollbackChars) {
        let notice = pre.querySelector(".terminal-notice");
        if (!notice) {
            notice = terminalSpan("terminal-notice", truncatedNotice);
            pre.prepend(notice);
        }
        let chunk = notice.nextElementSibling;
        while (count > trimmedScrollbackChars && chunk?.classList.contains("terminal-chunk")) {
            const next = chunk.nextElementSibling;
            count -= chunk.textContent?.length ?? 0;
            chunk.remove();
            chunk = next;
        }
        // A command may never print a newline, leaving all output in the tail.
        if (count > trimmedScrollbackChars && chunk?.classList.contains("terminal-tail")) {
            const tail = chunk as HTMLElement;
            const body = tail.textContent ?? "";
            const drop = Math.min(body.length, count - trimmedScrollbackChars);
            setTerminalContent(tail, body.slice(drop));
            count -= drop;
        }
    }
    renderedCharCounts.set(pre, count);
}

function setTerminalContent(node: HTMLElement, text: string) {
    if (text.includes("wgse.bio") || text.includes("docs/")) {
        node.innerHTML = renderTextWithDocLinks(text);
    } else {
        node.textContent = text;
    }
}

function terminalSpan(className: string, text: string) {
    const span = document.createElement("span");
    span.className = className;
    setTerminalContent(span, text);
    return span;
}
