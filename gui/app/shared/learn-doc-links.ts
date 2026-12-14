import { defaultPolicy } from "./policy.js";

const networkLinksPolicy = defaultPolicy().network_links;

// Exact public destinations opened by Next on request.
export const PROJECT_REPOSITORY_URL = networkLinksPolicy.external_tools.project_repository_url;
export const HIRISPLEX_CALCULATOR_URL = networkLinksPolicy.external_tools.hirisplex_calculator_url;

const allowed: ReadonlySet<string> = new Set(networkLinksPolicy.learn_doc_allowlist);

export function learnDocUrl(value: unknown): URL | undefined {
    return typeof value === "string" && allowed.has(value) ? new URL(value) : undefined;
}
