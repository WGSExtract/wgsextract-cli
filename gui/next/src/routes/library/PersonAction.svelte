<script lang="ts">
  import { ChevronRight, Plus, Table2, Wrench } from "@lucide/svelte";
  import type { Job } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import JobProgress from "./JobProgress.svelte";
  import { addHref, canMakeDna, derivedFiles, fileIssue, personJob } from "./model.ts";
  import type { QuickFix } from "./repair-plan.ts";

  let {
    person,
    inventory,
    jobs,
    canEdit,
    review,
    showDna = true,
    quickFix,
  }: {
    person: Person;
    inventory: GenomeFile[];
    jobs: ReadonlyMap<string, Job>;
    canEdit: boolean;
    review: (files: GenomeFile[]) => void;
    showDna?: boolean;
    quickFix?: QuickFix;
  } = $props();
  const running = $derived(personJob(person, jobs));
  const fixes = $derived(person.files.filter(fileIssue));
  const dna = $derived(
    derivedFiles(person, inventory)
      .map((file) => file.job && jobs.get(file.job))
      .find((job) => job && job.op === "microarray" && job.status === "succeeded")
  );
</script>

{#if running}
  <JobProgress job={running} person={person.name} />
{/if}
{#if quickFix && !quickFix.busy && quickFix.count(person.id)}
  <button
    type="button"
    class="ui-button"
    data-size="small"
    onclick={(event) => quickFix?.open(event.currentTarget, person.id)}
  >
    <Wrench size={14} aria-hidden="true" />{text.quickFix(quickFix.count(person.id))}
  </button>
{:else if !running}
  {#if dna}
    <a class="ui-button" data-kind="quiet" data-size="small" href={jobHref(dna.id)}>
      {text.dnaReady}
      <ChevronRight size={14} aria-hidden="true" />
    </a>
  {:else if fixes.length}
    <button type="button" class="ui-button" data-size="small" onclick={() => review(fixes)}>
      <Wrench size={14} aria-hidden="true" />{text.fixCount(fixes.length)}
    </button>
  {:else if showDna && person.files.some(canMakeDna)}
    <a class="ui-button" data-size="small" href={`#dna-test/${encodeURIComponent(person.id)}`}>
      <Table2 size={14} aria-hidden="true" />{text.makeDna}
    </a>
  {:else if canEdit && !person.files.length}
    <a class="ui-button" data-size="small" href={addHref(person.id)}><Plus size={14} aria-hidden="true" />{text.add}</a>
  {/if}
{/if}
