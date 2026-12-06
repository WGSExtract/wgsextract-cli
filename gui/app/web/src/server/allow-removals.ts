import { readOptionalFlatToml } from "./config-toml.js";

/**
 * Reads the persisted desktop opt-in (`[server].allow_removals`) from config.toml.
 * Fails closed to `false` when the file, table, or boolean value is absent or invalid.
 */
export async function readAllowRemovals(configFilePath: string): Promise<boolean> {
    try {
        const values = await readOptionalFlatToml(configFilePath);
        const server = values?.server;
        if (!server || typeof server !== "object" || Array.isArray(server)) return false;
        return (server as Record<string, unknown>).allow_removals === true;
    } catch {
        return false;
    }
}

/**
 * Appends `--allow-destructive` before any `--` separator when opted in, without duplicating it.
 */
export function cliRemovalArguments(args: string[], allowRemovals: boolean): string[] {
    if (!allowRemovals) return args;
    const separator = args.indexOf("--");
    const options = separator < 0 ? args : args.slice(0, separator);
    if (options.includes("--allow-destructive")) return args;
    const tail = separator < 0 ? [] : args.slice(separator);
    return [...options, "--allow-destructive", ...tail];
}
