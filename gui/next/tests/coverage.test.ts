import assert from "node:assert/strict";
import test from "node:test";
import { chromosomeDepthScale, coverageState, formatDepth, measuredChromosomes } from "../src/coverage/model.ts";

test("coverage distinguishes unknown, zero and a small non-zero depth", () => {
  assert.equal(formatDepth(undefined), undefined);
  assert.equal(formatDepth(0), "0×");
  assert.equal(formatDepth(0.09), "<0.1×");
  assert.equal(formatDepth(0.004, true), "≈ <0.1×");
  assert.equal(coverageState(undefined), "Not measured");
  assert.equal(coverageState(0), "Measured");
  assert.equal(coverageState(0, true), "Sampled");
});

test("breadth alone never fills a chromosome depth bar; a measured zero still counts", () => {
  const rows = [
    { name: "chr1", breadth_pct: 0 },
    { name: "chr2", depth: 0 },
    { name: "chrX", depth: 15 },
  ];
  assert.deepEqual(measuredChromosomes(rows), rows.slice(1));
});

test("#2009: mitochondrial depth never sets the scale and extreme nuclear depths are marked as clipped", () => {
  const nuclear = [
    { name: "chr1", depth: 34 },
    { name: "chr2", depth: 30 },
    { name: "chrX", depth: 17 },
    { name: "chrY", depth: 0 },
    { name: "chr3", depth: 31 },
  ];
  const mitochondrial = ["M", "MT", "chrM", "chrMT"].map((name) => ({ name, depth: 2140 }));
  const autosomes = chromosomeDepthScale(nuclear);
  const withoutOutlier = chromosomeDepthScale([...nuclear, ...mitochondrial]);
  assert.deepEqual(withoutOutlier.nuclear, autosomes.nuclear);
  assert.deepEqual(withoutOutlier.mitochondrial, mitochondrial);
  const outliers = chromosomeDepthScale([...nuclear, ...mitochondrial, { name: "chrUn", depth: 800 }]);
  assert.deepEqual(
    outliers.nuclear.filter(({ clipped }) => clipped).map(({ name, fraction }) => [name, fraction]),
    [["chrUn", 1]]
  );
  const [first, , x, y] = outliers.nuclear;
  assert.ok(first && x && y);
  assert.ok(first.fraction >= 0.5);
  assert.equal(first.fraction, x.fraction * 2);
  assert.equal(y.fraction, 0);
});
