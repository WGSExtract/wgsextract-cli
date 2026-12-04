<script lang="ts">
  import { ChevronRight, Plus, Table2, Wrench } from "@lucide/svelte";
  import type { Job } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import JobProgress from "./JobProgress.svelte";
  import { addHref, canMakeDna, derivedFiles, fileIssue, personJob } from "./model.ts";

  let { person, inventory, jobs, canEdit, review, showDna = true }: {
    person: Person; inventory: GenomeFile[]; jobs: ReadonlyMap<string, Job>; canEdit: boolean;
    review: (files: GenomeFile[]) => void; showDna?: boolean;
  } = $props();
  const running = $derived(personJob(person, jobs));
  const fixes = $derived(person.files.filter(fileIssue));
  const dna = $derived(derivedFiles(person, inventory).map((file) => file.job && jobs.get(file.job))
    .find((job) => job && job.op === "microarray" && job.status === "succeeded"));
</script>

{#if running}
  <JobProgress job={running} person={person.name} />
{:else if dna}
  <a class="quiet next-action ready-action" href={jobHref(dna.id)}>{text.dnaReady} <ChevronRight size={14} aria-hidden="true" /></a>
{:else if fixes.length}
  <button type="button" class="quiet next-action" onclick={() => review(fixes)}><Wrench size={14} aria-hidden="true" />{text.fixCount(fixes.length)}</button>
{:else if showDna && person.files.some(canMakeDna)}
  <a class="quiet next-action" href={`#dna-test/${encodeURIComponent(person.id)}`}><Table2 size={14} aria-hidden="true" />{text.makeDna}</a>
{:else if canEdit && !person.files.length}
  <a class="quiet next-action" href={addHref(person.id)}><Plus size={14} aria-hidden="true" />{text.add}</a>
{/if}
