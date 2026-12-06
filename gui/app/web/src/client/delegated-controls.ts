import { isBundleSwitching } from "./operations-state.js";

export function delegateControls<K extends keyof HTMLElementEventMap, T extends HTMLElement = HTMLElement>(
    root: HTMLElement,
    type: K,
    handlers: Record<string, (control: T, event: HTMLElementEventMap[K]) => void | Promise<void>>,
) {
    const selector = Object.keys(handlers).join(", ");
    const entries = Object.entries(handlers);
    root.addEventListener(type, (event) => {
        if (root.inert || isBundleSwitching()) return;
        const control = event.target instanceof Element ? event.target.closest<T>(selector) : null;
        if (!control || !root.contains(control) || control.matches(":disabled") || control.closest("[inert]")) return;
        for (const [match, handle] of entries) {
            if (control.matches(match)) {
                void handle(control, event);
                return;
            }
        }
    });
}

export function requiredDataset(element: HTMLElement, key: string): string {
    const value = element.dataset[key];
    if (!value) {
        throw new Error(`Missing required data-${key.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`)} attribute.`);
    }
    return value;
}
