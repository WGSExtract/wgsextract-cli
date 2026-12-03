import { actionInvocationFor, restoreActionFocus, type ActionInvocation } from "./action-invocations.js";

type ElementFocus = {
    selector: string;
    value?: string;
    selectionStart?: number | null;
    selectionEnd?: number | null;
};
export type FocusSnapshot = ElementFocus | { invocation: ActionInvocation; match?: "control" };

/**
 * Records which control has focus so a full re-render (which replaces the DOM) can put focus, an
 * uncommitted text value, and the caret back. Action buttons match their registered invocation
 * rather than the positional key used by the current render.
 */
export function captureFocus(root: HTMLElement): FocusSnapshot | null {
    const active = globalThis.document?.activeElement;
    if (!(active instanceof HTMLElement) || active === root || !root.contains(active)) {
        return null;
    }
    const attributes = [...active.attributes];
    if (active.tagName === "BUTTON") {
        const key = attributes.find(({ name }) => name === "data-action-key")?.value;
        if (key !== undefined) {
            const invocation = actionInvocationFor(root, key);
            return invocation ? { invocation } : null;
        }
    }
    const selectorAttributes = attributes
        .filter((attribute) => attribute.name.startsWith("data-") || attribute.name === "id" || attribute.name === "name")
        .map((attribute) => `[${attribute.name}="${CSS.escape(attribute.value)}"]`);
    if (!selectorAttributes.length) {
        return null;
    }
    const snapshot: ElementFocus = { selector: `${active.tagName.toLowerCase()}${selectorAttributes.join("")}` };
    if (isTextEntry(active)) {
        snapshot.value = active.value;
        snapshot.selectionStart = active.selectionStart;
        snapshot.selectionEnd = active.selectionEnd;
    }
    return snapshot;
}

export function restoreFocus(root: HTMLElement, snapshot: FocusSnapshot | null) {
    if (!snapshot) {
        return;
    }
    if ("invocation" in snapshot) {
        restoreActionFocus(root, snapshot.invocation, snapshot.match);
        return;
    }
    const element = root.querySelector<HTMLElement>(snapshot.selector);
    if (!element) {
        return;
    }
    // Restore the uncommitted value before focusing, so the browser does not treat it as an edit.
    if (isTextEntry(element) && snapshot.value != null) {
        element.value = snapshot.value;
    }
    element.focus({ preventScroll: true });
    if (isTextEntry(element) && snapshot.selectionStart != null && snapshot.selectionEnd != null) {
        element.setSelectionRange(snapshot.selectionStart, snapshot.selectionEnd);
    }
}

function isTextEntry(element: Element): element is HTMLInputElement | HTMLTextAreaElement {
    if (element instanceof HTMLTextAreaElement) {
        return true;
    }
    return element instanceof HTMLInputElement && ["text", "search", "url", "email", "tel", "password", "number", ""].includes(element.type);
}
