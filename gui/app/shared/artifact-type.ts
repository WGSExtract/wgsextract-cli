import { defaultPolicy } from "./policy.js";

const artifactLimits = defaultPolicy().limits.artifacts;
const inlineTypes = new Map(Object.entries(artifactLimits.inline_content_types));
const maxInlineBytes = artifactLimits.max_inline_bytes;
const systemOpenableExtraExtensions = new Set(
    artifactLimits.system_openable_extra_extensions.map((ext) => ext.toLowerCase()),
);

function lowercaseExtension(name: string): string | undefined {
    return /\.[a-z0-9]+$/i.exec(name)?.[0].toLowerCase();
}

export function inlineType(name: string, size: number) {
    const extension = lowercaseExtension(name);
    return extension && size <= maxInlineBytes ? inlineTypes.get(extension) : undefined;
}

export function systemOpenable(name: string) {
    if (inlineType(name, 0)) return true;
    const extension = lowercaseExtension(name);
    return extension !== undefined && systemOpenableExtraExtensions.has(extension);
}
