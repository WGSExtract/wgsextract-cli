import { bulkSelection, configValueKey, splitPathList } from "../../../shared/rendering.js";
import type { ConfigSetting, ControlSpec } from "../../../shared/types.js";
import { disableActionButtonsUntilRender } from "./action-invocations.js";
import { delegateControls, requiredDataset } from "./delegated-controls.js";
import { invalidateAfterFieldChange } from "./list-cache.js";
import { findControl } from "./model.js";
import { checkedOptionGroupsChanged, checkedOptionsChanged, clearDataSourceCache, clearFileStateCache, configSettingChanged, fieldValueChanged, loadConfig, persistBundleState, saveConfig } from "./operations.js";
import { setFieldValues } from "./field-selection.js";
import { chooseLocalPath } from "./path-picker.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";

type FieldInput = HTMLInputElement | HTMLSelectElement;

/** The values of a selectable list's rows shown: the keyword filter hides the others without a render. */
function shownRowValues(table: Element | null): string[] {
    return [...(table?.querySelectorAll<HTMLInputElement>("input[data-library-select]") ?? [])]
        .filter((box) => !box.closest("tr")?.hidden)
        .map((box) => box.value);
}

/** The shown rows of the list whose checkboxes fill `field`. */
function shownLibraryRowValues(root: HTMLElement, field: string): string[] {
    const header = [...root.querySelectorAll<HTMLInputElement>("input[data-library-select-all]")].find((box) => box.dataset.librarySelectAll === field);
    return shownRowValues(header?.closest("table") ?? null);
}

