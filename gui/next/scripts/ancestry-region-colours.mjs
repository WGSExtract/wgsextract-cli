// Regenerates the Ancestral Roots regional palette: one colour per region of
// the regions reference panel, for the light and the dark theme.
//
//   node scripts/ancestry-region-colours.mjs            # rewrite both files
//   node scripts/ancestry-region-colours.mjs --report    # print the checks only
//   node scripts/ancestry-region-colours.mjs --panel <path to regions.py>
//
// The region names, their gnomAD genetic region (the continent bucket) and
// their order all come from the panel builder's own table,
// scripts/ancestry_reference/regions.py, so no name is retyped here and the
// GUI cannot drift from the panel.
//
// Why the colours look as they do
// -------------------------------
// Fifty-eight mutually distinguishable colours do not exist: the usable volume
// of OKLab (lightness a chart fill can carry, chroma above the point where a
// hue reads as grey, inside sRGB) holds about fifty-eight points no closer than
// dE 8 only under perfect packing and no other constraint. So the palette does
// not try. It spends its separation where a reader needs it:
//
//   * Each continent bucket keeps a narrow hue arc centred on the hue its K=7
//     component already uses, so the seven families stay far apart and a
//     regional bar reads as "mostly African, some European" at a glance, in the
//     same colours as the K=7 and K=12 views.
//   * Inside a family, regions sit on a lattice of hue columns across that arc
//     and lightness rows down a shared band, walked in panel order (which is
//     roughly geographic). Neighbouring regions therefore take neighbouring
//     shades and a mixture of neighbours reads as a gradient.
//
// That leaves the closest pair inside a family at about dE 5 and every
// cross-family pair much further apart. dE 5 is below the dE 8 a categorical
// palette wants, which is why the regional view never asks colour to carry
// identity on its own: the proportions table pairs every swatch with its
// region's name, the bar itself is aria-hidden, and the person summary labels
// the shares it draws.
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const repo = join(here, "..", "..", "..");
const PANEL = join(repo, "scripts", "ancestry_reference", "regions.py");
const TOKENS = join(here, "..", "src", "styles", "v2-tokens.css");
const COLOURS = join(here, "..", "src", "guided", "ancestry-colours.ts");

// The hue each bucket's K=7 component already uses, in OKLCH degrees, and the
// order they fall in around the hue circle.
const ANCHOR = { AFR: 357.4, AMR: 40.6, MID: 75.1, OCE: 142.5, CSA: 162.1, EUR: 255.5, EAS: 283.4 };
const ORDER = ["AFR", "AMR", "MID", "OCE", "CSA", "EUR", "EAS"];
const ARC_MAX = 56; // degrees a family may span, so its hue stays its own
const GUARD = 20; // degrees of empty hue between neighbouring families
const CHROMA = 0.15; // the chroma a fill aims for
const CHROMA_FLOOR = 0.1; // below this a hue reads as grey
// Lightness bands, chosen per theme against that theme's chart surface.
const BAND = { light: [0.38, 0.7], dark: [0.46, 0.82] };
const SURFACE = { light: ["#ffffff", "#efede7"], dark: ["#121a30", "#19233f"] };

/* ---------------------------------------------------------------- colour ---- */

const s2lin = (c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
const lin2s = (c) => {
  const v = Math.min(1, Math.max(0, c));
  return v <= 0.0031308 ? 12.92 * v : 1.055 * v ** (1 / 2.4) - 0.055;
};
const hexToLin = (h) => [0, 2, 4].map((i) => s2lin(parseInt(h.replace("#", "").slice(i, i + 2), 16) / 255));

function oklabFromLin([r, g, b]) {
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  return [
    0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s,
    1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s,
    0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s,
  ];
}

function linFromOklab([L, A, B]) {
  const l = (L + 0.3963377774 * A + 0.2158037573 * B) ** 3;
  const m = (L - 0.1055613458 * A - 0.0638541728 * B) ** 3;
  const s = (L - 0.0894841775 * A - 1.291485548 * B) ** 3;
  return [
    4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
    -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s,
  ];
}

const labFromLch = (L, C, H) => [L, C * Math.cos((H * Math.PI) / 180), C * Math.sin((H * Math.PI) / 180)];
const inGamut = (lab) => linFromOklab(lab).every((c) => c >= -0.0005 && c <= 1.0005);
const hexFromLab = (lab) =>
  "#" +
  linFromOklab(lab)
    .map((c) =>
      Math.round(255 * lin2s(c))
        .toString(16)
        .padStart(2, "0")
    )
    .join("");
const deltaE = (a, b) => 100 * Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);

