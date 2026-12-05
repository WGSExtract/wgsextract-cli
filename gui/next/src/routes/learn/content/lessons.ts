import type glossary from "./glossary.json";

type IntroPart = string | readonly [term: keyof typeof glossary, label: string];

// Lesson metadata from the approved v2 Learn pages.
export const lessons = [
  {
    id: "dna",
    title: "next.learn.lesson.dna.title",
    summary: "next.learn.lesson.dna.summary",
    duration: 3,
    intro: ["next.learn.lesson.dna.intro1"],
  },
  {
    id: "sequencing",
    title: "next.learn.lesson.sequencing.title",
    summary: "next.learn.lesson.sequencing.summary",
    duration: 4,
    intro: [
      "next.learn.lesson.sequencing.intro1",
      ["chromosome", "next.learn.lesson.sequencing.intro2"],
      "next.learn.lesson.sequencing.intro3",
    ],
  },
  {
    id: "files",
    title: "next.learn.lesson.files.title",
    summary: "next.learn.lesson.files.summary",
    duration: 4,
    intro: [
      "next.learn.lesson.files.intro1",
      ["reads", "next.learn.lesson.files.intro2"],
      "next.learn.lesson.files.intro3",
      ["variant", "next.learn.lesson.files.intro4"],
      "next.learn.lesson.files.intro5",
    ],
  },
  {
    id: "variants",
    title: "next.learn.lesson.variants.title",
    summary: "next.learn.lesson.variants.summary",
    duration: 4,
    intro: [
      "next.learn.lesson.variants.intro1",
      ["vcf", "next.learn.lesson.variants.intro2"],
      "next.learn.lesson.variants.intro3",
      ["dna", "next.learn.lesson.variants.intro4"],
      "next.learn.lesson.variants.intro5",
    ],
  },
  {
    id: "reference",
    title: "next.learn.lesson.reference.title",
    summary: "next.learn.lesson.reference.summary",
    duration: 3,
    intro: [
      "next.learn.lesson.reference.intro1",
      ["bam", "next.learn.lesson.reference.intro2"],
      "next.learn.lesson.reference.intro3",
      ["cram", "next.learn.lesson.reference.intro4"],
      "next.learn.lesson.reference.intro5",
      ["gene", "next.learn.lesson.reference.intro6"],
      "next.learn.lesson.reference.intro7",
    ],
  },
  {
    id: "health",
    title: "next.learn.lesson.health.title",
    summary: "next.learn.lesson.health.summary",
    duration: 4,
    intro: [
      "next.learn.lesson.health.intro1",
      ["variant", "next.learn.lesson.health.intro2"],
      "next.learn.lesson.health.intro3",
      ["gene", "next.learn.lesson.health.intro4"],
      "next.learn.lesson.health.intro5",
    ],
  },
  {
    id: "ancestry",
    title: "next.learn.lesson.ancestry.title",
    summary: "next.learn.lesson.ancestry.summary",
    duration: 3,
    intro: [
      ["haplogroup", "next.learn.lesson.ancestry.intro1"],
      "next.learn.lesson.ancestry.intro2",
      ["relatedness", "next.learn.lesson.ancestry.intro3"],
      "next.learn.lesson.ancestry.intro4",
      ["dna", "next.learn.lesson.ancestry.intro5"],
      "next.learn.lesson.ancestry.intro6",
    ],
  },
  {
    id: "privacy",
    title: "next.learn.lesson.privacy.title",
    summary: "next.learn.lesson.privacy.summary",
    duration: 2,
    intro: [
      "next.learn.lesson.privacy.intro1",
      ["genome", "next.learn.lesson.privacy.intro2"],
      "next.learn.lesson.privacy.intro3",
      ["dna", "next.learn.lesson.privacy.intro4"],
      "next.learn.lesson.privacy.intro5",
    ],
  },
] satisfies { id: string; title: string; summary: string; duration: number; intro: readonly IntroPart[] }[];
