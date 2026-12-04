let renderApp = () => { };
let renderPending = false;
let frameQueued = false;
const pressedPointers = new Set<number>();
const pressedKeys = new Set<string>();
const afterRenderCallbacks: (() => void)[] = [];

export function setRender(render: () => void) {
    renderApp = render;
}

/** Keep the pressed DOM node in place until the browser can dispatch its click. */
export function holdRendersDuringPresses(root: HTMLElement) {
    window.addEventListener("pointerdown", (event) => {
        if (!event.isPrimary || event.button !== 0) return;
        if (event.composedPath().includes(root)) pressedPointers.add(event.pointerId);
        pressedKeys.clear();
        queueRender();
    }, true);
    const releasePointer = (event: PointerEvent) => {
        if (event.type !== "pointercancel" && (event.buttons & 1) !== 0) return;
        if (pressedPointers.delete(event.pointerId)) queueRender();
    };
    window.addEventListener("pointerup", releasePointer, true);
    window.addEventListener("pointercancel", releasePointer, true);
    // Recover if the button was released outside the window without a pointerup here.
    window.addEventListener("pointermove", releasePointer, true);

    root.addEventListener("keydown", (event) => {
        if (event.repeat || event.metaKey || event.ctrlKey || event.altKey || (event.key !== " " && event.key !== "Enter")) return;
        if (event.target instanceof Element && event.target.closest(
            'button, input:is([type="button"], [type="submit"], [type="reset"], [type="radio"], [type="checkbox"]), [role="button"], [role="radio"], [role="checkbox"]',
        )) pressedKeys.add(event.code || event.key);
    }, true);
    window.addEventListener("keyup", (event) => {
        if (event.key === "Meta") {
            // macOS may not deliver keyup for keys released while Command was held.
            pressedKeys.clear();
            queueRender();
        } else if (pressedKeys.delete(event.code || event.key)) {
            queueRender();
        }
    }, true);

    const releaseAll = () => {
        pressedPointers.clear();
        pressedKeys.clear();
        queueRender();
    };
    window.addEventListener("blur", releaseAll);
    document.addEventListener("visibilitychange", releaseAll);
}

function pressInProgress() {
    return pressedPointers.size > 0 || pressedKeys.size > 0;
}

/** Coalesces render requests into one full re-render per animation frame. */
export function scheduleRender(afterRender?: () => void) {
    if (afterRender) afterRenderCallbacks.push(afterRender);
    renderPending = true;
    queueRender();
}

function queueRender() {
    if (!renderPending || frameQueued || pressInProgress()) return;
    frameQueued = true;
    nextFrame(() => {
        frameQueued = false;
        if (pressInProgress()) return;
        renderPending = false;
        const callbacks = afterRenderCallbacks.splice(0);
        renderApp();
        for (const callback of callbacks) callback();
    });
}

export function nextFrame(callback: () => void) {
    if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(callback);
    }
    else {
        setTimeout(callback, 0);
    }
}
