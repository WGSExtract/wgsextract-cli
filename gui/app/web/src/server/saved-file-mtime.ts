export function recordedTime(mtime?: string) {
    const millis = Date.parse(mtime ?? "");
    if (!Number.isFinite(millis)) return;
    const fraction = /\.(\d{4,6})(?:Z|[+-]\d\d:\d\d)$/.exec(mtime ?? "")?.[1];
    return BigInt(millis) * 1_000_000n + BigInt(fraction?.padEnd(6, "0").slice(3) ?? "0") * 1_000n;
}

export function matchesRecordedMtime(mtimeNs: bigint, recorded?: bigint) {
    if (recorded === undefined) return true;
    // The CLI serializes stat's floating-point timestamp to microseconds.
    const drift = mtimeNs - recorded;
    return drift >= -1_000n && drift <= 1_000n;
}
