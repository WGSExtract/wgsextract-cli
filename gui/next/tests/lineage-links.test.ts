import assert from "node:assert/strict";
import test from "node:test";
import { recipeErrors } from "../src/tools/recipes.ts";
import { readFileSync } from "node:fs";
import {
  encodeHaplogroup,
  lineageExternalLinks,
  lineageKindForOp,
  lineageLinkUrl,
  normalizeHaplogroup,
  resultLineageLinks,
  resultLinkHaplogroup,
} from "../../app/shared/lineage-links.ts";

test("#2907: service marks are bundled as small PNGs with source and trademark notices", () => {
  const root = new URL("../src/icons/brands/", import.meta.url);
  const notices = readFileSync(new URL("README.md", root), "utf8");
  for (const name of ["yfull", "yseq", "ftdna"]) {
    const png = readFileSync(new URL(`${name}.png`, root));
    assert.ok(png.length < 2048, `${name} mark stays under 2 KB`);
    assert.equal(png.subarray(1, 4).toString(), "PNG");
    assert.equal(png.readUInt32BE(16), 16);
    assert.equal(png.readUInt32BE(20), 16);
    assert.ok(notices.includes(`\`${name}.png\``));
  }
  assert.ok(notices.includes("2026-12-21"));
  assert.match(notices, /App-drawn Y monogram/);
  assert.match(notices, /HTML 404 pages, not icons/);
  assert.doesNotMatch(notices, /YSEQ GmbH|Gene by Gene/);
  assert.equal((notices.match(/trademark of/g) ?? []).length, 3);
});

