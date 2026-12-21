import type { LocalTrack } from "../../../shared/genome-viewer.js";
import type { IgvLocalTrack } from "./genome-viewer-privacy.js";

export interface CfastaInsertion {
    pos: number; // 1-based anchor position
    seq: string;
    a1: string;
    a2: string;
}

export interface CfastaBin {
    start: number;
    end: number;
    called: number;
    uncalled: number;
    het: number;
    del: number;
    ins: number;
}

export interface CfastaSlice {
    chr: string;
    start: number;
    end: number;
    contigLen: number;
    mode: "bases" | "bins";
    symbols?: string;
    insertions?: CfastaInsertion[];
    bins?: CfastaBin[];
    refSeq?: string;
}

interface CfastaGenome {
    getSequence?(chr: string, start: number, end: number): Promise<string | undefined>;
}

interface CfastaBrowser {
    genome: CfastaGenome;
}

interface DrawOptions {
    context: CanvasRenderingContext2D;
    pixelWidth: number;
    pixelHeight: number;
    bpStart: number;
    bpPerPixel: number;
    referenceFrame: { chr: string; start: number; bpPerPixel: number };
    features?: CfastaSlice[];
}

interface ClickState {
    genomicLocation: number;
    viewport?: { cachedFeatures?: CfastaSlice[]; referenceFrame?: { chr: string; bpPerPixel: number } };
}

const BASE_COLORS: Record<string, string> = {
    A: "rgb(0, 200, 0)",
    C: "rgb(0, 0, 200)",
    G: "rgb(209, 113, 5)",
    T: "rgb(255, 0, 0)",
};

const INSERTION_COLOR = "rgb(138, 94, 161)";
const REF_MATCH_FILL = "rgb(212, 212, 212)";
const DELETION_STROKE = "rgb(34, 34, 34)";
const TRACK_HEIGHT = 64;
const ROW_HEIGHT = 18;
const ROW1_Y = 12;
const ROW2_Y = 36;

export function decodeConsensusPair(ch: string): [string, string] {
    const u = ch === "=" ? "-" : ch.toUpperCase();
    switch (u) {
        case "A": return ["A", "A"];
        case "C": return ["C", "C"];
        case "G": return ["G", "G"];
        case "T": return ["T", "T"];
        case "R": return ["A", "G"];
        case "Y": return ["C", "T"];
        case "S": return ["C", "G"];
        case "W": return ["A", "T"];
        case "K": return ["G", "T"];
        case "M": return ["A", "C"];
        case "B": return ["A", "-"];
        case "D": return ["C", "-"];
        case "H": return ["G", "-"];
        case "V": return ["T", "-"];
        case "-": return ["-", "-"];
        default: return ["N", "N"];
    }
}

function formatAlleleLabel(allele: string): string {
    if (allele === "-") return "Deletion (-)";
    if (allele === "N") return "Unread (N)";
    return allele;
}

function drawInsertionMarker(ctx: CanvasRenderingContext2D, x: number, y: number, height: number, wide: boolean) {
    const cx = Math.round(x);
    const serif = wide ? 4 : 2;
    ctx.strokeStyle = INSERTION_COLOR;
    ctx.fillStyle = INSERTION_COLOR;
    ctx.lineWidth = wide ? 2.5 : 1.5;
    ctx.beginPath();
    ctx.moveTo(cx, y - 1);
    ctx.lineTo(cx, y + height + 1);
    ctx.moveTo(cx - serif, y - 1);
    ctx.lineTo(cx + serif, y - 1);
    ctx.moveTo(cx - serif, y + height + 1);
    ctx.lineTo(cx + serif, y + height + 1);
    ctx.stroke();
}

