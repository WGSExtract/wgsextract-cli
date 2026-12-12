import type { Snippet } from "svelte";
import { SvelteMap } from "svelte/reactivity";
import type { AncestryRun } from "../guided/ancestry-jobs.ts";
import type { ConvertSubmission, TrackConversion } from "../guided/convert-jobs.ts";
import type { DnaSubmission } from "../guided/dna-test.ts";
import type { HirisPlexSubmission } from "../guided/hirisplex-s.ts";
import type { FollowUp } from "../guided/verification.ts";
import type { JobsApi } from "../jobs/api.ts";

export type TaskHeading = Snippet<[title: string, description: string, actions?: Snippet]>;

/** Guided-page work the app keeps across navigation, so a started run stays visible. */
export function createGuidedState() {
  return {
    dnaSubmissions: new SvelteMap<string, DnaSubmission>(),
    dnaSources: new SvelteMap<string, string>(),
    hirisplexSubmissions: new SvelteMap<string, HirisPlexSubmission>(),
    conversions: new SvelteMap<string, ConvertSubmission>(),
    conversionFollowUps: new SvelteMap<string, FollowUp>(),
    exportRuns: new SvelteMap<string, AncestryRun>(),
    ancestryRuns: new SvelteMap<string, AncestryRun>(),
  };
}

export type GuidedState = ReturnType<typeof createGuidedState> & {
  trackConversion: TrackConversion;
  api: JobsApi;
  demo: boolean;
  installed: boolean;
  historyRevision: string;
};
