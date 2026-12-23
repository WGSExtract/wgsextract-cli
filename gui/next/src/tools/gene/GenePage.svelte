<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import { geneIobioBuild } from "../../../../app/shared/gene-iobio.js";
  import { geneExportName, type GeneDocument } from "../../../../app/shared/gene-page.js";
  import { isViewerBuild } from "../../../../app/shared/viewer-rows.js";
  import UseTypeNotice from "../../components/UseTypeNotice.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import type { GenomeFile, Library } from "../../library.ts";
  import { activeLocale, message } from "../../locale.ts";
  import { libraryViewerEntry, viewerFormat, type OpenViewer } from "../../routes/access/viewer.ts";
  import ManualViewer from "../../routes/access/ManualViewer.svelte";
  import { disallowedUse } from "../../use-type.ts";
  import { compatibleFile, sourcePath } from "../context.ts";
  import GeneCoverage from "./GeneCoverage.svelte";
  import GeneIobio from "./GeneIobio.svelte";
  import GeneVariants from "./GeneVariants.svelte";
  import {
    display,
    geneRequest,
    geneText,
    type Filter,
    type GeneDraft,
    type GeneInputs,
    type GeneResponse,
  } from "./gene.ts";
  import { readGeneSession, saveGeneSession } from "./session.ts";
  import "./gene.css";

  let {
    library,
    person,
    file,
    openViewer,
  }: { library?: Library; person: string | null; file: string | null; openViewer: OpenViewer } = $props();
  const previous = untrack(() => (file ? undefined : readGeneSession(person)));
  let draft = $state<GeneDraft>(
    previous?.draft ?? { gene: "", person: untrack(() => person) ?? "", alignment: "", vcf: "", depth: undefined }
  );
  let loaded = $state(false);
  let labels = $state<Record<string, string>>();
  let busy = $state(false);
  let failure = $state("");
  let exportStatus = $state("");
  let exportPath = $state("");
  let result = $state.raw<{ document: GeneDocument; draft: GeneDraft; inputs: GeneInputs; track?: GenomeFile }>();
  let filter = $state<Filter>(previous?.filter ?? "all");
  let transcript = $state(previous?.transcript ?? 0);
  let iobioOpener = $state<HTMLButtonElement>();
  let manual = $state(false);
  const scope = new AbortController();
  const { useType } = desktopLocation();
  const t = $derived(geneText(labels ?? {}));
  const personFiles = $derived(library?.people.find(({ id }) => id === draft.person)?.files ?? []);
  const alignment = $derived(personFiles.filter((item) => compatibleFile(item, "lookup/gene", "input")));
  const variants = $derived(personFiles.filter((item) => compatibleFile(item, "lookup/gene", "vcf_input")));
  const iobioBuild = $derived(result && geneIobioBuild(result.document.build));
  const iobioRestriction = $derived(disallowedUse("gene_iobio", useType(), activeLocale()));

  onMount(() => {
    void geneRequest<{ labels: { geneStrings?: Record<string, string> } }>("manifest", undefined, scope.signal)
      .then(({ labels: manifest }) => {
        labels = manifest.geneStrings ?? {};
      })
      .catch(() => {
        if (!scope.signal.aborted) failure = "unavailable";
      });
    return () => scope.abort();
  });

  $effect(() => {
    if (loaded || !labels || ((file || draft.person) && !library)) return;
    loaded = true;
    if (file) {
      if (alignment.some(({ id }) => id === file)) draft.alignment = file;
      if (variants.some(({ id }) => id === file)) draft.vcf = file;
    } else if (previous) {
      untrack(() => {
        void inspect(true);
      });
    }
  });

  $effect(() => {
    if (result) saveGeneSession(person, { draft: result.draft, transcript, filter });
  });

  function problem(response: Extract<GeneResponse, { problem: string }>) {
    return t(`problem.${response.problem}`, { file: response.fileName ?? "", message: response.message ?? "" });
  }

  async function inspect(restore = false) {
    if (busy || !draft.gene.trim()) return;
    const reads = alignment.find(({ id }) => id === draft.alignment);
    const calls = variants.find(({ id }) => id === draft.vcf);
    result = undefined;
    manual = false;
    failure = "";
    exportPath = "";
    exportStatus = "";
    if (
      (draft.alignment && !reads) ||
      (draft.vcf && !calls) ||
      (draft.person && !library?.people.some(({ id }) => id === draft.person))
    ) {
      failure = library?.truncated ? message("next.library.limit.notListed") : t("library.unavailableSelection");
      return;
    }
    const snapshot = $state.snapshot(draft);
    const inputs = {
      gene: snapshot.gene.trim(),
      alignment: (reads && sourcePath(reads)) ?? "",
      vcf: (calls && sourcePath(calls)) ?? "",
      minDepth: snapshot.depth,
    };
    const viewable = [reads, calls].filter((item) => item && viewerFormat(item.name));
    const track = viewable.find((item) => item?.readiness?.index !== "missing") ?? viewable[0];
    busy = true;
    try {
      const response = await geneRequest<GeneResponse>("gene/open", inputs, scope.signal);
      if (scope.signal.aborted) return;
      if ("problem" in response) failure = problem(response);
      else {
        transcript = restore && response.document.transcripts.items[transcript] ? transcript : 0;
        if (!restore) filter = "all";
        result = { document: response.document, draft: snapshot, inputs, track };
      }
    } catch {
      if (!scope.signal.aborted) failure = t("problem.unavailable");
    } finally {
      busy = false;
    }
  }

  async function exportVariants() {
    if (!result || busy) return;
    busy = true;
    exportPath = "";
    exportStatus = t("exporting");
    try {
      const response = await geneRequest<GeneResponse>(
        "gene/open",
        { ...result.inputs, export: geneExportName(filter) },
        scope.signal
      );
      if (scope.signal.aborted) return;
      if ("problem" in response) exportStatus = problem(response);
      else if (response.exportPath && response.exportRows !== undefined) {
        exportPath = response.exportPath;
        exportStatus = t("exported", { rows: response.exportRows, file: response.exportPath });
      } else exportStatus = t("problem.unavailable");
    } catch {
      if (!scope.signal.aborted) exportStatus = t("problem.unavailable");
    } finally {
      busy = false;
    }
  }

  async function reveal() {
    try {
      await geneRequest("result/open", { path: exportPath, reveal: true }, scope.signal);
    } catch {
      if (!scope.signal.aborted) exportStatus = t("problem.unavailable");
    }
  }

  function view(locus: string, opener: HTMLButtonElement) {
    if (!result?.track) return;
    const build = result.document.build;
    openViewer(
      {
        ...libraryViewerEntry(result.track),
        locus,
        build: isViewerBuild(build) ? build : undefined,
        backLabel: t("backToGene"),
      },
      opener
    );
  }

  async function closeIobio() {
    const opener = iobioOpener;
    iobioOpener = undefined;
    await tick();
    opener?.focus();
  }
