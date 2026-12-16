/**
 * Public external links for Y-DNA and mtDNA haplogroup results (YFull YTree/MTree and HRAS).
 *
 * Single mapping from lineage operation IDs to links, and strict server-side URL validation
 * so only canonical YFull/HRAS destinations containing only the URL-encoded haplogroup name
 * can be opened after network consent.
 */

export type LineageKind = "y" | "mt";
export type LineageExternalLinkId = "yfull" | "hras";
export type LineageExternalLink = { id: LineageExternalLinkId; href: string };

const LINEAGE_OP_KIND: Readonly<Record<string, LineageKind>> = {
    "lineage/y": "y",
    "lineage/mt": "mt",
};

const UNKNOWN_HAPLOGROUPS = new Set([
    "na",
    "n/a",
    "unknown",
    "none",
    "unclassified",
    "undetermined",
    "-",
    ".",
    "..",
    "?",
]);

const MAX_HAPLOGROUP_LENGTH = 128;

function hasControlChar(value: string): boolean {
    for (let index = 0; index < value.length; index += 1) {
        const code = value.charCodeAt(index);
        if (code <= 0x1f || code === 0x7f) return true;
    }
    return false;
}

function hasLoneSurrogate(value: string): boolean {
    for (let index = 0; index < value.length; index += 1) {
        const code = value.charCodeAt(index);
        if (code >= 0xd800 && code <= 0xdbff) {
            const next = value.charCodeAt(index + 1);
            if (next >= 0xdc00 && next <= 0xdfff) {
                index += 1;
            } else {
                return true;
            }
        } else if (code >= 0xdc00 && code <= 0xdfff) {
            return true;
        }
    }
    return false;
}

/** Return the trimmed haplogroup name, or undefined if empty, unknown, or unsafe. */
export function normalizeHaplogroup(value: unknown): string | undefined {
    if (typeof value !== "string" || hasControlChar(value) || hasLoneSurrogate(value)) {
        return undefined;
    }
    const trimmed = value.trim();
    if (!trimmed || trimmed.length > MAX_HAPLOGROUP_LENGTH) {
        return undefined;
    }
    if (UNKNOWN_HAPLOGROUPS.has(trimmed.toLowerCase())) return undefined;
    return trimmed;
}

/** RFC 3986 percent-encoding matching Python's urllib.parse.quote(value, safe=""). */
export function encodeHaplogroup(value: string): string {
    return encodeURIComponent(value).replace(
        /[!'()*]/g,
        (ch) => `%${ch.charCodeAt(0).toString(16).toUpperCase()}`,
    );
}

/** Map a lineage CLI/server op ID to its lineage kind, or undefined for other operations. */
export function lineageKindForOp(op: string | undefined): LineageKind | undefined {
    if (!op || !Object.hasOwn(LINEAGE_OP_KIND, op)) return undefined;
    return LINEAGE_OP_KIND[op];
}

/** Build YFull and HRAS links containing only the URL-encoded haplogroup name. */
export function lineageExternalLinks(kind: LineageKind, haplogroup: unknown): LineageExternalLink[] {
    const cleaned = normalizeHaplogroup(haplogroup);
    if (!cleaned) return [];
    const encoded = encodeHaplogroup(cleaned);
    if (kind === "mt") {
        return [
            { id: "yfull", href: `https://www.yfull.com/mtree/${encoded}/` },
            { id: "hras", href: `https://hras.yseq.net/?dna_type=mt&hg=${encoded}` },
        ];
    }
    return [
        { id: "yfull", href: `https://www.yfull.com/tree/${encoded}/` },
        { id: "hras", href: `https://hras.yseq.net/?dna_type=y&hg=${encoded}` },
    ];
}

/** Return the normalized haplogroup identifier used for external links, preferring
 *  the terminal branch marker (`haplogroup_marker`) for Y-DNA results. */
export function resultLinkHaplogroup(
    op: string | undefined,
    metrics: Record<string, unknown> | undefined,
): string | undefined {
    const kind = lineageKindForOp(op);
    if (!kind || !metrics) return undefined;
    if (kind === "y") {
        return normalizeHaplogroup(metrics["haplogroup_marker"]) ?? normalizeHaplogroup(metrics["haplogroup"]);
    }
    return normalizeHaplogroup(metrics["haplogroup"]);
}

/** Single helper mapping a lineage operation and result metrics to external links. */
export function resultLineageLinks(
    op: string | undefined,
    metrics: Record<string, unknown> | undefined,
): LineageExternalLink[] {
    const kind = lineageKindForOp(op);
    const target = resultLinkHaplogroup(op, metrics);
    if (!kind || !target) return [];
    return lineageExternalLinks(kind, target);
}

const yfullPathPattern = /^\/(tree|mtree)\/([^/]+)\/$/;
const hrasSearchPattern = /^\?dna_type=(y|mt)&hg=([^&]+)$/;
const ftdnaPathPattern = /^\/(y-dna|mtdna)\/([^/]+)\/tree$/;
const theytreePathPattern = /^\/tree\/([^/]+)$/;

function canonicalHaplogroupSegment(encoded: string): string | undefined {
    let decoded: string;
    try {
        decoded = decodeURIComponent(encoded);
    } catch {
        return undefined;
    }
    const normalized = normalizeHaplogroup(decoded);
    if (!normalized) return undefined;
    const canonical = encodeHaplogroup(normalized);
    return canonical === encoded ? canonical : undefined;
}

/** Accept only canonical YFull YTree/MTree, HRAS, FamilyTreeDNA Discover, or TheYtree haplogroup URLs with no extra parameters. */
export function lineageLinkUrl(value: unknown): URL | undefined {
    if (typeof value !== "string") return undefined;
    let parsed: URL;
    try {
        parsed = new URL(value);
    } catch {
        return undefined;
    }
    if (
        parsed.protocol !== "https:"
        || parsed.username
        || parsed.password
        || parsed.port
        || parsed.hash
        || parsed.href !== value
    ) {
        return undefined;
    }
    if (parsed.hostname === "www.yfull.com" && parsed.search === "") {
        const match = yfullPathPattern.exec(parsed.pathname);
        if (!match?.[1] || !match[2]) return undefined;
        const canonical = canonicalHaplogroupSegment(match[2]);
        return canonical ? new URL(`https://www.yfull.com/${match[1]}/${canonical}/`) : undefined;
    }
    if (parsed.hostname === "hras.yseq.net" && parsed.pathname === "/") {
        const match = hrasSearchPattern.exec(parsed.search);
        if (!match?.[1] || !match[2]) return undefined;
        const canonical = canonicalHaplogroupSegment(match[2]);
        return canonical ? new URL(`https://hras.yseq.net/?dna_type=${match[1]}&hg=${canonical}`) : undefined;
    }
    if (parsed.hostname === "discover.familytreedna.com" && parsed.search === "") {
        const match = ftdnaPathPattern.exec(parsed.pathname);
        if (!match?.[1] || !match[2]) return undefined;
        const canonical = canonicalHaplogroupSegment(match[2]);
        return canonical ? new URL(`https://discover.familytreedna.com/${match[1]}/${canonical}/tree`) : undefined;
    }
    if (parsed.hostname === "www.theytree.com" && parsed.search === "") {
        if (parsed.pathname === "/mttree/") {
            return new URL("https://www.theytree.com/mttree/");
        }
        const match = theytreePathPattern.exec(parsed.pathname);
        if (!match?.[1]) return undefined;
        const canonical = canonicalHaplogroupSegment(match[1]);
        return canonical ? new URL(`https://www.theytree.com/tree/${canonical}`) : undefined;
    }
    return undefined;
}
