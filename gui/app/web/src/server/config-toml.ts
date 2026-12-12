import { readFile } from "node:fs/promises";
import { parse, stringify } from "smol-toml";
import { errnoCode } from "./errors.js";

/** Legacy config.toml aliases mirrored from core/config.py:CONFIG_ALIASES. */
export const CONFIG_ALIASES: Readonly<Record<string, string>> = {
    input: "input_path",
    outdir: "output_directory",
    ref: "reference_fasta",
    reflib: "reference_library",
    dataset_library: "mygenomes_library",
    genome_library: "mygenomes_library",
    genomes: "mygenomes_library",
    threads: "cpu_threads",
    memory: "memory_limit",
    haplogrep_path: "haplogrep_executable",
    haplocheck_path: "haplocheck_executable",
    jar_dir: "jar_directory",
    vep_cache: "vep_cache_directory",
    input_vcf: "default_input_vcf",
    mother_vcf: "mother_vcf_path",
    father_vcf: "father_vcf_path",
};

/** Remove any legacy alias keys that map onto ``canonicalKey``. */
export function deleteConfigAliasesFor(values: Record<string, unknown>, canonicalKey: string): void {
    for (const [alias, canonical] of Object.entries(CONFIG_ALIASES)) {
        if (canonical === canonicalKey) {
            delete values[alias];
        }
    }
}

/** Parse raw TOML without synthesizing canonical copies of legacy aliases. */
export function parseRawConfigToml(text: string): Record<string, unknown> {
    return parse(text);
}

/** Return a lookup view with legacy alias keys expanded onto canonical names without mutating ``raw``. */
export function expandConfigAliases(raw: Record<string, unknown>): Record<string, unknown> {
    const values = { ...raw };
    for (const [alias, canonical] of Object.entries(CONFIG_ALIASES)) {
        if (!Object.hasOwn(values, canonical) && Object.hasOwn(values, alias)) {
            const old = values[alias];
            if (old !== undefined) {
                values[canonical] = old;
            }
        }
    }
    return values;
}

/** Read legacy alias keys without shadowing a deliberately set canonical value. */
export function parseConfigToml(text: string): Record<string, unknown> {
    return expandConfigAliases(parseRawConfigToml(text));
}

export { stringify as serializeConfigToml };

export async function readOptionalRawFlatToml(filePath: string): Promise<Record<string, unknown> | null> {
    try {
        return parseRawConfigToml(await readFile(filePath, "utf8"));
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT") {
            return null;
        }
        throw error;
    }
}

export async function readOptionalFlatToml(filePath: string): Promise<Record<string, unknown> | null> {
    try {
        return parseConfigToml(await readFile(filePath, "utf8"));
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT") {
            return null;
        }
        throw error;
    }
}
