export type SequenceChangeId = "snv" | "insertion" | "deletion";

// One aligned column: a base, or a gap ("-") where the other row has a base.
type AlignedBase = { key: string; base: string; changed: boolean };

type SequenceChange = {
  id: SequenceChangeId;
  labelKey: string;
  descriptionKey: string;
  reference: readonly AlignedBase[];
  changed: readonly AlignedBase[];
  vcf: { position: number; reference: string; alternate: string };
};

const base = (key: string, letter: string, changed = false): AlignedBase => ({ key, base: letter, changed });

// Invented three-base example starting at position 1; VCF keeps the base before an indel as an anchor.
export const sequenceChanges = {
  snv: {
    id: "snv",
    labelKey: "next.ui.learn.sequence-change.snv-label",
    descriptionKey: "next.ui.learn.sequence-change.snv-description",
    reference: [base("a", "A"), base("c", "C", true), base("t", "T")],
    changed: [base("a", "A"), base("g", "G", true), base("t", "T")],
    vcf: { position: 2, reference: "C", alternate: "G" },
  },
  insertion: {
    id: "insertion",
    labelKey: "next.ui.learn.sequence-change.insertion-label",
    descriptionKey: "next.ui.learn.sequence-change.insertion-description",
    reference: [base("a", "A"), base("c", "C"), base("gap", "-", true), base("t", "T")],
    changed: [base("a", "A"), base("c", "C"), base("g", "G", true), base("t", "T")],
    vcf: { position: 2, reference: "C", alternate: "CG" },
  },
  deletion: {
    id: "deletion",
    labelKey: "next.ui.learn.sequence-change.deletion-label",
    descriptionKey: "next.ui.learn.sequence-change.deletion-description",
    reference: [base("a", "A"), base("c", "C", true), base("t", "T")],
    changed: [base("a", "A"), base("gap", "-", true), base("t", "T")],
    vcf: { position: 1, reference: "AC", alternate: "A" },
  },
} as const satisfies Record<SequenceChangeId, SequenceChange>;

export function ungapped(row: readonly AlignedBase[]) {
  return row
    .map((column) => column.base)
    .filter((letter) => letter !== "-")
    .join("");
}

// Applies a VCF record to the reference, to check that the record and the alignment agree.
export function applyVcfRecord(reference: string, vcf: SequenceChange["vcf"]) {
  const start = vcf.position - 1;
  if (reference.slice(start, start + vcf.reference.length) !== vcf.reference) {
    throw new Error(`REF ${vcf.reference} does not match the reference at position ${vcf.position}`);
  }
  return reference.slice(0, start) + vcf.alternate + reference.slice(start + vcf.reference.length);
}