export function bindFieldEvents(root: HTMLElement) {
    delegateControls<"change", FieldInput>(root, "change", {
        "[data-field-id]": async (input) => {
            const id = requiredDataset(input, "fieldId");
            const control = findControl(id);
            let nextValue = inputValue(input);
            if (control?.kind === "path" && control.multiple === true) {
                const existing = splitPathList(state.fieldValues[id]);
                const entered = splitPathList(nextValue);
                if (existing.length > 1 && entered.length === 1) {
                    nextValue = [entered[0], ...existing.slice(1)].join("\n");
                }
                else if (entered.length > 1) {
                    nextValue = entered.join("\n");
                }
            }
            await applyFieldValue(root, nextValue, control);
        },
        "input[data-check-group]": async (input) => {
            if (!(input instanceof HTMLInputElement)) return;
            const groupID = requiredDataset(input, "checkGroup");
            const control = findControl(groupID);
            const selected = new Set(state.checkedOptions[groupID] ?? (control.options ?? []).filter((option) => option.selected).map((option) => option.id));
            const targetIDs = input.dataset.checkFixed === "true"
                ? (control.options ?? []).filter((option) => option.fixed === true).map((option) => option.id)
                : [input.value];
            for (const id of targetIDs) {
                input.checked ? selected.add(id) : selected.delete(id);
            }
            await checkedOptionsChanged(selected, control);
            clearFieldDataSourcesAndRender(groupID);
        },
        "input[data-library-select]": async (input) => {
            if (!(input instanceof HTMLInputElement)) return;
            const field = requiredDataset(input, "librarySelect");
            const selected = new Set(splitPathList(state.fieldValues[field]));
            input.checked ? selected.add(input.value) : selected.delete(input.value);
            await setFieldValues({ [field]: [...selected].join("\n") });
        },
        "input[data-library-select-all]": async (input) => {
            if (!(input instanceof HTMLInputElement)) return;
            const field = requiredDataset(input, "librarySelectAll");
            const selected = new Set(splitPathList(state.fieldValues[field]));
            for (const value of shownRowValues(input.closest("table"))) {
                input.checked ? selected.add(value) : selected.delete(value);
            }
            await setFieldValues({ [field]: [...selected].join("\n") });
        },
        "[data-config-path]": async (input) => {
            state.configFilePaths[requiredDataset(input, "configPath")] = input.value;
            await persistBundleState();
        },
        "[data-config-control][data-config-setting]": async (input) => {
            const control = findControl(requiredDataset(input, "configControl"));
            const setting = findSetting(control, requiredDataset(input, "configSetting"));
            await configSettingChanged(inputValue(input), setting, control);
            clearDataSourcesAndRender();
        },
    });
    delegateControls(root, "click", {
        "[data-check-bulk]": async (button, event) => {
            consumeClick(event);
            const groupID = requiredDataset(button, "checkBulk");
            const control = findControl(groupID);
            const kind = requiredDataset(button, "bulk");
            if (control.kind === "libraryList" && control.selectable) {
                // A list's checkboxes: all checks the rows shown (the keyword filter hides the others), none unchecks every row.
                const field = control.selectable.field;
                const selected = new Set(kind === "all" ? [...splitPathList(state.fieldValues[field]), ...shownLibraryRowValues(root, field)] : []);
                await setFieldValues({ [field]: [...selected].join("\n") });
                return;
            }
            if (control.kind === "checkboxMatrix") {
                const rowIDs = Array.isArray(control.matrixRows) ? control.matrixRows.map(String) : [];
                const updates = rowIDs.map((rowID) => {
                    const rowControl = findControl(rowID);
                    return {
                        control: rowControl,
                        selectedIDs: bulkSelection(rowControl, kind, state.checkedOptions[rowID], state.uiMode),
                    };
                });
                await checkedOptionGroupsChanged(updates);
                clearFieldDataSourcesAndRender(groupID);
                return;
            }
            const selected = bulkSelection(control, kind, state.checkedOptions[groupID], state.uiMode);
            state.checkedOptions[groupID] = selected;
            await checkedOptionsChanged(selected, control);
            clearFieldDataSourcesAndRender(groupID);
        },
        "[data-path-prompt]": async (button, event) => {
            consumeClick(event);
            const id = requiredDataset(button, "pathPrompt");
            const control = findControl(id);
            const value = await chooseLocalPath(control, state.fieldValues[id] ?? "");
            if (value) {
                await applyFieldValue(root, value, control);
            }
        },
        "[data-path-add]": async (button, event) => {
            consumeClick(event);
            const id = requiredDataset(button, "pathAdd");
            const control = findControl(id);
            const value = await chooseLocalPath(control, state.fieldValues[id] ?? "");
            if (value) {
                const existing = splitPathList(state.fieldValues[id]);
                const added = splitPathList(value).filter((entry) => !existing.includes(entry));
                const combined = [...existing, ...added];
                if (combined.length > 0) {
                    await applyFieldValue(root, combined.join("\n"), control);
                }
            }
        },
        "[data-path-remove]": async (button, event) => {
            consumeClick(event);
            const raw = requiredDataset(button, "pathRemove");
            const splitAt = raw.lastIndexOf(":");
            const id = raw.slice(0, splitAt);
            const index = Number(raw.slice(splitAt + 1));
            const control = findControl(id);
            const existing = splitPathList(state.fieldValues[id]);
            if (Number.isInteger(index) && index >= 0 && index < existing.length) {
                existing.splice(index, 1);
                await applyFieldValue(root, existing.join("\n"), control);
            }
        },
        "[data-config-path-prompt]": async (button, event) => {
            consumeClick(event);
            const [controlID, settingID] = requiredDataset(button, "configPathPrompt").split(":");
            const control = findControl(controlID ?? "");
            const setting = findSetting(control, settingID ?? "");
            const key = configValueKey(control, setting);
            const value = await chooseLocalPath(setting, state.configValues[key] ?? "");
            if (value) {
                await configSettingChanged(value, setting, control);
                clearDataSourcesAndRender();
            }
        },
        "[data-load-config]": async (button) => {
            await loadConfig(findControl(requiredDataset(button, "loadConfig")));
            clearDataSourcesAndRender();
        },
        "[data-save-config]": async (button) => {
            await saveConfig(findControl(requiredDataset(button, "saveConfig")), true);
            scheduleRender();
        },
    });
}

function consumeClick(event: MouseEvent) {
    event.preventDefault();
    event.stopPropagation();
}

async function applyFieldValue(root: HTMLElement, value: string, control: ControlSpec) {
    disableActionButtonsUntilRender(root);
    try {
        await fieldValueChanged(value, control);
    } finally {
        clearFieldDataSourcesAndRender(control.id);
    }
}

function inputValue(input: FieldInput) {
    return input instanceof HTMLInputElement && input.dataset.toggle != null ? String(input.checked) : input.value;
}

function clearDataSourcesAndRender() {
    clearDataSourceCache();
    clearFileStateCache();
    scheduleRender();
}

/** After a field changed: library lists that don't use it stay cached. */
function clearFieldDataSourcesAndRender(id: string) {
    invalidateAfterFieldChange([id]);
    clearFileStateCache();
    scheduleRender();
}

function findSetting(control: ControlSpec, settingID: string): ConfigSetting {
    const setting = control.settings?.find((candidate) => candidate.id === settingID);
    if (!setting) {
        throw new Error(`Unknown setting: ${control.id}.${settingID}`);
    }
    return setting;
}
