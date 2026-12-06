export type SortDirection = "ascending" | "descending";

export type TableSort<K extends string = string> = {
  column: K;
  direction: SortDirection;
};

export type SortValue = string | number | null | undefined;

export type SortOption<K extends string = string> = {
  id: K;
  label: string;
};

export type SortColumn<T, K extends string = string> = SortOption<K> & {
  value: (row: T) => SortValue;
  tieBreak?: (row: T) => SortValue;
};

const collators = new Map<string, Intl.Collator>();

function collatorFor(locale?: string): Intl.Collator {
  const key = locale ?? "";
  let collator = collators.get(key);
  if (!collator) {
    collator = new Intl.Collator(locale || undefined, { numeric: true, sensitivity: "base" });
    collators.set(key, collator);
  }
  return collator;
}

function normalizeSortValue(value: SortValue): string | number | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

/** Whether every whitespace-separated keyword in `query` appears in `parts` (case-insensitive). */
export function matchesKeywordQuery(parts: readonly (string | null | undefined)[], query: string): boolean {
  const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return true;
  const haystack = parts.filter(Boolean).join(" ").toLocaleLowerCase();
  return terms.every((term) => haystack.includes(term));
}

/** Clicking a new column starts ascending; clicking the active column reverses it. */
export function nextTableSort<K extends string>(current: TableSort<K> | null, column: K): TableSort<K> {
  if (current?.column === column) {
    return { column, direction: current.direction === "ascending" ? "descending" : "ascending" };
  }
  return { column, direction: "ascending" };
}

/** WAI-ARIA `aria-sort` value for a sortable column header. */
export function ariaSort<K extends string>(sort: TableSort<K> | null, column: K): "ascending" | "descending" | "none" {
  return sort?.column === column ? sort.direction : "none";
}

export function compareSortValues(left: string | number, right: string | number, locale?: string): number {
  if (typeof left === "number" && typeof right === "number") return left - right;
  return collatorFor(locale).compare(String(left), String(right));
}

/**
 * Returns rows in the active sort order, or a shallow copy of the original default order when `sort` is null.
 * Empty/missing values always sort last regardless of direction; ties preserve original order.
 */
export function sortTableRows<T, K extends string>(
  rows: readonly T[],
  columns: readonly SortColumn<T, K>[],
  sort: TableSort<K> | null,
  locale?: string
): T[] {
  const spec = sort ? columns.find((candidate) => candidate.id === sort.column) : undefined;
  if (!sort || !spec) return [...rows];
  const keyed = rows.map((row, index) => ({
    row,
    index,
    value: normalizeSortValue(spec.value(row)),
    tie: spec.tieBreak ? normalizeSortValue(spec.tieBreak(row)) : null,
  }));
  keyed.sort((left, right) => {
    if (left.value === null || right.value === null) {
      if (left.value !== right.value) return left.value === null ? 1 : -1;
    } else {
      const order = compareSortValues(left.value, right.value, locale);
      if (order !== 0) return sort.direction === "descending" ? -order : order;
    }
    if (left.tie !== null && right.tie !== null) {
      const tieOrder = compareSortValues(left.tie, right.tie, locale);
      if (tieOrder !== 0) return tieOrder;
    } else if (left.tie !== right.tie) {
      return left.tie === null ? 1 : -1;
    }
    return left.index - right.index;
  });
  return keyed.map((entry) => entry.row);
}