/** The most chroma this lightness and hue can hold inside sRGB. */
function fitChroma(L, H) {
  if (inGamut(labFromLch(L, CHROMA, H))) return CHROMA;
  let lo = 0;
  let hi = CHROMA;
  for (let i = 0; i < 30; i++) {
    const mid = (lo + hi) / 2;
    if (inGamut(labFromLch(L, mid, H))) lo = mid;
    else hi = mid;
  }
  return lo;
}

const luminance = (hex) => {
  const [r, g, b] = hexToLin(hex);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};

function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

// Machado, Oliveira and Fernandes (2009) at severity 1.0, the simulation the
// dE thresholds for colour-vision deficiency are calibrated against.
const CVD = {
  protanopia: [0.152286, 1.052583, -0.204868, 0.114503, 0.786281, 0.099216, -0.003882, -0.048116, 1.051998],
  deuteranopia: [0.367322, 0.860646, -0.227968, 0.280085, 0.672501, 0.047413, -0.01182, 0.04294, 0.968881],
};

function simulate(hex, kind) {
  const m = CVD[kind];
  const [r, g, b] = hexToLin(hex);
  const out = [m[0] * r + m[1] * g + m[2] * b, m[3] * r + m[4] * g + m[5] * b, m[6] * r + m[7] * g + m[8] * b].map(
    (c) => Math.min(1, Math.max(0, c))
  );
  return oklabFromLin(out);
}

/* ----------------------------------------------------------------- panel ---- */

/**
 * The regions of the panel builder's table, in display order: every row of
 * REGIONS (the v1 panel) followed by every row of NEW_REGIONS (what v2 adds),
 * which is the order the builder writes them to the .npz in.
 */
export function readPanel(path = PANEL) {
  const src = readFileSync(path, "utf8");
  const table = (name) => {
    const head = `${name}: tuple[tuple[str, str, tuple[str, ...]], ...] = (`;
    const start = src.indexOf(head);
    if (start < 0) return null;
    const end = src.indexOf("\n)  # fmt: skip", start);
    if (end < 0) throw new Error(`${name} in ${path} is not closed by ")  # fmt: skip"`);
    return [...src.slice(start + head.length, end).matchAll(/\(\s*"([^"]+)",\s*"([A-Z]{3})",/g)].map((m) => [
      m[1],
      m[2],
    ]);
  };
  const rows = table("REGIONS");
  if (!rows) throw new Error(`no REGIONS table in ${path}`);
  const all = [...rows, ...(table("NEW_REGIONS") ?? [])];
  return all.map(([name, bucket]) => {
    if (!ORDER.includes(bucket)) throw new Error(`${name}: unknown genetic region ${bucket}`);
    // The same slug the CLI builds its metric keys from (admixture.py's _slug).
    return {
      name,
      bucket,
      slug: name
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "_")
        .replace(/^_+|_+$/g, ""),
    };
  });
}

/* --------------------------------------------------------------- palette ---- */

/**
 * Each family's hue arc. The arcs tile the hue circle: the boundary between
 * two families sits halfway between their anchors, with GUARD degrees of empty
 * hue straddling it, and an arc reaches at most ARC_MAX/2 either side of its
 * own anchor so a family's hue stays recognisably its own. The arcs are
 * asymmetric on purpose — European and East Asian anchors are only 28 degrees
 * apart, so both families take their width from the roomy side instead.
 */
