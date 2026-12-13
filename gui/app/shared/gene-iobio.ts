import { defaultPolicy } from "./policy.js";

const externalToolsPolicy = defaultPolicy().network_links.external_tools;

// Changing the licence or disclosure requires a new per-launch consent version.
export const geneIobioConsentVersion = externalToolsPolicy.gene_iobio_consent_version;
export const geneIobioUrl = externalToolsPolicy.gene_iobio_url;

export function geneIobioBuild(build: string): string | undefined {
    const builds = externalToolsPolicy.gene_iobio_builds;
    return Object.hasOwn(builds, build) ? builds[build] : undefined;
}
