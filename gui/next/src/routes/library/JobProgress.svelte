<script lang="ts">
  import { onMount } from "svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import { message } from "../../locale.ts";
  import { tickWhileVisible } from "../../poll-visible.ts";
  import { fraction, type Job } from "../../jobs/api.ts";
  import { getProgressClaims } from "../../jobs/progress-claims.svelte.ts";
  import { jobTitle, numberReported } from "../../jobs/details.ts";
  import { duration, elapsed, jobHref, percent, transferRate } from "../../jobs/format.ts";
  import JobIdentity from "../../jobs/JobIdentity.svelte";
  import { sharedJobsStore } from "../../jobs/store.svelte.ts";
  import { inputLabel, subjectTitle, type JobSubject } from "../../jobs/subjects.ts";
  import { jobsText, statusLabel } from "../../jobs/text.ts";
  import { text } from "../../strings.ts";
  let {
    job,
    person,
    subject,
    side = false,
    showProgress = true,
    disconnected,
  }: {
    job: Job;
    person?: string;
    subject?: JobSubject;
    side?: boolean;
    showProgress?: boolean;
    disconnected?: boolean;
  } = $props();
  const { remote } = desktopLocation();
  const jobsStore = sharedJobsStore();
  const isDisconnected = $derived(disconnected ?? jobsStore?.disconnected ?? false);
  const progressClaims = getProgressClaims();
  const claimedId = $derived(!side && showProgress && job.status === "running" ? job.id : undefined);
  $effect(() => (claimedId ? progressClaims.claim(claimedId) : undefined));
  const paths = $derived(subject?.paths ?? job.inputs?.paths ?? []);
  const inputs = $derived(inputLabel(paths, job.batch_member));
  const progress = $derived(job.progress);
  const wholeJob = $derived(progress?.fraction_scope === "job");
  const value = $derived(progress?.fraction_scope === "step" ? undefined : fraction(progress));
  let now = $state(Date.now());
  onMount(() =>
    tickWhileVisible(() => {
      now = Date.now();
    }, 1000)
  );
  const status = $derived(
    progress?.stage === "download" && progress.message
      ? text.downloading(progress.message)
      : value === undefined
        ? ""
        : percent(value)
  );
  const speed = $derived(
    !isDisconnected && numberReported(progress?.bytes_per_second) && progress.bytes_per_second > 0
      ? transferRate(progress.bytes_per_second)
      : ""
  );
  const eta = $derived(
    !isDisconnected && numberReported(progress?.eta_s) ? jobsText.estimate(duration(progress.eta_s), wholeJob) : ""
  );
  const timeRunning = $derived(elapsed(job.started, now));
  const summary = $derived(
    [status, speed, timeRunning && message("next.intake.elapsed", { time: timeRunning }), eta]
      .filter(Boolean)
      .join(" · ") || text.running
  );
</script>

<a href={jobHref(job.id)} class="job-mini" class:rail-job={side}>
  <span class="mini-title">
    {#if subject?.people.length}<JobIdentity
        people={subject.people}
        download={job.lane === "download"}
        op={job.op}
      />{/if}
    <strong>{subject ? subjectTitle(job, subject) : jobTitle(job, person)}</strong>
  </span>
  {#if inputs}<small class="mini-inputs" title={remote() ? undefined : paths.join("\n") || undefined}>
      {inputs}
    </small>{/if}
  {#if job.status === "running" && !job.cancel_requested && showProgress}
    {#if value === undefined}
      <progress aria-label={text.jobProgress} max="1"></progress>
    {:else}
      <progress aria-label={text.jobProgress} max="1" {value}></progress>
    {/if}
    <small>{summary}</small>
  {:else}
    <small>{job.cancel_requested && job.status === "running" ? jobsText.stopping : statusLabel[job.status]}</small>
  {/if}
</a>

<style>
  .job-mini {
    display: grid;
    gap: 3px;
    inline-size: 100%;
    min-inline-size: min(100%, 168px);
    max-inline-size: 100%;
    text-decoration: none;
    font-size: 12px;
    font-weight: 400;
  }
  .job-mini progress {
    inline-size: 100%;
    max-inline-size: none;
    block-size: 6px;
  }
  .job-mini:hover strong {
    text-decoration: underline;
  }
  strong {
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  small {
    font-size: 12px;
    color: var(--c-text-2);
  }
  .mini-title {
    display: flex;
    align-items: center;
    gap: 5px;
  }
  .mini-inputs {
    overflow-wrap: anywhere;
  }
  .rail-job {
    flex: none;
    gap: 6px;
    padding: 10px;
    margin-block-end: 6px;
    border: 1px solid var(--v2-side-line);
    border-radius: 9px;
    --job-avatar-surface: var(--v2-side-hover);
    --job-identity-ink: var(--v2-side-strong);
    color: var(--v2-side-strong);
  }
  .rail-job:hover {
    background: var(--v2-side-hover);
  }
  .rail-job strong {
    color: var(--v2-side-strong);
    font-size: 13px;
  }
  .rail-job small {
    color: var(--v2-side-text);
  }
  .rail-job :is(progress, small) {
    margin: 0;
  }
  .rail-job progress {
    background: var(--v2-side-on);
  }
  .rail-job progress::-webkit-progress-bar {
    background: var(--v2-side-on);
  }
</style>