function arcs() {
  const arc = {};
  for (const [i, fam] of ORDER.entries()) {
    const before = ORDER[(i + ORDER.length - 1) % ORDER.length];
    const after = ORDER[(i + 1) % ORDER.length];
    const gapBefore = (((ANCHOR[fam] - ANCHOR[before]) % 360) + 360) % 360;
    const gapAfter = (((ANCHOR[after] - ANCHOR[fam]) % 360) + 360) % 360;
    const left = Math.min(ARC_MAX / 2, gapBefore / 2 - GUARD / 2);
    const right = Math.min(ARC_MAX / 2, gapAfter / 2 - GUARD / 2);
    arc[fam] = [ANCHOR[fam] - left, ANCHOR[fam] + right];
  }
  return arc;
}

/**
 * The part of the theme's lightness band every hue in `arc` can use while
 * still holding the chroma floor. A dark teal or a pale amber leaves sRGB
 * before it leaves the band, so each family gets the range its own hues can
 * actually carry rather than being nudged off its lattice later.
 */
function bandFor(arc, band) {
  const hues = [];
  for (let t = 0; t <= 1.0001; t += 0.05) hues.push(arc[0] + t * (arc[1] - arc[0]));
  const holds = (L) => hues.every((H) => fitChroma(L, H) >= CHROMA_FLOOR);
  let lo = null;
  let hi = null;
  for (let L = band[0]; L <= band[1] + 1e-9; L = Number((L + 0.005).toFixed(3))) {
    if (!holds(L)) continue;
    if (lo === null) lo = L;
    hi = L;
  }
  if (lo === null || hi - lo < 0.04) {
    // A hue family this narrow in lightness would collapse: widen it past the
    // theme band rather than stack regions on the same colour.
    const mid = (band[0] + band[1]) / 2;
    for (let span = 0.02; span <= 0.4; span += 0.01) {
      if (holds(mid - span) && holds(mid + span)) [lo, hi] = [mid - span, mid + span];
      else break;
    }
  }
  return [lo, hi];
}

/**
 * How many lightness rows a family of `n` regions should use across an arc
 * `width` degrees wide: whichever count leaves the tighter of the two lattice
 * spacings (down the rows, across the columns) as wide as possible.
 */
function rowsFor(n, width, band) {
  const acrossArc = ((width * Math.PI) / 180) * CHROMA * 100;
  let best = { rows: 1, spacing: -1 };
  for (let rows = 1; rows <= n; rows++) {
    const cols = Math.ceil(n / rows);
    const downRows = rows > 1 ? ((band[1] - band[0]) * 100) / (rows - 1) : Infinity;
    const acrossCols = cols > 1 ? acrossArc / (cols - 1) : Infinity;
    const spacing = Math.min(downRows, acrossCols);
    if (spacing > best.spacing) best = { rows, spacing };
  }
  return best.rows;
}

