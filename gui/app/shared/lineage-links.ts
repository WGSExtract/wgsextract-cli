import { defaultPolicy, type LineageLinkTemplate } from "./policy.js";

/**
 * Public external links for Y-DNA and mtDNA haplogroup results (YFull YTree/MTree, HRAS, and FTDNA).
 *
 * Single mapping from lineage operation IDs to links, and strict server-side URL validation
 * so only canonical policy-configured destinations containing only the URL-encoded haplogroup name
 * can be opened after network consent.
 */

export type LineageKind = "y" | "mt";
export type LineageExternalLinkId = "yfull" | "hras" | "ftdna" | "phylotree" | "mitoleaf" | "theytree" | "isogg";
export type LineageExternalLink = { id: LineageExternalLinkId; href: string; haplogroup: string };

const lineagePolicy = defaultPolicy().network_links.lineage_links;

const LINEAGE_OP_KIND: Readonly<Record<string, LineageKind>> = {
    "lineage/y": "y",
    "lineage/mt": "mt",
};

const UNKNOWN_HAPLOGROUPS: ReadonlySet<string> = new Set(
    lineagePolicy.unknown_haplogroups.map((item) => item.toLowerCase()),
);

const MAX_HAPLOGROUP_LENGTH = lineagePolicy.max_haplogroup_length;

const yTemplatesById: ReadonlyMap<string, LineageLinkTemplate> = new Map(
    lineagePolicy.y_templates.map((tpl) => [tpl.id, tpl]),
);
const mtTemplatesById: ReadonlyMap<string, LineageLinkTemplate> = new Map(
    lineagePolicy.mt_templates.map((tpl) => [tpl.id, tpl]),
);

const ALLOWED_LINK_ID_SET: ReadonlySet<string> = new Set<LineageExternalLinkId>(["yfull", "hras", "ftdna", "phylotree", "mitoleaf", "theytree", "isogg"]);

function isLineageExternalLinkId(id: string): id is LineageExternalLinkId {
    return ALLOWED_LINK_ID_SET.has(id);
}

interface CompiledLineageTemplate {
    readonly prefix: string;
    readonly suffix: string;
}

const COMPILED_TEMPLATES: readonly CompiledLineageTemplate[] = [
    ...lineagePolicy.y_templates,
    ...lineagePolicy.mt_templates,
].map((tpl) => {
    const marker = "{haplogroup}";
    const idx = tpl.url_template.indexOf(marker);
    if (idx < 0) {
        throw new Error(`Lineage link template ${tpl.id} is missing ${marker}`);
    }
    return {
        prefix: tpl.url_template.slice(0, idx),
        suffix: tpl.url_template.slice(idx + marker.length),
    };
});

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

function isTheytreeId(treeId: unknown): boolean {
    if (typeof treeId !== "string") return false;
    const lowered = treeId.trim().toLowerCase();
    return lowered === "theytree" || lowered.startsWith("theytree-");
}

function theytreeTarget(kind: LineageKind, haplogroup: unknown): string | undefined {
    if (typeof haplogroup !== "string" || hasControlChar(haplogroup) || hasLoneSurrogate(haplogroup)) {
        return undefined;
    }
    if (kind === "y") {
        const idx = haplogroup.indexOf("*");
        return normalizeHaplogroup(idx >= 0 ? haplogroup.slice(0, idx) : haplogroup);
    }
    return normalizeHaplogroup(haplogroup);
}

function primaryTreeId(details: Record<string, unknown> | undefined): string | undefined {
    const tree = details?.["tree"];
    if (tree && typeof tree === "object" && !Array.isArray(tree)) {
        const id = (tree as Record<string, unknown>)["id"];
        if (typeof id === "string" && id.trim()) return id.trim();
    }
    return undefined;
}

function firstValidMarker(marker: unknown): string | undefined {
    if (typeof marker !== "string") return undefined;
    for (const part of marker.split(";")) {
        const cleaned = normalizeHaplogroup(part);
        if (cleaned && cleaned.toLowerCase() !== "etc.") return cleaned;
    }
    return undefined;
}