export function createCfastaTrack(
    browser: CfastaBrowser,
    config: LocalTrack<File | string>,
    removable = true,
): IgvLocalTrack & Record<string, unknown> {
    const url = typeof config.url === "string" ? config.url : "";
    const headers = config.headers ?? {};

    const track: IgvLocalTrack & Record<string, unknown> = {
        type: "cfasta",
        format: config.format,
        name: config.name,
        id: config.name,
        config,
        browser,
        height: TRACK_HEIGHT,
        minHeight: TRACK_HEIGHT,
        maxHeight: TRACK_HEIGHT,
        autoHeight: false,
        removable,
        visibilityWindow: -1,
        supportsWholeGenome: () => false,

        async getFeatures(chr: string, start: number, end: number): Promise<CfastaSlice[]> {
            if (!url || !chr || chr.toLowerCase() === "all") return [];
            const s = Math.max(0, Math.floor(start));
            const e = Math.max(s, Math.ceil(end));
            const query = new URLSearchParams({
                chr,
                start: String(s),
                end: String(e),
            });
            const response = await fetch(`${url}?${query.toString()}`, {
                method: "GET",
                headers,
                credentials: "same-origin",
            });
            if (!response.ok) return [];
            const slice = await response.json() as CfastaSlice;
            if (slice.mode === "bases" && slice.symbols && browser.genome.getSequence) {
                try {
                    const refSeq = await browser.genome.getSequence(chr, slice.start, slice.end);
                    if (typeof refSeq === "string") {
                        slice.refSeq = refSeq.toUpperCase();
                    }
                } catch {
                    // Reference fetch is optional; mismatches fall back to base colors.
                }
            }
            return [slice];
        },

        computePixelHeight(): number {
            return TRACK_HEIGHT;
        },

        draw(options: DrawOptions): void {
            const { context: ctx, pixelWidth, pixelHeight, referenceFrame, features } = options;
            const bpStart = options.bpStart ?? referenceFrame.start;
            const bpPerPixel = options.bpPerPixel ?? referenceFrame.bpPerPixel;
            ctx.clearRect(0, 0, pixelWidth, pixelHeight);
            if (!features?.length || !bpPerPixel || bpPerPixel <= 0) return;

            const slice = features[0];
            if (!slice) return;

            if (slice.mode === "bins" && slice.bins?.length) {
                for (const bin of slice.bins) {
                    const x1 = (bin.start - bpStart) / bpPerPixel;
                    const x2 = (bin.end - bpStart) / bpPerPixel;
                    if (x2 < 0 || x1 > pixelWidth) continue;
                    const w = Math.max(1, x2 - x1);
                    const total = bin.called + bin.uncalled;
                    if (total <= 0) continue;
                    const calledFrac = bin.called / total;
                    if (calledFrac > 0) {
                        ctx.fillStyle = "rgb(198, 208, 218)";
                        const barH = Math.max(2, Math.round(ROW_HEIGHT * calledFrac));
                        ctx.fillRect(x1, ROW1_Y + (ROW_HEIGHT - barH), w, barH);
                        ctx.fillRect(x1, ROW2_Y + (ROW_HEIGHT - barH), w, barH);
                    }
                    if (bin.het > 0 || bin.del > 0) {
                        const varFrac = Math.min(1, (bin.het + bin.del) / Math.max(1, bin.called));
                        ctx.fillStyle = bin.del > bin.het ? "rgb(60, 60, 60)" : "rgb(37, 99, 235)";
                        const tickH = Math.max(3, Math.round(ROW_HEIGHT * Math.min(1, varFrac * 4)));
                        ctx.fillRect(x1, ROW1_Y + (ROW_HEIGHT - tickH), w, tickH);
                        ctx.fillRect(x1, ROW2_Y + (ROW_HEIGHT - tickH), w, tickH);
                    }
                    if (bin.ins > 0) {
                        ctx.fillStyle = INSERTION_COLOR;
                        ctx.fillRect(x1, ROW1_Y - 3, Math.max(2, w * 0.4), 4);
                        ctx.fillRect(x1, ROW2_Y + ROW_HEIGHT, Math.max(2, w * 0.4), 4);
                    }
                }
                return;
            }

            const symbols = slice.symbols ?? "";
            if (!symbols.length) return;
            const refSeq = slice.refSeq ?? "";
            const pxPerBp = 1 / bpPerPixel;
            const showLetters = pxPerBp >= 8;
            const firstIdx = Math.max(0, Math.floor(bpStart - slice.start) - 1);
            const lastIdx = Math.min(symbols.length, Math.ceil(bpStart + pixelWidth * bpPerPixel - slice.start) + 1);

            if (showLetters) {
                ctx.font = `bold ${Math.min(12, Math.max(9, Math.floor(pxPerBp * 0.78)))}px monospace`;
                ctx.textAlign = "center";
                ctx.textBaseline = "middle";
            }

            const drawCell = (allele: string, refBase: string, x: number, w: number, y: number) => {
                if (allele === "N") return;
                if (allele === "-") {
                    ctx.strokeStyle = DELETION_STROKE;
                    ctx.lineWidth = 2;
                    ctx.beginPath();
                    ctx.moveTo(x, y + ROW_HEIGHT / 2);
                    ctx.lineTo(x + w, y + ROW_HEIGHT / 2);
                    ctx.stroke();
                    return;
                }
                const isMatch = refBase !== "" && refBase !== "N" && allele === refBase;
                ctx.fillStyle = isMatch ? REF_MATCH_FILL : (BASE_COLORS[allele] ?? REF_MATCH_FILL);
                ctx.fillRect(x, y, Math.max(1, w - (pxPerBp >= 6 ? 0.5 : 0)), ROW_HEIGHT);
                if (showLetters) {
                    ctx.fillStyle = isMatch ? "#444" : "#fff";
                    ctx.fillText(allele, x + w / 2, y + ROW_HEIGHT / 2 + 0.5);
                }
            };

            for (let i = firstIdx; i < lastIdx; i++) {
                const pos0 = slice.start + i;
                const x = (pos0 - bpStart) / bpPerPixel;
                const w = Math.max(1, pxPerBp);
                const sym = symbols[i] ?? "N";
                const refBase = refSeq[i] ?? "";
                const [a1, a2] = decodeConsensusPair(sym);
                drawCell(a1, refBase, x, w, ROW1_Y);
                drawCell(a2, refBase, x, w, ROW2_Y);
            }

            // Draw purple IGV-style "I" insertion markers on the right edge of each anchored base.
            if (slice.insertions?.length) {
                const wide = pxPerBp >= 4;
                for (const ins of slice.insertions) {
                    const x = (ins.pos - bpStart) / bpPerPixel;
                    if (x < -8 || x > pixelWidth + 8) continue;
                    if (ins.a1) {
                        drawInsertionMarker(ctx, x, ROW1_Y, ROW_HEIGHT, wide);
                    }
                    if (ins.a2) {
                        drawInsertionMarker(ctx, x, ROW2_Y, ROW_HEIGHT, wide);
                    }
                }
            }
        },

        popupData(clickState: ClickState): { name: string; value: string }[] {
            const slice = clickState.viewport?.cachedFeatures?.[0];
            if (!slice) return [];
            const pos0 = Math.floor(clickState.genomicLocation);
            const pos1 = pos0 + 1;
            const items: { name: string; value: string }[] = [
                { name: "Position", value: `${slice.chr}:${pos1.toLocaleString()}` },
            ];
            if (slice.mode === "bases" && slice.symbols) {
                const idx = pos0 - slice.start;
                if (idx >= 0 && idx < slice.symbols.length) {
                    const sym = slice.symbols[idx] ?? "N";
                    const refBase = slice.refSeq?.[idx] ?? "";
                    const [a1, a2] = decodeConsensusPair(sym);
                    if (refBase) items.push({ name: "Reference", value: refBase });
                    items.push({ name: "cFASTA Symbol", value: sym });
                    items.push({ name: "Allele 1", value: formatAlleleLabel(a1) });
                    items.push({ name: "Allele 2", value: formatAlleleLabel(a2) });
                }
                const bpPerPixel = clickState.viewport?.referenceFrame?.bpPerPixel ?? 1;
                const tol = Math.max(1, Math.ceil(bpPerPixel * 5));
                const nearby = (slice.insertions ?? []).find((ins) => Math.abs(ins.pos - pos1) <= tol);
                if (nearby) {
                    const zygosity = nearby.a1 && nearby.a2
                        ? (nearby.a1 === nearby.a2 ? "Homozygous" : "Compound heterozygous")
                        : "Heterozygous";
                    items.push({ name: "Insertion Anchor", value: `${slice.chr}:${nearby.pos.toLocaleString()} (${zygosity})` });
                    items.push({ name: "Insertion Allele 1", value: nearby.a1 || "(none)" });
                    items.push({ name: "Insertion Allele 2", value: nearby.a2 || "(none)" });
                    items.push({ name: "Insertion Code", value: nearby.seq });
                }
            } else if (slice.mode === "bins" && slice.bins?.length) {
                const bin = slice.bins.find((b) => pos0 >= b.start && pos0 < b.end);
                if (bin) {
                    items.push({ name: "Window", value: `${(bin.start + 1).toLocaleString()}–${bin.end.toLocaleString()}` });
                    items.push({ name: "Sampled Called / Unread", value: `${bin.called} / ${bin.uncalled}` });
                    if (bin.het > 0) items.push({ name: "Sampled Het Sites", value: String(bin.het) });
                    if (bin.del > 0) items.push({ name: "Sampled Deletions", value: String(bin.del) });
                    if (bin.ins > 0) items.push({ name: "Sampled Insertions", value: String(bin.ins) });
                }
            }
            return items;
        },
    };

    return track;
}