export function palette(regions, theme) {
  const band = BAND[theme];
  const arc = arcs();
  const counts = {};
  for (const r of regions) counts[r.bucket] = (counts[r.bucket] || 0) + 1;
  const out = [];
  const seen = {};
  for (const [fi, fam] of ORDER.entries()) {
    const n = counts[fam] ?? 0;
    if (!n) continue;
    const [h0, h1] = arc[fam];
    const usable = bandFor(arc[fam], band);
    const rows = rowsFor(n, h1 - h0, usable);
    const cols = Math.ceil(n / rows);
    for (const region of regions.filter((r) => r.bucket === fam)) {
      const i = (seen[fam] = (seen[fam] ?? -1) + 1);
      const col = Math.floor(i / rows);
      const row = i % rows;
      const H = (((cols > 1 ? h0 + (col / (cols - 1)) * (h1 - h0) : (h0 + h1) / 2) % 360) + 360) % 360;
      // Alternate families shift their lightness rows by half a step, so the
      // two sides of a hue boundary do not land on the same lightnesses.
      const shift = ((fi % 2) * 0.5) / rows;
      const step = rows > 1 ? (row / (rows - 1)) * (1 - 2 * shift) + shift : 0.5;
      const L = usable[0] + step * (usable[1] - usable[0]);
      out.push({ ...region, L, C: fitChroma(L, H), H });
    }
  }
  // Hue advances down each family's panel order, so geographic neighbours are
  // neighbours in hue whichever lattice cell they landed in.
  for (const fam of ORDER) {
    const inFamily = out.filter((x) => x.bucket === fam);
    const hues = inFamily.map((x) => x.H).sort((a, b) => a - b);
    inFamily.forEach((x, i) => (x.H = hues[i]));
  }
  // Keep the panel's order, not the family-by-family order built above.
  const bySlug = new Map(out.map((x) => [x.slug, x]));
  return regions.map((r) => {
    const x = bySlug.get(r.slug);
    return { ...x, hex: hexFromLab(labFromLch(x.L, x.C, x.H)) };
  });
}

/* ----------------------------------------------------------------- checks ---- */

export function checks(pal, theme) {
  const labs = pal.map((x) => labFromLch(x.L, x.C, x.H));
  const worst = (pick, simulateAs) => {
    let dE = Infinity;
    let pair = null;
    for (let i = 0; i < pal.length; i++) {
      for (let j = i + 1; j < pal.length; j++) {
        if (!pick(pal[i], pal[j], i, j)) continue;
        const [a, b] = simulateAs
          ? [simulate(pal[i].hex, simulateAs), simulate(pal[j].hex, simulateAs)]
          : [labs[i], labs[j]];
        const d = deltaE(a, b);
        if (d < dE) {
          dE = d;
          pair = [pal[i].slug, pal[j].slug];
        }
      }
    }
    return { dE, pair };
  };
  const sameFamily = (a, b) => a.bucket === b.bucket;
  const crossFamily = (a, b) => a.bucket !== b.bucket;
  const neighbours = (a, b, i, j) => j === i + 1 && a.bucket === b.bucket;
  const [surface, surface2] = SURFACE[theme];
  return {
    theme,
    regions: pal.length,
    distinct: new Set(pal.map((x) => x.hex)).size,
    band: [Math.min(...pal.map((x) => x.L)), Math.max(...pal.map((x) => x.L))],
    chroma: Math.min(...pal.map((x) => x.C)),
    contrast: Math.min(...pal.map((x) => contrast(x.hex, surface))),
    contrast2: Math.min(...pal.map((x) => contrast(x.hex, surface2))),
    neighbours: worst(neighbours),
    withinFamily: worst(sameFamily),
    crossFamily: worst(crossFamily),
    allPairs: worst(() => true),
    protanopia: worst(() => true, "protanopia"),
    deuteranopia: worst(() => true, "deuteranopia"),
    protanopiaNeighbours: worst(neighbours, "protanopia"),
    deuteranopiaNeighbours: worst(neighbours, "deuteranopia"),
  };
}

function report(all) {
  for (const c of all) {
    console.log(
      `${c.theme}: ${c.regions} regions, ${c.distinct} distinct colours\n` +
        `  lightness ${c.band[0].toFixed(2)}..${c.band[1].toFixed(2)}  chroma >= ${c.chroma.toFixed(3)}  ` +
        `contrast >= ${c.contrast.toFixed(2)}:1 / ${c.contrast2.toFixed(2)}:1 on the two chart surfaces\n` +
        `  dE: panel neighbours >= ${c.neighbours.dE.toFixed(1)} (${c.neighbours.pair.join(" / ")})\n` +
        `      within a family >= ${c.withinFamily.dE.toFixed(1)} (${c.withinFamily.pair.join(" / ")})\n` +
        `      across families >= ${c.crossFamily.dE.toFixed(1)} (${c.crossFamily.pair.join(" / ")})\n` +
        `      all pairs       >= ${c.allPairs.dE.toFixed(1)} (${c.allPairs.pair.join(" / ")})\n` +
        `      protanopia      >= ${c.protanopia.dE.toFixed(1)} all pairs, ` +
        `${c.protanopiaNeighbours.dE.toFixed(1)} panel neighbours\n` +
        `      deuteranopia    >= ${c.deuteranopia.dE.toFixed(1)} all pairs, ` +
        `${c.deuteranopiaNeighbours.dE.toFixed(1)} panel neighbours`
    );
  }
}

