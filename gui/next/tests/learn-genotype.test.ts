import assert from "node:assert/strict";
import test from "node:test";
import { deriveGenotypeSupport } from "../src/routes/learn/genotype.ts";

for (const [reference, alternate, genotype] of [
  [0, 0, "./."],
  [1, 0, "./."],
  [0, 1, "./."],
  [2, 0, "0/0"],
  [0, 2, "1/1"],
  [1, 1, "0/1"],
  [5, 5, "0/1"],
  [4, 1, "0/1"],
  [1, 4, "0/1"],
  [12, 1, "0/0"],
  [1, 12, "1/1"],
] as const) {
  test(`genotype support: ${reference} A and ${alternate} G reads give ${genotype}`, () => {
    const result = deriveGenotypeSupport(reference, alternate);
    assert.equal(result.genotype, genotype);
    assert.equal(result.total, reference + alternate);
    assert.equal(result.alternateFraction, reference + alternate === 0 ? 0 : alternate / (reference + alternate));
    assert.match(result.explanationKey, /^next\.ui\.learn\.genotype\./);
  });
}
