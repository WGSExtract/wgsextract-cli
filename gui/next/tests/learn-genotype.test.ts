import assert from "node:assert/strict";
import test from "node:test";
import { deriveAlleleGenotype, deriveGenotypeSupport, formatGenotypeSupport } from "../src/routes/learn/genotype.ts";
import { activeLocale, setLocale } from "../src/locale.ts";

for (const [locale, singular, several] of [
  ["en", "A: 1 read; G: 5 reads; total: 6.", "A: 5 reads; G: 1 read; total: 6."],
  ["de", "A: 1 Read; G: 5 Reads; insgesamt: 6.", "A: 5 Reads; G: 1 Read; insgesamt: 6."],
  ["fr", "A : 1 lecture ; G : 5 lectures ; total : 6.", "A : 5 lectures ; G : 1 lecture ; total : 6."],
  ["pt-BR", "A: 1 leitura; G: 5 leituras; total: 6.", "A: 5 leituras; G: 1 leitura; total: 6."],
] as const) {
  test(`#2780: ${locale} genotype support pluralizes each allele's read count`, (t) => {
    const previous = activeLocale();
    t.after(() => setLocale(previous));
    setLocale(locale);
    assert.equal(formatGenotypeSupport(1, 5), singular);
    assert.equal(formatGenotypeSupport(5, 1), several);
  });
}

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

for (const [firstCopy, secondCopy, genotype] of [
  ["A", "A", "0/0"],
  ["A", "G", "0/1"],
  ["G", "A", "0/1"],
  ["G", "G", "1/1"],
] as const) {
  test(`allele genotype: ${firstCopy} and ${secondCopy} on two copies give ${genotype}`, () => {
    const result = deriveAlleleGenotype(firstCopy, secondCopy);
    assert.equal(result.genotype, genotype);
    assert.match(result.explanationKey, /^next\.ui\.learn\.alleles\./);
  });
}
