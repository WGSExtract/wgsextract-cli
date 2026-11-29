import type { ActionReference, ActionSpec, CommandContext } from "../../../shared/types.js";
import { runAction } from "./operations-actions.js";

export type ActionInvocation = {
    action: ActionSpec;
    reference: ActionReference;
    context: CommandContext;
};

export type ActionInvocations = Map<string, ActionInvocation>;

const actionSelector = "button[data-action-key]";

export function bindActionEvents(root: HTMLElement, current: () => ActionInvocations) {
    root.addEventListener("click", (event) => {
        const button = event.target instanceof Element
            ? event.target.closest<HTMLButtonElement>(actionSelector)
            : null;
        if (!button || !root.contains(button) || button.matches(":disabled")) {
            return;
        }
        const invocation = current().get(button.dataset.actionKey ?? "");
        if (invocation) {
            void runAction(invocation.action, invocation.context, invocation.reference, { opener: button });
        }
    });
}

export function captureActionFocus(root: HTMLElement, invocations: ActionInvocations) {
    const active = root.ownerDocument.activeElement;
    if (!(active instanceof HTMLButtonElement) || !root.contains(active)) {
        return undefined;
    }
    return invocations.get(active.dataset.actionKey ?? "");
}

export function restoreActionFocus(root: HTMLElement, invocations: ActionInvocations, previous: ActionInvocation) {
    // The short keys are positional and may now belong to other rows.
    // Compare the original focus attributes' values only for matching candidates.
    for (const [key, { action, reference, context }] of invocations) {
        if (reference.pageID === previous.reference.pageID
            && reference.sectionID === previous.reference.sectionID
            && reference.controlID === previous.reference.controlID
            && reference.actionID === previous.reference.actionID
            && context.rowValues?.id === previous.context.rowValues?.id
            && JSON.stringify(context) === JSON.stringify(previous.context)
            && JSON.stringify(action) === JSON.stringify(previous.action)) {
            root.querySelector<HTMLButtonElement>(`${actionSelector}[data-action-key="${key}"]`)?.focus({ preventScroll: true });
            return;
        }
    }
}