function treeCallTarget(
    kind: LineageKind,
    entry: Record<string, unknown>,
    treeId: string | undefined,
): string | undefined {
    if (kind === "y") {
        if (isTheytreeId(treeId)) {
            return theytreeTarget("y", entry["haplogroup"]);
        }
        return firstValidMarker(entry["haplogroup_marker"]) ?? normalizeHaplogroup(entry["haplogroup"]);
    }
    return normalizeHaplogroup(entry["haplogroup"]);
}

function theytreeCallHaplogroup(
    kind: LineageKind,
    details: Record<string, unknown> | undefined,
): string | undefined {
    const calls = details?.["tree_calls"];
    if (!Array.isArray(calls)) return undefined;
    for (const entry of calls) {
        if (!entry || typeof entry !== "object") continue;
        const rec = entry as Record<string, unknown>;
        if (!isTheytreeId(rec["id"])) continue;
        const target = theytreeTarget(kind, rec["haplogroup"]);
        if (target) return target;
    }
    return undefined;
}

const PHYLOTREE_PREFIXES: ReadonlyArray<readonly [string, string]> = [
    ["L0", "L0"], ["L1", "L1"], ["L2", "L2"], ["L3", "L3"], ["L4", "L4"], ["L5", "L5"], ["L6", "L6"],
    ["M7", "M7"], ["M8", "M8"], ["M9", "M9"], ["N1", "N1"], ["N2", "N2"], ["N9", "N9"],
    ["R0", "R0"], ["R9", "R9"], ["HV", "R0"], ["JT", "JT"], ["CZ", "M8"],
];

/** Map an mtDNA haplogroup to its PhyloTree Build 17 subtree page (matching Python & Go). */
export function phylotreeSubtreePage(haplogroup: string): string {
    const hg = haplogroup.trim().toUpperCase();
    if (!hg) return "index";
    for (const [prefix, page] of PHYLOTREE_PREFIXES) {
        if (hg.startsWith(prefix)) {
            const last = prefix[prefix.length - 1] ?? "";
            const next = hg[prefix.length] ?? "";
            if (last >= "0" && last <= "9" && next >= "0" && next <= "9") continue;
            return page;
        }
    }
    const lead = hg[0] ?? "";
    if (lead === "H" || lead === "V") return "R0";
    if (lead === "J" || lead === "T") return "JT";
    if (lead === "U" || lead === "K") return "U";
    if (lead === "C" || lead === "Z") return "M8";
    if (lead === "E") return "M9";
    if (lead === "I") return "N1";
    if (lead === "W") return "N2";
    if (lead === "Y") return "N9";
    if (lead === "F") return "R9";
    if (lead === "M" || lead === "Q") return "M";
    if (lead === "N" || lead === "O" || lead === "S") return "N";
    if (lead === "R" || lead === "P") return "R";
    if (lead === "A" || lead === "B" || lead === "D" || lead === "G" || lead === "X") return lead;
    return "index";
}

/** Map a Y-DNA haplogroup to its top-level ISOGG tree page stem (matching Python & Go). */
export function isoggTopLevelPage(haplogroup: string): string {
    const hg = haplogroup.trim().toUpperCase();
    const lead = hg[0] ?? "";
    if (lead >= "A" && lead <= "T") return `ISOGG_Hapgrp${lead}`;
    return "index";
}

/** Build YFull, HRAS, FTDNA, or tree-specific (e.g. TheYtree, ISOGG) links containing only the URL-encoded haplogroup name. */
export function lineageExternalLinks(
    kind: LineageKind,
    haplogroup: unknown,
    treeId?: string,
): LineageExternalLink[] {
    const cleaned = isTheytreeId(treeId)
        ? theytreeTarget(kind, haplogroup)
        : normalizeHaplogroup(haplogroup);
    if (!cleaned) return [];
    const encoded = encodeHaplogroup(cleaned);
    const map = kind === "mt" ? lineagePolicy.tree_link_ids_mt : lineagePolicy.tree_link_ids_y;
    let ids: readonly string[];
    if (typeof treeId === "string" && treeId.trim()) {
        const normalizedId = treeId.trim().toLowerCase();
        const policyKey = isTheytreeId(normalizedId) ? "theytree" : normalizedId;
        ids = map[policyKey] ?? (kind === "mt" ? map["phylotree"] : undefined) ?? map["default"] ?? [];
    } else {
        ids = map["default"] ?? [];
    }
    const templates = kind === "mt" ? mtTemplatesById : yTemplatesById;
    const links: LineageExternalLink[] = [];
    for (const id of ids) {
        if (!isLineageExternalLinkId(id)) continue;
        const tpl = templates.get(id);
        if (!tpl) continue;
        const target = id === "phylotree"
            ? encodeHaplogroup(phylotreeSubtreePage(cleaned))
            : id === "isogg"
                ? encodeHaplogroup(isoggTopLevelPage(cleaned))
                : encoded;
        links.push({ id, href: tpl.url_template.replace("{haplogroup}", target), haplogroup: cleaned });
    }
    return links;
}

