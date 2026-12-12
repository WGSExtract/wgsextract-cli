<script lang="ts">
  import { desktopFetch } from "../desktop-api.ts";
  import { activeLocale, formatNumber } from "../locale.ts";
  import { bytesPerMiB } from "./api.ts";

  let {
    labels,
    historyJobs = $bindable(),
    historyMib = $bindable(),
    maxMib,
    disabled,
  }: {
    labels: Record<string, string>;
    historyJobs: number | undefined;
    historyMib: number | undefined;
    maxMib: number;
    disabled: boolean;
  } = $props();
  let usage = $state<{ jobs: number; bytes: number }>();
  let checking = $state(true);

  $effect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
    void desktopFetch("/v1/job-history", { signal })
      .then(async (response) => {
        if (!response.ok) return;
        const data: unknown = await response.json();
        if (
          data &&
          typeof data === "object" &&
          "jobs" in data &&
          "bytes" in data &&
          typeof data.jobs === "number" &&
          Number.isSafeInteger(data.jobs) &&
          data.jobs >= 0 &&
          typeof data.bytes === "number" &&
          Number.isFinite(data.bytes) &&
          data.bytes >= 0
        ) {
          usage = { jobs: data.jobs, bytes: data.bytes };
        }
      })
      .catch(() => undefined)
      .finally(() => {
        checking = false;
      });
    return () => controller.abort();
  });

  const usageText = $derived(
    usage
      ? ((new Intl.PluralRules(activeLocale()).select(usage.jobs) === "one" ? labels.usageOne : labels.usageMany) ?? "")
          .replace("%{count}", formatNumber(usage.jobs))
          .replace("%{size}", formatNumber(usage.bytes / bytesPerMiB, { maximumFractionDigits: 2 }))
      : checking
        ? labels.loading
        : labels.unavailable
  );
</script>

<fieldset
  class="utility-field history-field"
  {disabled}
  aria-labelledby="job-history-title"
  aria-describedby="job-history-help"
>
  <div>
    <strong id="job-history-title">{labels.title}</strong>
    <small role="status">{usageText}</small>
    <small id="job-history-help">{labels.help}</small>
  </div>
  <div class="history-limits">
    <label for="job-history-minimum">
      {labels.minimum}
      <input
        id="job-history-minimum"
        type="number"
        min="0"
        max={Number.MAX_SAFE_INTEGER}
        step="1"
        required
        bind:value={historyJobs}
      />
    </label>
    <label for="job-history-maximum">
      {labels.maximum}
      <input id="job-history-maximum" type="number" min="0" max={maxMib} step="any" required bind:value={historyMib} />
    </label>
  </div>
</fieldset>

<style>
  .history-field {
    min-width: 0;
    margin: 0;
    border: 0;
    border-bottom: 1px solid var(--c-border);
  }
  .history-limits {
    display: grid;
    justify-self: end;
    gap: 8px;
  }
  .history-limits label {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 12px;
  }
  .history-limits input[type="number"] {
    width: 10ch;
    font-variant-numeric: tabular-nums;
  }
  @media (max-width: 640px) {
    .history-limits {
      justify-self: stretch;
      margin-top: 6px;
    }
  }
</style>
