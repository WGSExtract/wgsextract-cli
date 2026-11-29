import { clamp } from "./dom.js";
import { state } from "./state.js";

const splitters = [
    { pane: "sidebar", key: "sidebarWidth", css: "--sidebar-width", min: 160, max: () => 420, axis: "x", decrease: "ArrowLeft", increase: "ArrowRight" },
    { pane: "terminal", key: "terminalHeight", css: "--terminal-height", min: 96, max: maxTerminalHeight, axis: "y", decrease: "ArrowUp", increase: "ArrowDown" },
] as const;
type Splitter = (typeof splitters)[number];
let finishDrag: (() => void) | undefined;

export function finishSplitterDrag() {
    finishDrag?.();
}

function maxTerminalHeight(app: HTMLElement) {
    const handle = app.querySelector<HTMLElement>("[data-terminal-resizer]");
    const shell = handle?.parentElement;
    const page = handle?.previousElementSibling;
    if (!shell || !page || !handle.offsetHeight) return Math.max(96, window.innerHeight - 260);
    const topBars = page.getBoundingClientRect().top - shell.getBoundingClientRect().top;
    return Math.max(96, Math.floor(shell.clientHeight - topBars - 260 - handle.offsetHeight));
}

function resize(app: HTMLElement, splitter: Splitter, value: number) {
    const max = splitter.max(app);
    const size = clamp(Math.round(value), splitter.min, max);
    app.style.setProperty(splitter.css, `${size}px`);
    const handle = app.querySelector(`[data-${splitter.pane}-resizer]`);
    handle?.setAttribute("aria-valuemin", String(splitter.min));
    handle?.setAttribute("aria-valuemax", String(max));
    handle?.setAttribute("aria-valuenow", String(size));
    return size;
}

export function refreshSplitterSizes(app: HTMLElement) {
    for (const splitter of splitters) resize(app, splitter, state[splitter.key]);
}

export function bindSplitters(app: HTMLElement) {
    for (const splitter of splitters) {
        const handle = app.querySelector<HTMLElement>(`[data-${splitter.pane}-resizer]`);
        if (!handle) continue;
        const { key, pane, axis } = splitter;
        const direction = () => axis === "y" || document.documentElement.dir === "rtl" ? -1 : 1;
        const coordinate = (event: PointerEvent) => axis === "x" ? event.clientX : event.clientY;
        const current = () => clamp(state[key], splitter.min, splitter.max(app));
        const save = () => localStorage.setItem(`wgsextractGui.${key}`, String(state[key]));
        handle.addEventListener("pointerdown", (event) => {
            if (event.button !== 0 || finishDrag) return;
            event.preventDefault();
            handle.focus();
            const start = coordinate(event);
            const startSize = current();
            const pointerID = event.pointerId;
            const controller = new AbortController();
            const options = { signal: controller.signal };
            const resizing = `resizing-${pane}`;
            document.body.classList.add(resizing);
            finishDrag = () => {
                controller.abort();
                document.body.classList.remove(resizing);
                finishDrag = undefined;
                save();
            };
            const stop = (end: PointerEvent) => {
                if (end.pointerId === pointerID) finishSplitterDrag();
            };
            window.addEventListener("pointermove", (move) => {
                if (move.pointerId === pointerID) {
                    state[key] = resize(app, splitter, startSize + direction() * (coordinate(move) - start));
                }
            }, options);
            window.addEventListener("pointerup", stop, options);
            window.addEventListener("pointercancel", stop, options);
            window.addEventListener("blur", finishSplitterDrag, options);
        });
        handle.addEventListener("keydown", (event) => {
            const size = event.key === "Home" ? splitter.min
                : event.key === "End" ? splitter.max(app)
                : event.key === splitter.decrease ? current() - 16 * direction()
                : event.key === splitter.increase ? current() + 16 * direction()
                : null;
            if (size === null) return;
            event.preventDefault();
            state[key] = resize(app, splitter, size);
            save();
        });
    }
}
