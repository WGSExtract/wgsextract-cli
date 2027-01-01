<script lang="ts">
  import { localViewerFiles, localViewerLocus } from "../../../../app/shared/genome-viewer.js";
  import { onMount, untrack } from "svelte";
  import { viewerFileProblem, viewerLabels, type OpenViewer } from "./viewer.ts";
  import { accessText } from "./text.ts";

  let {
    open,
    disabled = false,
    initialLocus = "",
    backLabel,
  }: { open: OpenViewer; disabled?: boolean; initialLocus?: string; backLabel?: string } = $props();
  let labels = $state<Record<string, string>>();
  let failed = $state(false);
  let reference = $state<FileList>();
  let tracks = $state<FileList>();
  let overlays = $state<FileList>();
  let locus = $state(untrack(() => initialLocus));
  let expanded = $state(untrack(() => !!initialLocus));
  let assembly = $state("");
  let problem = $state("");
  const t = (key: string) => labels?.[key] ?? key;

  onMount(() => {
    const controller = new AbortController();
    void viewerLabels(controller.signal)
      .then((value) => {
        labels = value.strings;
      })
      .catch(() => {
        if (!controller.signal.aborted) failed = true;
      });
    return () => controller.abort();
  });

  function load(event: SubmitEvent) {
    event.preventDefault();
    if (disabled || !(event.submitter instanceof HTMLButtonElement)) return;
    problem = "";
    try {
      const files = localViewerFiles(
        Array.from(reference ?? []),
        Array.from(tracks ?? []),
        Array.from(overlays ?? []),
        !!initialLocus
      );
      const position = localViewerLocus(locus);
      if (assembly) files.reference.name = `${files.reference.name} (${assembly})`;
      open(
        {
          source: "manual",
          name: files.tracks[0]?.url.name ?? files.reference.name,
          backLabel,
          presentation: { files, locus: position },
        },
        event.submitter
      );
    } catch (error) {
      problem = viewerFileProblem(error, labels);
    }
  }
</script>

{#if labels}
  <details class="sheet manual-files" bind:open={expanded}>
    <summary>{accessText.viewer.choose}</summary>
    <form onsubmit={load}>
      <label>
        {t("reference")}
        <input type="file" multiple accept=".fa,.fasta,.fna,.gz,.fai,.gzi" required {disabled} bind:files={reference} />
        <small>{t("referenceHelp")}</small>
      </label>
      <label>
        {t("nextAssembly")}
        <select {disabled} bind:value={assembly}>
          <option value="">{t("nextUnknownAssembly")}</option>
          {#each ["GRCh37 / hg19", "GRCh38 / hg38", "T2T-CHM13"] as build (build)}
            <option value={build}>{build}</option>
          {/each}
        </select>
      </label>
      <label>
        {t("tracks")}
        <input
          type="file"
          multiple
          accept=".bam,.bai,.cram,.crai,.vcf.gz,.vcf.bgz,.gvcf.gz,.gvcf.bgz,.tbi,.csi"
          {disabled}
          bind:files={tracks}
        />
        <small>{t("tracksHelp")}</small>
      </label>
      <label>
        {t("nextOverlays")}
        <input
          type="file"
          multiple
          accept=".bed,.bed.gz,.bedgraph,.bw,.bigwig,.tbi,.csi"
          {disabled}
          bind:files={overlays}
        />
        <small>{t("nextOverlayHelp")}</small>
      </label>
      <label>
        {t("locus")}
        <input
          type="text"
          required
          maxlength="128"
          placeholder="chr1:101-200"
          dir="ltr"
          spellcheck="false"
          {disabled}
          bind:value={locus}
        />
      </label>
      <div><button class="ui-button" data-kind="primary" type="submit" {disabled}>{t("open")}</button></div>
      {#if problem}<p role="alert">{problem}</p>{/if}
    </form>
  </details>
{:else if failed}
  <p role="alert">{accessText.viewer.problems.libraryUnavailable}</p>
{/if}

<style>
  .manual-files {
    margin-block: 1rem;
  }
  summary {
    padding: 1rem;
    font-weight: 600;
    cursor: pointer;
  }
  summary:focus-visible {
    outline-offset: -2px;
  }
  form {
    display: grid;
    gap: 0.85rem;
    padding: 0 1rem 1rem;
  }
  label {
    display: grid;
    gap: 0.35rem;
  }
  select,
  input {
    max-inline-size: 100%;
  }
  small {
    color: var(--c-text-3);
  }
</style>
