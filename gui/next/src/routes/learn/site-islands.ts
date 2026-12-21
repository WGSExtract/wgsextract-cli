// The interactive Learn components that the website hydrates in the browser (see site-client.ts).
import type { Component } from "svelte";
import CoverageBreadth from "./CoverageBreadth.svelte";
import Glossary from "./Glossary.svelte";
import GenotypeSupport from "./GenotypeSupport.svelte";

export type LearnIsland = {
  /** The component's source file in this folder; each island gets its own script built from it. */
  module: string;
  component: Component<Record<string, unknown>>;
  /** Catalogue keys the component can show after an interaction, inlined into the page for the browser. */
  keyPrefixes: string[];
};

export const learnIslands = {
  "coverage-breadth": {
    module: "CoverageBreadth.svelte",
    component: CoverageBreadth as Component<Record<string, unknown>>,
    keyPrefixes: ["next.ui.learn.coverage."],
  },
  "genotype-support": {
    module: "GenotypeSupport.svelte",
    component: GenotypeSupport as Component<Record<string, unknown>>,
    keyPrefixes: ["next.ui.learn.genotype."],
  },
  glossary: {
    module: "Glossary.svelte",
    component: Glossary as Component<Record<string, unknown>>,
    keyPrefixes: ["next.learn.", "next.ui.routes.glossary."],
  },
} satisfies Record<string, LearnIsland>;

export type LearnIslandName = keyof typeof learnIslands;

/** The island's script file, next to the website's Learn pages. */
export function learnIslandScript(name: LearnIslandName) {
  return `learn-${name}.js`;
}
