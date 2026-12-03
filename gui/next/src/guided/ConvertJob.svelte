<script lang="ts">
  import { statusText, watchConversion } from "./convert-jobs.ts";
  import { text } from "../strings.ts";

  let { id, onSuccess }: { id: string; onSuccess: (id: string) => void } = $props();
  let status = $state("");
  let error = $state("");
  let retry = $state(0);

  $effect(() => {
    const jobId = id;
    if (retry < 0) return;
    error = "";
    status = "";
    return watchConversion(jobId, (value) => {
      status = statusText(value);
      if (value === "succeeded") onSuccess(jobId);
    }, (missing) => {
      error = missing ? "This job isn’t available in this preview or on this server." : "Couldn’t read this job’s status.";
    });
  });
</script>

<h1>{text.jobs}</h1>
<p>Job {id}</p>
{#if error}
  <p role="alert">{error}</p>
  <button type="button" onclick={() => { retry += 1; }}>Try again</button>
{:else}
  <p role="status">{status || "Reading job status…"}</p>
{/if}
<p>Full job details aren’t available in this preview.</p>
<a class="back" href="#convert">{text.convert}</a>
