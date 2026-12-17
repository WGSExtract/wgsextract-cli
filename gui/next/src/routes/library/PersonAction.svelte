<script lang="ts">
  import { ChevronRight, Plus, Wrench } from "@lucide/svelte";
  import WgseIcon from "../../icons/WgseIcon.svelte";
  import { active, type Job } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import JobProgress from "./JobProgress.svelte";
  import { taskHref } from "../../tasks/routes.ts";
  import { addHref, canMakeDna, derivedFiles, fileIssue } from "./model.ts";
  import type { QuickFix } from "./repair-plan.ts";

  let {
    person,
    inventory,
    jobs,
    work,
    canEdit,
    review,
    showWork = true,
    showWorkProgress = true,
    showDna = true,
    disconnected,
    quickFix,
  }: {
    person: Person;
    inventory: GenomeFile[];
    jobs: ReadonlyMap<string, Job>;
    work?: Job;
    canEdit: boolean;
    review: (files: GenomeFile[]) => void;
    showWork?: boolean;
    showWorkProgress?: boolean;
    showDna?: boolean;
    disconnected?: boolean;
    quickFix?: QuickFix;
  } = $props();
  const fixes = $derived(person.files.filter(fileIssue));
  const dna = $derived(
    derivedFiles(person, inventory)
      .map((file) => file.job && jobs.get(file.job))
      .find((job) => job && job.op === "microarray/make" && job.status === "succeeded")
  );
</script>

{#if showWork && work}
  <JobProgress job={work} person={person.name} showProgress={showWorkProgress} {disconnected} />
{/if}
{#if quickFix && !quickFix.busy && quickFix.count(person.id)}
  <button
    type="button"
    class="ui-button"
    data-size="small"
    onclick={(event) => quickFix?.open(event.currentTarget, person.id)}
  >
    <Wrench size={16} aria-hidden="true" />{text.quickFix(quickFix.count(person.id))}
  </button>
{:else}
  {#if fixes.length}
    <button type="button" class="ui-button" data-size="small" onclick={() => review(fixes)}>
      <Wrench size={16} aria-hidden="true" />{text.fixCount(fixes.length)}
    </button>
  {:else if dna && !(work && active(work))}
    <a class="ui-button" data-kind="quiet" data-size="small" href={jobHref(dna.id)}>
      {text.dnaReady}
      <ChevronRight size={16} aria-hidden="true" />
    </a>
  {:else if !work && showDna && person.files.some(canMakeDna)}
    <a class="ui-button" data-size="small" href={taskHref("microarray", { person })}>
      <WgseIcon name="microarray" size={16} aria-hidden="true" />{text.makeDna}
    </a>
  {:else if canEdit && !person.files.length}
    <a class="ui-button" data-size="small" href={addHref(person)}><Plus size={16} aria-hidden="true" />{text.add}</a>
  {/if}
{/if}
