import { state } from "./state.js";
import { invalidateDataSources, clearStorageSummaryCache } from "./operations-data.js";
import { renderedCommand } from "../../../shared/rendering-placeholders.js";
import type { ActionSpec, CommandContext, ConfigSetting } from "../../../shared/types.js";

/**
 * Library lists (Tools, Reference Data, Reference Genomes), and checkbox matrices that read the same tool list, run a
 * slow command, so their results stay cached across
 * page visits for the life of the app. Only what can change a list drops it: an action run from its page, an action
 * of the same command family run from elsewhere (an "Install and Continue" `tools install` changes Tools), or a change
 * to a field its command uses. Other data sources are dropped as before.
 */
interface CachedList {
    pageID: string;
    family: string;
    source: string;
    readsLibraryInventory: boolean;
    previewsLibraryInventory: boolean;
}

function cachedLists(): Map<string, CachedList> {
    const lists = new Map<string, CachedList>();
    for (const page of state.manifest?.pages ?? []) {
        for (const section of page.sections ?? []) {
            for (const control of section.controls ?? []) {
                if ((control.kind === "libraryList" || control.kind === "checkboxMatrix") && control.dataSource) {
                    const args = control.dataSource.arguments;
                    const command = control.dataSource.path === "scripts/run-wgsextract.sh" && Array.isArray(args) ? args.join(" ") : "";
                    const transform = control.dataSource.transform;
                    lists.set(`control:${control.id}`, {
                        pageID: page.id,
                        family: commandFamily(Array.isArray(args) ? args.map(String) : []),
                        source: JSON.stringify(control.dataSource),
                        readsLibraryInventory: ["--json tools list", "--json ref list", "--json ref status", "--json library list"].includes(command),
                        previewsLibraryInventory: control.kind === "libraryList" && command === "--json library list" &&
                            typeof transform === "object" && transform !== null &&
                            "module" in transform && transform.module === "transforms/mygenomes.mjs" &&
                            "export" in transform && transform.export === "entries",
                    });
                }
            }
        }
    }
    return lists;
}

/** A command's first word, its group: "tools" for `--json tools list`; "" when it has none. */
export function commandFamily(args: readonly string[] = []): string {
    const word = args.find((arg) => !arg.startsWith("-"));
    return word && !word.includes("{{") ? word : "";
}

/** Options that fetch or install something, which can change any library list (a Microarray run's --download). */
const DOWNLOAD_OPTIONS = new Set(["--download", "--install"]);

/**
 * After `action` ran from page `pageID` with `context`: drops every data source but the library lists it can't have
 * changed. Flags are read from the command as it ran: a checkbox puts `--download` in through a placeholder.
 */
export function invalidateAfterAction(action: ActionSpec, pageID: string | undefined, context: CommandContext = {}) {
    const args = action.command?.arguments ?? [];
    const family = commandFamily(args);
    const ran = action.command ? renderedCommand(action.command, context).arguments ?? [] : [];
    const downloads = ran.flatMap((arg) => String(arg).split(/[\s,]+/)).some((arg) => DOWNLOAD_OPTIONS.has(arg));
    const lists = cachedLists();
    invalidateDataSources((key) => {
        const list = lists.get(key);
        return !list || downloads || list.pageID === pageID || (family !== "" && list.family === family);
    }, (key) => lists.get(key)?.previewsLibraryInventory === true);
}

/** After fields `ids` changed: drops every data source but the library lists whose commands don't use them. */
export function invalidateAfterFieldChange(ids: readonly string[]) {
    const lists = cachedLists();
    invalidateDataSources((key) => {
        const list = lists.get(key);
        if (!list) {
            return true;
        }
        const used = placeholderNames(list.source);
        return ids.some((id) => used.some((name) => name === id || name.startsWith(`${id}.`)));
    });
}

/** These run preferences do not change the shipped CLI inventories or the folders counted for storage.
 * Path and unknown settings remain conservative: CLI lists read config defaults even without placeholders
 * (including Tools' host disks). Explicit placeholder dependencies always win.
 */
const INVENTORY_NEUTRAL_SETTINGS = new Set(["atomic_outputs", "keep_awake", "allow_reference_downloads"]);

export function invalidateAfterSettingChange(setting: ConfigSetting, changedFields: readonly string[] = []) {
    const neutral = INVENTORY_NEUTRAL_SETTINGS.has(setting.key ?? setting.id) && setting.kind === "toggle";
    const ids = [setting.id, ...(setting.key ? [setting.key] : []), ...changedFields];
    const lists = cachedLists();
    invalidateDataSources((key) => {
        const list = lists.get(key);
        if (!neutral || !list?.readsLibraryInventory) return true;
        return placeholderNames(list.source).some((name) => ids.some((id) => name === id || name.startsWith(`${id}.`)));
    });
    if (!neutral) clearStorageSummaryCache();
}

/** The fields a command's placeholders name, as interpolation reads them: `{{ ref_path }}` and `{{config.ref_path}}` both name ref_path. */
function placeholderNames(source: string): string[] {
    return [...source.matchAll(/\{\{\s*([^{}]+?)\s*\}\}/g)].map((match) => match[1]!.replace(/^config\./, ""));
}
