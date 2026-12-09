import type { BundleManifest, ConfigSetting, ControlSpec, LooseRecord, ValueMap } from "./types.js";

export function initialFieldValues(manifest: BundleManifest): ValueMap {
    const values: ValueMap = {};
    for (const control of allControls(manifest)) {
        if (persistsFieldValue(control.kind)) {
            values[control.id] = control.value ?? values[control.id] ?? "";
        }
    }
    return values;
}
export function initialCheckedOptions(manifest: BundleManifest): Record<string, Set<string>> {
    const values: Record<string, Set<string>> = {};
    for (const control of allControls(manifest)) {
        if (control.kind === "checkboxGroup") {
            values[control.id] = new Set((control.options ?? []).filter((option) => option.selected).map((option) => option.id));
        }
    }
    return values;
}
export function initialConfigValues(manifest: BundleManifest): ValueMap {
    const values: ValueMap = {};
    for (const control of configEditorControls(manifest)) {
        for (const setting of control.settings ?? []) {
            values[configValueKey(control, setting)] = setting.value ?? "";
        }
    }
    return values;
}
export function configEditorControls(manifest: Partial<BundleManifest> | LooseRecord): ControlSpec[] {
    return allControls(manifest).filter((control) => control.kind === "configEditor");
}
export function allControls(manifest: Partial<BundleManifest> | LooseRecord): ControlSpec[] {
    const pages = (manifest as Partial<BundleManifest>).pages;
    if (!Array.isArray(pages)) {
        return [];
    }
    return pages.flatMap((page) => (page.sections ?? []).flatMap((section) => section.controls ?? []));
}
export function configValueKey(control: Pick<ControlSpec, "id"> | LooseRecord, setting: Pick<ConfigSetting, "id"> | LooseRecord): string {
    return `${String(control.id)}.${String(setting.id)}`;
}

export function persistsFieldValue(kind: string): boolean {
    return ["text", "path", "dropdown", "toggle", "hidden"].includes(kind);
}

/** Control IDs marked `persist: false` anywhere in the manifest (kept in memory only, never saved to or loaded from state.json). */
export function nonPersistedControlIDs(manifest: Partial<BundleManifest> | LooseRecord): Set<string> {
    return new Set(allControls(manifest).filter((control) => control.persist === false).map((control) => control.id));
}

/**
 * A checkbox group's selection after its Select all ("all"), Deselect all ("none") or Recommended button: every
 * option the mode shows, none of them, or the ones checked on first entry. Choices the mode hides are kept by "all"
 * and "none"; Recommended restores every default.
 */
export function bulkSelection(control: ControlSpec, kind: string, current: Iterable<string> | undefined, mode: string): Set<string> {
    const options = control.options ?? [];
    if (kind === "recommended") {
        return new Set(options.filter((option) => option.selected).map((option) => option.id));
    }
    const shown = new Set(options.filter((option) => mode === "advanced" || option.advancedOnly !== true).map((option) => option.id));
    const kept = [...(current ?? [])].filter((id) => !shown.has(id));
    return new Set(kind === "all" ? [...kept, ...shown] : kept);
}
