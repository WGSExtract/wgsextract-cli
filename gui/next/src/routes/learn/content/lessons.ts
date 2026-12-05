import type glossary from "./glossary.json";

type IntroPart = string | readonly [term: keyof typeof glossary, label: string];

// English lesson metadata from the approved v2 Learn pages.
export const lessons = [
  {
    id: "dna",
    title: "DNA & genomes",
    summary: "Four chemical bases, chromosomes, genes and why two genomes differ.",
    duration: "3 min",
    intro: [
      "Your cells carry a 3.1-billion-letter text inherited from your parents, and a genome file is a lab’s working readout of it.",
    ],
  },
  {
    id: "sequencing",
    title: "How sequencing works",
    summary: "Turning saliva or blood into hundreds of millions of overlapping reads.",
    duration: "4 min",
    intro: [
      "Sequencers cannot read a whole ",
      ["chromosome", "chromosome"],
      " in one piece, so labs read hundreds of millions of overlapping snippets instead.",
    ],
  },
  {
    id: "files",
    title: "Your file journey",
    summary: "From raw FASTQ reads to BAM, CRAM and VCF: file sizes and what to archive.",
    duration: "4 min",
    intro: [
      "How tens of gigabytes of ",
      ["reads", "raw reads"],
      " step down into a compact ",
      ["variant", "variant"],
      " table, and why keeping aligned reads lets you re-run callers later.",
    ],
  },
  {
    id: "variants",
    title: "Variants & confidence",
    summary: "Reading 0/1 genotypes and telling solid read support from an unread gap.",
    duration: "4 min",
    intro: [
      "How ",
      ["vcf", "VCF"],
      " files write down ",
      ["dna", "DNA"],
      " differences, why missing rows stay uncertain and how to check read support behind an eye-catching call.",
    ],
  },
  {
    id: "reference",
    title: "Reference genomes",
    summary: "GRCh37, GRCh38 and T2T-CHM13: why coordinates shift and why CRAM needs an exact match.",
    duration: "3 min",
    intro: [
      "Why Gordon’s 2009-era ",
      ["bam", "BAM"],
      " and Reginald’s newer ",
      ["cram", "CRAM"],
      " put the same ",
      ["gene", "gene"],
      " at different coordinates, and why exact reference files matter.",
    ],
  },
  {
    id: "health",
    title: "Interpreting health findings",
    summary: "ClinVar, gnomAD, drug-response genes and when to seek clinical testing.",
    duration: "4 min",
    intro: [
      "How software compares your ",
      ["variant", "variants"],
      " against clinical records, population frequencies, effect predictors and drug-response ",
      ["gene", "genes"],
      ".",
    ],
  },
  {
    id: "ancestry",
    title: "Ancestry & relatives",
    summary: "Paternal and maternal haplogroups, ancestry percentages and family matching.",
    duration: "3 min",
    intro: [
      ["haplogroup", "Haplogroups"],
      " trace two single lines of your family tree; autosomal models and ",
      ["relatedness", "kinship"],
      " compare ",
      ["dna", "DNA"],
      " shuffled across hundreds of ancestors.",
    ],
  },
  {
    id: "privacy",
    title: "Privacy & sharing",
    summary: "Local analysis, public reference downloads and sharing smaller slices.",
    duration: "2 min",
    intro: [
      "A ",
      ["genome", "genome"],
      " file uniquely identifies you, and because each parent and child shares half of that ",
      ["dna", "DNA"],
      " (deoxyribonucleic acid), choices about your file affect close relatives too.",
    ],
  },
] satisfies { id: string; title: string; summary: string; duration: string; intro: readonly IntroPart[] }[];
