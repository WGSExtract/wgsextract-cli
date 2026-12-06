<script lang="ts">
  import { message } from "../locale.ts";
  import type { Job } from "./api.ts";
  import { jobHref, time } from "./format.ts";
  import { originLabel } from "./origin.ts";

  let {
    job,
    parent,
    inputs = "",
    paths = [],
    person,
  }: {
    job: Job;
    parent?: Job;
    inputs?: string;
    paths?: string[];
    person?: string;
  } = $props();
  const started = $derived(parent?.started ?? parent?.created);
  const origin = $derived(
    job.rerun_of
      ? started && Number.isFinite(Date.parse(started))
        ? message("next.jobs.origin.rerun", { time: time(started) })
        : message("next.jobs.origin.earlierRun")
      : originLabel(job, person)
  );
</script>

{#if inputs || origin}
  <div class="job-muted">
    {#if inputs}<span title={paths.join("\n") || undefined}>{inputs}</span>{/if}
    {inputs && origin ? " · " : ""}
    {#if job.rerun_of}<a href={jobHref(job.rerun_of)}>{origin}</a>{:else}{origin}{/if}
  </div>
{/if}
