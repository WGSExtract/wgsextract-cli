import assert from "node:assert/strict";
import test from "node:test";
import {
  encodeHaplogroup,
  lineageExternalLinks,
  lineageKindForOp,
  lineageLinkUrl,
  normalizeHaplogroup,
  resultLineageLinks,
  resultLinkHaplogroup,
} from "../../app/shared/lineage-links.ts";

test("#2171/#2679: builds YFull, HRAS, and FTDNA URLs from lineage ops and metrics", () => {
  assert.equal(lineageKindForOp("lineage/y"), "y");
  assert.equal(lineageKindForOp("lineage/mt"), "mt");
  assert.equal(lineageKindForOp("ancestry/admixture"), undefined);
  assert.equal(lineageKindForOp("toString"), undefined);
  assert.equal(lineageKindForOp(undefined), undefined);

  assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: "J-ZS241" }), [
    { id: "yfull", href: "https://www.yfull.com/tree/J-ZS241/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=J-ZS241" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/J-ZS241/tree" },
  ]);

  // Y results prefer the normalized terminal branch marker (haplogroup_marker),
  // falling back to metrics.haplogroup when unavailable; mtDNA stays unchanged.
  assert.equal(resultLinkHaplogroup("lineage/y", { haplogroup: "R1b1", haplogroup_marker: " M-leaf " }), "M-leaf");
  assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: "R1b1", haplogroup_marker: " M-leaf " }), [
    { id: "yfull", href: "https://www.yfull.com/tree/M-leaf/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=M-leaf" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/M-leaf/tree" },
  ]);
  for (const invalidMarker of [undefined, null, "", "   ", "NA", "Unknown", "-", "M-leaf\n", 123]) {
    assert.equal(resultLinkHaplogroup("lineage/y", { haplogroup: "R1b1", haplogroup_marker: invalidMarker }), "R1b1");
    assert.deepEqual(resultLineageLinks("lineage/y", { haplogroup: "R1b1", haplogroup_marker: invalidMarker }), [
      { id: "yfull", href: "https://www.yfull.com/tree/R1b1/" },
      { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=R1b1" },
      { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/R1b1/tree" },
    ]);
  }
  assert.equal(resultLinkHaplogroup("lineage/mt", { haplogroup: " K1a1b1a ", haplogroup_marker: "M-leaf" }), "K1a1b1a");
  assert.deepEqual(resultLineageLinks("lineage/mt", { haplogroup: " K1a1b1a ", haplogroup_marker: "M-leaf" }), [
    { id: "yfull", href: "https://www.yfull.com/mtree/K1a1b1a/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=K1a1b1a" },
    { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/K1a1b1a/tree" },
  ]);

  // Real single-letter macro-haplogroups remain valid.
  assert.deepEqual(lineageExternalLinks("y", "N"), [
    { id: "yfull", href: "https://www.yfull.com/tree/N/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=N" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/N/tree" },
  ]);

  // TheYtree Y-DNA links resolve canonical clade node names (stripping *(x...))
  // and mtDNA links resolve /en/mtintro/<haplogroup>.
  assert.equal(
    resultLinkHaplogroup(
      "lineage/y",
      { haplogroup: "O-M122*(xO-F36)", haplogroup_marker: "M122" },
      { tree: { id: "theytree" } }
    ),
    "O-M122"
  );
  assert.deepEqual(
    resultLineageLinks(
      "lineage/y",
      { haplogroup: "O-M122*(xO-F36)", haplogroup_marker: "M122" },
      { tree: { id: "theytree" } }
    ),
    [{ id: "theytree", href: "https://www.theytree.com/tree/O-M122" }]
  );
  assert.deepEqual(
    resultLineageLinks(
      "lineage/y",
      { haplogroup: "R-M269", haplogroup_marker: "M269" },
      {
        tree: { id: "yfull" },
        tree_calls: [
          { id: "yfull", haplogroup: "R-M269", haplogroup_marker: "M269" },
          { id: "theytree", haplogroup: "R-M269*(xR-L23)" },
        ],
      }
    ),
    [
      { id: "yfull", href: "https://www.yfull.com/tree/M269/" },
      { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=M269" },
      { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/M269/tree" },
      { id: "theytree", href: "https://www.theytree.com/tree/R-M269" },
    ]
  );
  assert.deepEqual(resultLineageLinks("lineage/mt", { haplogroup: "H1a+152" }, { tree: { id: "theytree-rcrs" } }), [
    { id: "theytree", href: "https://www.theytree.com/en/mtintro/H1a%2B152" },
  ]);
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
    { id: "yfull", href: "https://www.yfull.com/mtree/H1a%2B152/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152" },
    { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/H1a%2B152/tree" },
  ]);

  assert.deepEqual(resultLineageLinks("lineage/mt", { haplogroup: "L3b'f" }), [
    { id: "yfull", href: "https://www.yfull.com/mtree/L3b%27f/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=mt&hg=L3b%27f" },
    { id: "ftdna", href: "https://discover.familytreedna.com/mtdna/L3b%27f/tree" },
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
    { id: "yfull", href: "https://www.yfull.com/tree/R-%F0%9F%98%80/" },
    { id: "hras", href: "https://hras.yseq.net/?dna_type=y&hg=R-%F0%9F%98%80" },
    { id: "ftdna", href: "https://discover.familytreedna.com/y-dna/R-%F0%9F%98%80/tree" },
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
    "https://discover.familytreedna.com/y-dna/J-ZS241/tree",
    "https://discover.familytreedna.com/mtdna/K1a1b1a/tree",
    "https://discover.familytreedna.com/mtdna/H1a%2B152/tree",
    "https://discover.familytreedna.com/mtdna/L3b%27f/tree",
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