</script>

{#if labels}
  <p>{t("privacy")}</p>
  <form
    class="gene-form"
    onsubmit={(event) => {
      event.preventDefault();
      void inspect();
    }}
  >
    <fieldset disabled={busy}>
      <label>
        {t("symbol")}
        <input
          class="tool-input"
          bind:value={draft.gene}
          placeholder="BRCA1"
          required
          maxlength="64"
          spellcheck="false"
          autocomplete="off"
          dir="ltr"
        />
        <small>{t("symbolHelp")}</small>
      </label>
      <label>
        {t("library.person")}
        <select
          class="tool-input"
          bind:value={draft.person}
          onchange={() => {
            draft.alignment = "";
            draft.vcf = "";
          }}
        >
          <option value="">{t("library.referenceOnly")}</option>
          {#each library?.people ?? [] as item (item.id)}<option value={item.id}>{item.name}</option>{/each}
        </select>
      </label>
      {#if draft.person}
        <label>
          {t("alignment")}
          <select class="tool-input" bind:value={draft.alignment}>
            <option value="">{t("library.none")}</option>
            {#each alignment as item (item.id)}<option value={item.id}>{item.name}</option>{/each}
          </select>
          <small>{t("alignmentHelp")}</small>
        </label>
        <label>
          {t("vcf")}
          <select class="tool-input" bind:value={draft.vcf}>
            <option value="">{t("library.none")}</option>
            {#each variants as item (item.id)}<option value={item.id}>{item.name}</option>{/each}
          </select>
          <small>{t("vcfHelp")}</small>
        </label>
      {/if}
      <label>
        {t("minDepth")}
        <input class="tool-input" type="number" min="0" max="100000" step="1" bind:value={draft.depth} />
        <small>{t("minDepthHelp")}</small>
      </label>
      <div><button class="ui-button" data-kind="primary" type="submit">{t("show")}</button></div>
    </fieldset>
  </form>
  {#if failure}<p role="alert">{failure}</p>{/if}
  {#if busy && !result}<p role="status">{t("loading")}</p>{/if}
  {#if result}
    {@const doc = result.document}
    <div class="gene-result">
      <section class="gene-section" aria-labelledby="gene-result">
        <h3 id="gene-result">{t("summary", { gene: doc.gene.symbol, build: doc.build, locus: doc.gene.locus })}</h3>
        {#if doc.gene.source}<p>{t("geneSource", { source: doc.gene.source })}</p>{/if}
        {#if result.inputs.alignment || result.inputs.vcf}
          <p>
            {library?.people.find(({ id }) => id === result?.draft.person)?.name ?? t("library.person")} ·
            {[result.inputs.alignment, result.inputs.vcf]
              .filter(Boolean)
              .map((path) => path.split(/[\\/]/).at(-1))
              .join(" · ")}
          </p>
        {:else}<p>{t("library.referenceOnly")}</p>{/if}
        <div class="gene-actions">
          {#if result.track}
            <button class="ui-button" type="button" onclick={(event) => view(doc.gene.locus, event.currentTarget)}>
              {t("open")}
            </button>
          {:else}
            <button class="ui-button" type="button" aria-expanded={manual} onclick={() => (manual = !manual)}>
              {t("open")}
            </button>
          {/if}
          {#if iobioBuild}
            <button
              class="ui-button"
              type="button"
              disabled={Boolean(iobioRestriction)}
              onclick={(event) => {
                if (!iobioRestriction) iobioOpener = event.currentTarget;
              }}
            >
              {t("iobio.review")}
            </button>
          {/if}
        </div>
        {#if iobioBuild && iobioRestriction}
          <UseTypeNotice restrictions={[iobioRestriction]} compact />
        {/if}
        {#if manual}
          <ManualViewer open={openViewer} initialLocus={doc.gene.locus} backLabel={t("backToGene")} />
        {/if}
      </section>
      {#if doc.notices.length}
        <details class="gene-section">
          <summary>{t("noticesTitle")}</summary>
          <ul>
            {#each doc.notices as notice, index (index)}
              {@const key = `notice.${notice.code}${notice.annotation ? `.${notice.annotation}` : ""}`}
              <li>
                {labels[key] ? t(key) : display(notice.message)}
                {#if notice.command}<code dir="ltr">{notice.command}</code>{/if}
              </li>
            {/each}
          </ul>
        </details>
      {/if}
      <GeneCoverage result={doc} {t} bind:selected={transcript} />
      <GeneVariants
        result={doc}
        {t}
        bind:filter
        {busy}
        {exportStatus}
        onExport={exportVariants}
        onReveal={exportPath ? reveal : undefined}
        onView={result.track ? view : undefined}
      />
    </div>
    {#if iobioOpener && iobioBuild && !iobioRestriction}
      <GeneIobio
        gene={doc.gene.symbol}
        build={doc.build}
        displayBuild={iobioBuild}
        files={[result.inputs.alignment, result.inputs.vcf].filter(Boolean)}
        {t}
        onClose={closeIobio}
      />
    {/if}
  {/if}
{:else if failure}
  <p role="alert">{message("next.gene.unavailable")}</p>
{/if}
