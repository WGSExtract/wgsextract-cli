import type { ActionReference, ActionSpec, CommandContext } from "../../../shared/types.js";
import { isBundleSwitching } from "./operations-state.js";

export type ActionInvocation = {
    action: ActionSpec;
    reference: ActionReference;
    context: CommandContext;
};

export type ActionInvocations = Map<string, ActionInvocation>;

const actionSelector = "button[data-action-key]";
const renderedInvocations = new WeakMap<HTMLElement, ActionInvocations>();

/** A field edit invalidates the previous render's action inputs, even while saving is still in flight. */
export function disableActionButtonsUntilRender(root: HTMLElement) {
    for (const button of root.querySelectorAll<HTMLButtonElement>(actionSelector)) {
        button.disabled = true;
    }
}

export function setActionInvocations(root: HTMLElement, invocations?: ActionInvocations) {
    if (invocations) {
        renderedInvocations.set(root, invocations);
    } else {
        renderedInvocations.delete(root);
    }
}

export function bindActionEvents(root: HTMLElement, run: (invocation: ActionInvocation, button: HTMLButtonElement) => void) {
    root.addEventListener("click", (event) => {
        if (root.inert || isBundleSwitching()) {
            return;
        }
        const button = event.target instanceof Element
            ? event.target.closest<HTMLButtonElement>(actionSelector)
            : null;
        if (!button || !root.contains(button) || button.matches(":disabled") || button.closest("[inert]")) {
            return;
        }
        const invocation = actionInvocationFor(root, button.dataset.actionKey);
        if (invocation) {
            run(invocation, button);
        }
    });
}

export function actionInvocationFor(root: HTMLElement, key: string | undefined) {
    return key === undefined ? undefined : renderedInvocations.get(root)?.get(key);
}

export function restoreActionFocus(root: HTMLElement, previous: ActionInvocation, match: "invocation" | "control" = "invocation") {
    const invocations = renderedInvocations.get(root);
    if (!invocations) return;
    // The short keys are positional and may now belong to other rows.
    for (const [key, { action, reference, context }] of invocations) {
        if (reference.pageID === previous.reference.pageID
            && reference.sectionID === previous.reference.sectionID
            && reference.controlID === previous.reference.controlID
            && reference.actionID === previous.reference.actionID
            && context.rowValues?.id === previous.context.rowValues?.id
            && (match === "control"
                ? context.bundleRootPath === previous.context.bundleRootPath
                : JSON.stringify(context) === JSON.stringify(previous.context)
                    && JSON.stringify(action) === JSON.stringify(previous.action))) {
            root.querySelector<HTMLButtonElement>(`${actionSelector}[data-action-key="${key}"]`)?.focus({ preventScroll: true });
            return;
        }
    }
}