test("#2171/#2679: builds YFull, HRAS, and FTDNA URLs from lineage ops and metrics", () => {
  assert.equal(lineageKindForOp("lineage/y"), "y");
  assert.equal(lineageKindForOp("lineage/mt"), "mt");
  assert.equal(lineageKindForOp("ancestry/admixture"), undefined);
  assert.equal(lineageKindForOp("toString"), undefined);
  assert.equal(lineageKindForOp(undefined), undefined);

  assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: "J-ZS241" }), [
    { id: "yfull", href: "https://www.yfull.com/tree/J-ZS241/", haplogroup: "J-ZS241" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=J-ZS241", haplogroup: "J-ZS241" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/J-ZS241/classic", haplogroup: "J-ZS241" },
  ]);

  // Y results use canonical haplogroup for YFull/HRAS/ISOGG and prefer the terminal
  // branch marker (haplogroup_marker) only for FTDNA; mtDNA stays unchanged.
  assert.equal(resultLinkHaplogroup("lineage/y", { haplogroup: "R1b1", haplogroup_marker: " M-leaf " }), "R1b1");
  assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: "R1b1", haplogroup_marker: " M-leaf " }), [
    { id: "yfull", href: "https://www.yfull.com/tree/R1b1/", haplogroup: "R1b1" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=R1b1", haplogroup: "R1b1" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/M-leaf/classic", haplogroup: "M-leaf" },
  ]);
  for (const invalidMarker of [undefined, null, "", "   ", "NA", "Unknown", "-", "M-leaf\n", 123]) {
    assert.equal(resultLinkHaplogroup("lineage/y", { haplogroup: "R1b1", haplogroup_marker: invalidMarker }), "R1b1");
    assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: "R1b1", haplogroup_marker: invalidMarker }), [
      { id: "yfull", href: "https://www.yfull.com/tree/R1b1/", haplogroup: "R1b1" },
      { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=R1b1", haplogroup: "R1b1" },
      { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/R1b1/classic", haplogroup: "R1b1" },
    ]);
  }
  assert.equal(resultLinkHaplogroup("lineage/mt", { haplogroup: " K1a1b1a ", haplogroup_marker: "M-leaf" }), "K1a1b1a");
  assert.deepEqual(resultLineageLinks("lineage/mt", { haplogroup: " K1a1b1a ", haplogroup_marker: "M-leaf" }), [
    { id: "phylotree", href: "https://www.phylotree.org/tree/U.htm", haplogroup: "K1a1b1a" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=K1a1b1a", haplogroup: "K1a1b1a" },
    { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/K1a1b1a/classic", haplogroup: "K1a1b1a" },
  ]);

  // Real single-letter macro-haplogroups remain valid.
  assert.deepEqual(lineageExternalLinks("y", "N"), [
    { id: "yfull", href: "https://www.yfull.com/tree/N/", haplogroup: "N" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=N", haplogroup: "N" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/N/classic", haplogroup: "N" },
  ]);

  // TheYtree Y-DNA links resolve canonical clade node names (stripping *(x...),
  // even when the untruncated excluded-child list exceeds 128 characters) and
  // mtDNA links resolve /en/mtintro/<haplogroup>.
  assert.equal(
    resultLinkHaplogroup(
      "lineage/y",
      { haplogroup: "O-M122*(xO-F36)", haplogroup_marker: "M122" },
      { tree: { id: "theytree" } }
    ),
    "O-M122"
  );
  const longExcluded = `O-M122*(x${Array.from({ length: 30 }, (_, i) => `O-F${100 + i}`).join(",")})`;
  assert.ok(longExcluded.length > 128);
  assert.equal(resultLinkHaplogroup("lineage/y", { haplogroup: longExcluded }, { tree: { id: "theytree" } }), "O-M122");
  assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: longExcluded }, { tree: { id: "theytree" } }), [
    { id: "theytree", href: "https://www.theytree.com/tree/O-M122", haplogroup: "O-M122" },
  ]);
  // Unsafe codepoints anywhere in the raw label still reject the link.
  assert.deepEqual(
    resultLineageLinks("lineage/y", { haplogroup: "O-M122*(xO-F36\n)" }, { tree: { id: "theytree" } }),
    []
  );
  assert.deepEqual(
    resultLineageLinks(
      "lineage/y",
      { haplogroup: "O-M122*(xO-F36)", haplogroup_marker: "M122" },
      { tree: { id: "theytree" } }
    ),
    [{ id: "theytree", href: "https://www.theytree.com/tree/O-M122", haplogroup: "O-M122" }]
  );
  // Primary TheYtree retains secondary tree_calls links with each call's own target
  // and splits semicolon-separated Yleaf marker lists like M269;PF6517;etc.
  assert.deepEqual(
    resultLineageLinks(
      "lineage/y",
      { haplogroup: "R-M343*(xR-L23)", haplogroup_marker: "M343" },
      {
        tree: { id: "theytree" },
        tree_calls: [
          { id: "theytree", haplogroup: "R-M343*(xR-L23)" },
          { id: "ftdna", haplogroup: "R-M269", haplogroup_marker: "M269;PF6517;etc." },
          { id: "isogg", haplogroup: "R-M269", haplogroup_marker: "M269" },
        ],
      }
    ),
    [
      { id: "theytree", href: "https://www.theytree.com/tree/R-M343", haplogroup: "R-M343" },
      { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/M269/classic", haplogroup: "M269" },
      { id: "isogg", href: "https://isogg.org/tree/ISOGG_HapgrpR.html", haplogroup: "R-M269" },
    ]
  );
  assert.deepEqual(
    resultLineageLinks(
      "lineage/y",
      { haplogroup: "R-M269", haplogroup_marker: "M269" },
      {
        tree: { id: "yfull" },
        tree_calls: [
          { id: "yfull", haplogroup: "R-M269", haplogroup_marker: "M269" },
          { id: "theytree", haplogroup: "R-M343*(xR-L23)" },
        ],
      }
    ),
    [
      { id: "yfull", href: "https://www.yfull.com/tree/R-M269/", haplogroup: "R-M269" },
      { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=R-M269", haplogroup: "R-M269" },
      { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/M269/classic", haplogroup: "M269" },
      { id: "theytree", href: "https://www.theytree.com/tree/R-M343", haplogroup: "R-M343" },
    ]
  );
  assert.deepEqual(resultLineageLinks("lineage/mt", { haplogroup: "H1a+152" }, { tree: { id: "theytree-rcrs" } }), [
    { id: "theytree", href: "https://www.theytree.com/en/mtintro/H1a%2B152", haplogroup: "H1a+152" },
  ]);
  assert.deepEqual(
    resultLineageLinks(
      "lineage/mt",
      { haplogroup: "H1a+152" },
      {
        tree: { id: "theytree-rcrs" },
        tree_calls: [
          { id: "theytree-rcrs", haplogroup: "H1a+152" },
          { id: "phylotree-rcrs", haplogroup: "H1a" },
          { id: "yfull-mtree-rcrs", haplogroup: "H1a1" },
          { id: "mitotree-rcrs", haplogroup: "H1a1" },
        ],
      }
    ),
    [
      { id: "theytree", href: "https://www.theytree.com/en/mtintro/H1a%2B152", haplogroup: "H1a+152" },
      { id: "phylotree", href: "https://www.phylotree.org/tree/R0.htm", haplogroup: "H1a" },
      { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=H1a", haplogroup: "H1a" },
      { id: "yfull", href: "https://www.yfull.com/mtree/H1a1/", haplogroup: "H1a1" },
      { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/H1a1/classic", haplogroup: "H1a1" },
    ]
  );
  // Switching from named tree checklist to mutually exclusive tree_file leaves tree=""
  // and must not raise "Choose at least one." for either lineage/y or lineage/mt.
  const treeAltSchema = {
    type: "object",
    "x-ui-input-alternatives": [[["tree"], ["tree_file"]]],
    properties: {
      tree: { type: "string" },
      tree_file: { type: "string", format: "path" },
    },
  };
  assert.deepEqual(
    recipeErrors("lineage/y", "y-haplogroup", treeAltSchema, { tree: "", tree_file: "/tmp/y.json" }),
    {}
  );
  assert.deepEqual(
    recipeErrors("lineage/mt", "mt-haplogroup", treeAltSchema, { tree: "", tree_file: "/tmp/mt.yaml" }),
    {}
  );
  assert.equal(recipeErrors("lineage/y", "y-haplogroup", treeAltSchema, { tree: "" }).tree, "Choose at least one.");
  assert.equal(recipeErrors("lineage/mt", "mt-haplogroup", treeAltSchema, { tree: "" }).tree, "Choose at least one.");
  assert.equal(lineageLinkUrl("https://www.theytree.com/tree/O-M122")?.href, "https://www.theytree.com/tree/O-M122");
  assert.equal(
    lineageLinkUrl("https://www.theytree.com/en/mtintro/H1a%2B152")?.href,
    "https://www.theytree.com/en/mtintro/H1a%2B152"
  );
});

test("#2171: URL-encodes haplogroup names with RFC 3986 percent-encoding", () => {
  assert.equal(encodeHaplogroup("H1a+152"), "H1a%2B152");
  assert.equal(encodeHaplogroup("L3b'f"), "L3b%27f");
  assert.equal(encodeHaplogroup("R-M269*(xR-L23)"), "R-M269%2A%28xR-L23%29");
  assert.equal(encodeHaplogroup("A B/C?d&e#f"), "A%20B%2FC%3Fd%26e%23f");

  assert.deepEqual(resultLineageLinks("lineage/mt", { haplogroup: "H1a+152" }), [
    { id: "phylotree", href: "https://www.phylotree.org/tree/R0.htm", haplogroup: "H1a+152" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152", haplogroup: "H1a+152" },
    { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/H1a%2B152/classic", haplogroup: "H1a+152" },
  ]);

  assert.deepEqual(resultLineageLinks("lineage/mt", { haplogroup: "L3b'f" }), [
    { id: "phylotree", href: "https://www.phylotree.org/tree/L3.htm", haplogroup: "L3b'f" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=L3b%27f", haplogroup: "L3b'f" },
    { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/L3b%27f/classic", haplogroup: "L3b'f" },
  ]);
});

test("#2171: returns no links for empty, unknown, unsafe, or non-lineage results", () => {
  const missingValues: unknown[] = [
    undefined,
    null,
    42,
    "",
    "   ",
    "NA",
    "na",
    "N/A",
    "Unknown",
    "unknown",
    "None",
    "unclassified",
    "undetermined",
    "-",
    ".",
    "..",
    "?",
    "J-ZS241\n",
    "J-ZS241\x00",
    "R-\ud800",
    "R-\ud800a",
    "R-\udc00",
    "\udc00\ud800",
    "\ud800\ud800\udc00",
    "A".repeat(129),
  ];
  for (const value of missingValues) {
    assert.equal(normalizeHaplogroup(value), undefined, `expected rejected: ${String(value)}`);
    assert.deepEqual(lineageExternalLinks("y", value), []);
    assert.deepEqual(lineageExternalLinks("mt", value), []);
    assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: value }), []);
  }
  assert.equal(resultLinkHaplogroup("lineage/y", { haplogroup: "R1b1", haplogroup_marker: "R-\ud800" }), "R1b1");
  assert.deepEqual(lineageExternalLinks("y", "R-\ud83d\ude00"), [
    { id: "yfull", href: "https://www.yfull.com/tree/R-%F0%9F%98%80/", haplogroup: "R-\ud83d\ude00" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=R-%F0%9F%98%80", haplogroup: "R-\ud83d\ude00" },
    {
      id: "ftdna",
      href: "https://discover.familytreedna.com/y-dna/R-%F0%9F%98%80/classic",
      haplogroup: "R-\ud83d\ude00",
    },
  ]);
  assert.deepEqual(resultLineageLinks("lineage/y", undefined), []);
  assert.deepEqual(resultLineageLinks("ancestry/admixture", { haplogroup: "J-ZS241" }), []);
});

test("#2171/#2679: server allowlist accepts only canonical YFull, HRAS, and FTDNA haplogroup URLs", () => {
  const valid = [
    "https://www.yfull.com/tree/J-ZS241/",
    "https://www.yfull.com/mtree/K1a1b1a/",
    "https://www.yfull.com/mtree/H1a%2B152/",
    "https://www.yfull.com/mtree/L3b%27f/",
    "https://hras.yseq.net/?dna_type=y&hg=J-ZS241",
    "https://hras.yseq.net/?dna_type=mt&hg=K1a1b1a",
    "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152",
    "https://hras.yseq.net/?dna_type=mt&hg=L3b%27f",
    "https://discover.familytreedna.com/y-dna/J-ZS241/classic",
    "https://discover.familytreedna.com/mtdna/K1a1b1a/classic",
    "https://discover.familytreedna.com/mtdna/H1a%2B152/classic",
    "https://discover.familytreedna.com/mtdna/L3b%27f/classic",
  ];
  for (const href of valid) {
    assert.equal(lineageLinkUrl(href)?.href, href);
  }

  const invalid: unknown[] = [
    undefined,
    "",
    "http://www.yfull.com/tree/J-ZS241/",
    "https://www.yfull.com/tree/J-ZS241",
    "https://www.yfull.com/tree/J-ZS241/?sample=private",
    "https://www.yfull.com/tree/J-ZS241/#frag",
    "https://www.yfull.com/tree/NA/",
    "https://www.yfull.com/tree/Unknown/",
    "https://www.yfull.com/tree/../other/",
    "https://www.yfull.com/other/J-ZS241/",
    "https://hras.yseq.net/?dna_type=y&hg=J-ZS241&sample=private",
    "https://hras.yseq.net/?dna_type=y&hg=J-ZS241#frag",
    "https://hras.yseq.net/?dna_type=other&hg=J-ZS241",
    "https://hras.yseq.net/?dna_type=y&hg=NA",
    "https://hras.yseq.net/?dna_type=y&hg=",
    "https://hras.yseq.net/extra?dna_type=y&hg=J-ZS241",
    "https://hras.yseq.net/?dna_type=mt&hg=L3b'f",
    "https://user:pass@www.yfull.com/tree/J-ZS241/",
    "https://example.org/?dna_type=y&hg=J-ZS241",
  ];
  for (const href of invalid) {
    assert.equal(lineageLinkUrl(href), undefined, `expected rejected: ${String(href)}`);
  }
});
