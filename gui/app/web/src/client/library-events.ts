import { rowMatchesFilter } from "../../../shared/rendering.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { nextLibrarySort } from "./view/library-sort.js";

export function bindLibraryEvents(root: HTMLElement) {
    root.addEventListener("input", ({ target }) => {
        if (root.inert || !isBundleTokenCurrent(captureBundleToken())) {
            return;
        }
        if (!(target instanceof HTMLInputElement) || !target.dataset.libraryFilter) {
            return;
        }
        state.libraryFilters.set(target.dataset.libraryFilter, target.value);
        // Grouped tables omit collapsed members from the DOM, so re-render them to
        // search across collapsed groups and hide unmatched group headers.
        const table = target.closest(".library-list");
        if (table?.querySelector("tr[data-library-group-toggle]")) {
            scheduleRender();
            return;
        }
        // Filter in place so the search box keeps focus and its caret.
        let shown = 0;
        for (const row of table?.querySelectorAll<HTMLTableRowElement>("tr[data-filter-text]") ?? []) {
            row.hidden = !rowMatchesFilter(row.dataset.filterText ?? "", target.value);
            shown += row.hidden ? 0 : 1;
        }
        for (const header of table?.querySelectorAll<HTMLTableRowElement>("tr[data-env-group-header]") ?? []) {
            const group = header.dataset.envGroupHeader ?? "";
            const members = table?.querySelectorAll<HTMLTableRowElement>(`tr[data-env-group="${CSS.escape(group)}"]`) ?? [];
            header.hidden = ![...members].some((m) => !m.hidden);
        }
        const none = table?.querySelector<HTMLElement>("[data-library-no-matches]");
        if (none) none.hidden = shown > 0;
    });
    root.addEventListener("click", ({ target }) => {
        if (root.inert || !isBundleTokenCurrent(captureBundleToken())) {
            return;
        }
        if (!(target instanceof Element)) return;
        const colToggle = target.closest<HTMLButtonElement>("button[data-library-col-toggle]");
        if (colToggle && root.contains(colToggle) && !colToggle.matches(":disabled") && !colToggle.closest("[inert]")) {
            const { libraryColToggle, colId } = colToggle.dataset;
            if (libraryColToggle && colId) {
                const visible = state.libraryVisibleColumns.get(libraryColToggle) ?? new Set<string>();
                if (visible.has(colId)) visible.delete(colId);
                else visible.add(colId);
                state.libraryVisibleColumns.set(libraryColToggle, visible);
                scheduleRender();
            }
            return;
        }
        const tabButton = target.closest<HTMLButtonElement>("button[data-library-tab]");
        if (tabButton && root.contains(tabButton) && !tabButton.matches(":disabled") && !tabButton.closest("[inert]")) {
            const { libraryTab, libraryTabId } = tabButton.dataset;
            if (libraryTab && libraryTabId) {
                state.libraryTabs.set(libraryTab, libraryTabId);
                scheduleRender();
            }
            return;
        }
        if (!target.closest("input[type='checkbox'], a")) {
            const groupToggle = target.closest<HTMLElement>("[data-library-group-toggle]");
            if (groupToggle && root.contains(groupToggle) && !groupToggle.closest("[inert]")) {
                const key = groupToggle.dataset.libraryGroupToggle;
                if (key) {
                    if (state.libraryExpandedGroups.has(key)) state.libraryExpandedGroups.delete(key);
                    else state.libraryExpandedGroups.add(key);
                    scheduleRender();
                }
                return;
            }
        }
        const button = target.closest<HTMLButtonElement>("button[data-library-sort], button[data-library-sort-reset]");
        if (!button || !root.contains(button) || button.matches(":disabled") || button.closest("[inert]")) {
            return;
        }
        const { librarySort, librarySortColumn, librarySortReset } = button.dataset;
        if (librarySort && librarySortColumn) {
            state.librarySorts.set(librarySort, nextLibrarySort(state.librarySorts.get(librarySort), librarySortColumn));
        } else if (librarySortReset) {
            state.librarySorts.delete(librarySortReset);
        } else {
            return;
        }
        scheduleRender();
    });
    root.addEventListener("change", ({ target }) => {
        if (root.inert || !isBundleTokenCurrent(captureBundleToken())) {
            return;
        }
        if (target instanceof HTMLInputElement && target.dataset.libraryHideRows) {
            state.libraryHideRows.set(target.dataset.libraryHideRows, target.checked);
            scheduleRender();
            return;
        }
        if (target instanceof HTMLSelectElement && target.dataset.libraryRowOptionRow && target.dataset.libraryRowOptionKey) {
            const rowID = target.dataset.libraryRowOptionRow;
            const optKey = target.dataset.libraryRowOptionKey;
            const existing = state.libraryRowOptions.get(rowID) ?? {};
            state.libraryRowOptions.set(rowID, { ...existing, [optKey]: target.value });
            scheduleRender();
        }
    });
}
