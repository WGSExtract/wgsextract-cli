import { message, plural } from "../../locale.ts";

export function formatGenotypeSupport(referenceReads: number, alternateReads: number) {
  const readCount = (count: number) =>
    plural({ one: "next.ui.learn.genotype.read-count.one", other: "next.ui.learn.genotype.read-count.other" }, count);
  return message("next.ui.learn.genotype.support", {
    reference: readCount(referenceReads),
    alternate: readCount(alternateReads),
    total: referenceReads + alternateReads,
  });
}

export type IllustrativeGenotype = "./." | "0/0" | "0/1" | "1/1";

// Teaching thresholds only: real callers also weigh qualities and other evidence.
export function deriveGenotypeSupport(referenceReads: number, alternateReads: number) {
  const total = referenceReads + alternateReads;
  const alternateFraction = total === 0 ? 0 : alternateReads / total;
  const genotype: IllustrativeGenotype =
    total < 2 ? "./." : alternateFraction < 0.2 ? "0/0" : alternateFraction > 0.8 ? "1/1" : "0/1";
  const explanationKey = {
    "./.": "next.ui.learn.genotype.no-call",
    "0/0": "next.ui.learn.genotype.reference-call",
    "0/1": "next.ui.learn.genotype.mixed-call",
    "1/1": "next.ui.learn.genotype.alternate-call",
  }[genotype];
  return { total, alternateFraction, genotype, explanationKey };
}

export type IllustrativeAllele = "A" | "G";

const alleleIndex = { A: 0, G: 1 } as const satisfies Record<IllustrativeAllele, number>;

// GT lists allele indexes; unphased calls are written smallest first, so copy order is lost.
export function deriveAlleleGenotype(firstCopy: IllustrativeAllele, secondCopy: IllustrativeAllele) {
  const [low, high] = [alleleIndex[firstCopy], alleleIndex[secondCopy]].sort((left, right) => left - right);
  const genotype = `${low}/${high}` as Exclude<IllustrativeGenotype, "./.">;
  const explanationKey = {
    "0/0": "next.ui.learn.alleles.homozygous-reference",
    "0/1": "next.ui.learn.alleles.heterozygous",
    "1/1": "next.ui.learn.alleles.homozygous-alternate",
  }[genotype];
  return { genotype, explanationKey };
}