/* ---------------------------------------------------------------- writing ---- */

const BEGIN = "  /* Ancestral Roots regions: generated, see scripts/ancestry-region-colours.mjs */";
const END = "  /* end Ancestral Roots regions */";

function spliceTokens(css, theme, pal) {
  const block = css.match(new RegExp(`\\[data-theme="${theme}"\\]\\s*\\{[\\s\\S]*?\\n\\}`));
  if (!block) throw new Error(`no [data-theme="${theme}"] block in v2-tokens.css`);
  const lines = [BEGIN, ...pal.map((x) => `  --v2-ar-${x.slug.replace(/_/g, "-")}: ${x.hex};`), END].join("\n");
  const existing = new RegExp(`${escape(BEGIN)}[\\s\\S]*?${escape(END)}`);
  const replaced = existing.test(block[0])
    ? block[0].replace(existing, lines)
    : block[0].replace(/\n\}$/, `\n\n${lines}\n}`);
  return css.replace(block[0], replaced);
}

const escape = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

const TS_BEGIN = "// --- generated by scripts/ancestry-region-colours.mjs; do not edit by hand ---";
const TS_END = "// --- end generated ---";

function tsBlock(pal) {
  const entries = pal
    .map((x) => `  ["ancestry_regions_${x.slug}", "var(--v2-ar-${x.slug.replace(/_/g, "-")})"],`)
    .join("\n");
  return `${TS_BEGIN}
const regional = new Map<string, string>([
${entries}
]);
${TS_END}`;
}

function main() {
  const args = process.argv.slice(2);
  const panel = args.includes("--panel") ? args[args.indexOf("--panel") + 1] : PANEL;
  if (!panel || panel.startsWith("--")) throw new Error("--panel requires a path");
  const regions = readPanel(panel);
  const pals = { light: palette(regions, "light"), dark: palette(regions, "dark") };
  report([checks(pals.light, "light"), checks(pals.dark, "dark")]);
  if (args.includes("--report")) return;

  // The palette shipped here covers the regions panel of issue #2355. A
  // checkout whose builder still holds only the v1 table would otherwise
  // quietly drop the regions it does not know about.
  const current = [...readFileSync(COLOURS, "utf8").matchAll(/"ancestry_regions_[a-z0-9_]+"/g)].length;
  if (regions.length < current && !args.includes("--force")) {
    throw new Error(
      `${panel} lists ${regions.length} regions but the palette already covers ${current}. ` +
        "Regenerate against a panel that has the whole table, or pass --force to shrink it."
    );
  }

  let css = readFileSync(TOKENS, "utf8");
  for (const theme of ["light", "dark"]) css = spliceTokens(css, theme, pals[theme]);

  const ts = readFileSync(COLOURS, "utf8");
  const block = new RegExp(`${escape(TS_BEGIN)}[\\s\\S]*?${escape(TS_END)}`);
  if (!block.test(ts)) throw new Error("no generated block in ancestry-colours.ts");
  const colours = ts.replace(block, tsBlock(pals.light));
  writeFileSync(TOKENS, css);
  writeFileSync(COLOURS, colours);
  console.log(`\nwrote ${pals.light.length} regions to v2-tokens.css and ancestry-colours.ts`);
}

if (process.argv[1] && process.argv[1].endsWith("ancestry-region-colours.mjs")) main();
