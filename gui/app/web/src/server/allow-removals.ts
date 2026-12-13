/**
 * Appends `--allow-destructive` before any `--` separator when enabled, without duplicating it.
 * Used when the local desktop app launches its bundled loopback CLI job server; standalone
 * CLI `wgsextract serve` remains conservative unless `--allow-destructive` is passed explicitly.
 * Lab and original files remain hard-protected (`403 lab_file_protected`) regardless.
 */
export function cliRemovalArguments(args: string[], allowRemovals = true): string[] {
    if (!allowRemovals) return args;
    const separator = args.indexOf("--");
    const options = separator < 0 ? args : args.slice(0, separator);
    if (options.includes("--allow-destructive")) return args;
    const tail = separator < 0 ? [] : args.slice(separator);
    return [...options, "--allow-destructive", ...tail];
}
