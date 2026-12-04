export * from "./rendering-controls.js";
export * from "./rendering-context.js";
export * from "./rendering-placeholders.js";
export * from "./rendering-conditions.js";
export * from "./rendering-rows.js";
export * from "./rendering-toml.js";

/** Whether every word of `filter` appears in `text`. */
export function rowMatchesFilter(text: string, filter: string): boolean {
    const haystack = text.toLowerCase();
    return filter.toLowerCase().split(/\s+/).filter(Boolean).every((word) => haystack.includes(word));
}

/** Human-readable binary byte size (e.g. "0 B", "412.3 MB", "2.5 GB"). */
export function formatStorageBytes(bytes: number): string {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
    const units: readonly [number, string][] = [
        [1024 ** 4, "TB"],
        [1024 ** 3, "GB"],
        [1024 ** 2, "MB"],
        [1024, "KB"],
    ];
    for (const [scale, label] of units) {
        if (bytes >= scale) {
            return `${(bytes / scale).toFixed(bytes >= 1024 ** 4 ? 2 : 1)} ${label}`;
        }
    }
    return `${Math.round(bytes)} B`;
}