/** Return the normalized haplogroup identifier used for external links, preferring
 *  the terminal branch marker (`haplogroup_marker`) for Y-DNA results unless the
 *  primary tree is TheYtree (which resolves canonical clade node names). */
export function resultLinkHaplogroup(
    op: string | undefined,
    metrics: Record<string, unknown> | undefined,
    details?: Record<string, unknown>,
): string | undefined {
    const kind = lineageKindForOp(op);
    if (!kind || !metrics) return undefined;
    const treeId = primaryTreeId(details);
    if (kind === "y") {
        if (isTheytreeId(treeId)) {
            return theytreeTarget("y", metrics["haplogroup"]);
        }
        return firstValidMarker(metrics["haplogroup_marker"]) ?? normalizeHaplogroup(metrics["haplogroup"]);
    }
    return normalizeHaplogroup(metrics["haplogroup"]);
}

/** Single helper mapping a lineage operation, result metrics, and optional details to external links. */
export function resultLineageLinks(
    op: string | undefined,
    metrics: Record<string, unknown> | undefined,
    details?: Record<string, unknown>,
): LineageExternalLink[] {
    const kind = lineageKindForOp(op);
    if (!kind || !metrics) return [];
    const treeId = primaryTreeId(details);
    const links: LineageExternalLink[] = [];
    const pushUnique = (candidates: LineageExternalLink[]) => {
        for (const candidate of candidates) {
            if (!links.some((item) => item.id === candidate.id && item.href === candidate.href)) {
                links.push(candidate);
            }
        }
    };
    if (isTheytreeId(treeId)) {
        pushUnique(lineageExternalLinks(kind, metrics["haplogroup"], treeId));
        const calls = details?.["tree_calls"];
        if (Array.isArray(calls)) {
            for (const entry of calls) {
                if (!entry || typeof entry !== "object") continue;
                const rec = entry as Record<string, unknown>;
                const callId = typeof rec["id"] === "string" ? rec["id"].trim() : "";
                if (!callId || isTheytreeId(callId)) continue;
                const callTarget = treeCallTarget(kind, rec, callId);
                if (callTarget) {
                    pushUnique(lineageExternalLinks(kind, callTarget, callId));
                }
            }
        }
        return links;
    }
    const target = resultLinkHaplogroup(op, metrics, details);
    if (target) {
        pushUnique(lineageExternalLinks(kind, target));
    }
    const theytreeHg = theytreeCallHaplogroup(kind, details);
    if (theytreeHg) {
        pushUnique(lineageExternalLinks(kind, theytreeHg, "theytree"));
    }
    return links;
}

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

/** Accept only canonical policy-configured YFull, HRAS, FamilyTreeDNA Discover, or TheYtree haplogroup URLs with no extra parameters. */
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
    for (const { prefix, suffix } of COMPILED_TEMPLATES) {
        if (!value.startsWith(prefix) || !value.endsWith(suffix)) continue;
        if (value.length <= prefix.length + suffix.length) continue;
        const encoded = suffix.length > 0
            ? value.slice(prefix.length, -suffix.length)
            : value.slice(prefix.length);
        const canonical = canonicalHaplogroupSegment(encoded);
        if (canonical) return new URL(`${prefix}${canonical}${suffix}`);
    }
    return undefined;
}
