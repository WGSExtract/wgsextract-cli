// Shared public URLs and safe public HTTPS validation for external links.
export const PROJECT_REPOSITORY_URL = "https://github.com/WGSExtract/wgsextract-cli";
export const HIRISPLEX_CALCULATOR_URL = "https://hirisplex.erasmusmc.nl/";

function isLoopbackHost(hostname: string): boolean {
    const host = hostname.toLowerCase();
    return (
        host === "localhost" ||
        host.endsWith(".localhost") ||
        host === "127.0.0.1" ||
        host === "::1" ||
        host === "[::1]" ||
        host === "0.0.0.0"
    );
}

/** Accept well-formed public https:// URLs without credentials or loopback hosts. */
export function safePublicHttpsUrl(value: unknown): URL | undefined {
    if (typeof value !== "string" || !value.trim()) return undefined;
    let url: URL;
    try {
        url = new URL(value);
    } catch {
        return undefined;
    }
    if (url.protocol !== "https:" || url.username || url.password || !url.hostname) return undefined;
    if (isLoopbackHost(url.hostname)) return undefined;
    return url;
}

export function learnDocUrl(value: unknown): URL | undefined {
    return safePublicHttpsUrl(value);
}
