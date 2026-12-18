import { commandCertifications } from "./generated/command-certifications.js";
import { defaultPolicy } from "./policy.js";
import type { ActionSpec } from "./types.js";

const certificationBaseUrl = defaultPolicy().network_links.external_tools.certification_base_url;

export function certificationEvidenceUrl(path: string): URL | undefined {
    if (!Object.hasOwn(commandCertifications, path)) return undefined;
    return new URL(`${certificationBaseUrl}#command-${encodeURIComponent(path.replaceAll(" ", "-"))}`);
}

export function actionCertification(action: ActionSpec) {
    const command = action.command;
    let path = action.serverOperation?.operation.replaceAll("/", " ");
    if (command) {
        if (!/(?:^|[/\\])run-wgsextract\.(?:sh|ps1|bat)$/i.test(command.executable)) {
            return undefined;
        }
        const words = [];
        for (const argument of command.arguments ?? []) {
            if (argument.startsWith("-") || argument.includes("{{")) break;
            words.push(argument);
        }
        // In `data get bootstrap` the dataset is an argument, not a subcommand.
        const [group, verb] = words;
        if (words.length === 3 && group === "data" && (verb === "get" || verb === "check" || verb === "remove")) {
            words.pop();
        }
        path = words.join(" ");
    }
    // Tools page buttons install, remove or check one tool: a badge there reads
    // as that tool's rating, not the dependency manager's.
    if (path?.startsWith("tools ")) return undefined;
    const level = path && Object.hasOwn(commandCertifications, path) ? commandCertifications[path] : undefined;
    return path && level ? { path, level } : undefined;
}
