<script lang="ts">
  import HelpButton from "../components/HelpButton.svelte";
  import { untrack } from "svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { message } from "../locale.ts";
  import { canMakeDfasta, canMakeYfull } from "../routes/library/model.ts";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { navigate } from "../router.ts";
  import type { TaskHeading } from "../tasks/guided-state.ts";
  import { taskHref, toolTaskHref } from "../tasks/routes.ts";
  import { sourcePath } from "../tools/context.ts";
  import { inactiveFields } from "../tools/recipe-modes.ts";
  import ReferenceReadiness from "../tools/ReferenceReadiness.svelte";
  import type { Draft } from "../tools/schema.ts";
  import { YFULL_UPLOAD_URL, yfullOutputPreview, yfullSummary, yfullT2tHelp } from "../tools/yfull-recipe.ts";
  import type { AncestryRun } from "./ancestry-jobs.ts";
  import AllOptions from "./AllOptions.svelte";
  import { acceptsAlignment } from "./convert.ts";
  import GuidedOptionFields from "./GuidedOptionFields.svelte";
  import GuidedRun from "./GuidedRun.svelte";
  import { genomeExportControls } from "./guided-options.ts";
  import { useGuidedOptions } from "./guided-options.svelte.ts";
  import { jobLink, localPath } from "./operations.ts";
  import { outputName, resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import SourceField from "./SourceField.svelte";
  import "./guided.css";

  let {
    kind,
    header,
    person,
    fileId,
    runs,
    installed,
    historyRevision,
  }: {
    kind: "yfull" | "dfasta";
    header: TaskHeading;
    person?: Person;
    fileId?: string;
    runs: Map<string, AncestryRun>;
    installed: boolean;
    historyRevision: string;
  } = $props();
  const id = $props.id();
  const yfull = $derived(kind === "yfull");
  // The route keys this component by task and file, so an option controller always has a fixed operation.
  const op = untrack(() => (kind === "yfull" ? "reads/extract" : "consensus/dfasta"));
  const title = $derived(yfull ? message("next.tasks.yfull.name") : message("next.tasks.dfasta.name"));
  const hint = $derived(
    yfull
      ? message("next.ui.guided.genomeExport.choose-alignment")
      : message("next.ui.guided.genomeExport.choose-genome")
  );
  const sourceLabel = $derived(message("next.ui.guided.convert.source-file"));
  const acceptsVariants = (path: string) => /\.(?:g?vcf(?:\.(?:gz|bgz))?|bcf)$/i.test(path.trim());
  const accepts = (path: string) => acceptsAlignment(path.trim()) || (!yfull && acceptsVariants(path));
  const files = $derived(
    (person?.files ?? []).flatMap((file) => {
      const path = sourcePath(file);
      return path && localPath(path) && accepts(path) && (yfull ? canMakeYfull(file) : canMakeDfasta(file))
        ? [{ ...file, path }]
        : [];
    })
  );
  const sourcePerson = $derived(person && { ...person, files });
  let input = $state("");
  const path = $derived(localPath(input) && accepts(input) ? input.trim() : "");
  const selected = $derived(files.find((file) => file.path === path));

  $effect(() => {
    const preselected = fileId ? files.find((file) => file.id === fileId) : files.length === 1 ? files[0] : undefined;
    if (preselected?.path && !untrack(() => input)) input = preselected.path;
  });
  function chooseSource(path: string) {
    input = path;
    const file = files.find((candidate) => candidate.path === path);
    if (person && file) navigate(taskHref(kind, { person, file }));
  }
  function relatedTool(slug: string, op?: string) {
    // Only carry an explicit file when the linked form can also use it.
    return toolTaskHref(slug, {
      person,
      file: slug === "consensus" && selected && acceptsVariants(selected.path) ? selected : undefined,
      op,
    });
  }

  let optionsOpen = $state(false);
  let t2t = $state(true);
  let drafts = $state<Record<string, Draft>>({});
  const yfullFixedOptions = new Set(["region", "literal_region", "gene"]);
  const options = useGuidedOptions({
    op,
    slug: untrack(() => (kind === "yfull" ? "yfull" : "diploid-consensus")),
    enabled: () => optionsOpen,
    drafts: () => drafts,
    curated: () => genomeExportControls(op),
    visible: (name) =>
      !yfull || (!yfullFixedOptions.has(name) && !inactiveFields(op, { region: "ymt", t2t }).includes(name)),
  });
  const yfullDrafts = $derived({ ...drafts, t2t });
  const params = $derived(options.extend(path ? { input: path, ...(yfull ? { region: "ymt", t2t } : {}) } : undefined));
  const output = $derived(yfull ? yfullOutputPreview(yfullDrafts, path) : message("next.data.run.raw-to-fasta.output"));
  const summary = $derived(yfull ? yfullSummary(yfullDrafts, path) : message("next.data.run.raw-to-fasta.lesson"));
  const history = useSavedResults(
    () => (path ? [path] : []),
    () => historyRevision,
    () => installed
  );
  const lookup = $derived(history.forSource(path));
  const saved = $derived(resultFor(lookup, op, yfull ? "ymt" : undefined));
</script>

<article class="guided guided-task genome-export">
  {@render header(title, summary)}

  <SourceField
    regionLabel={sourceLabel}
    unavailable={person && !files.length ? message("next.ui.guided.genomeExport.no-ready-source") : undefined}
    person={sourcePerson}
    bind:input={() => input, chooseSource}
    {accepts}
    acceptsFile={(file: GenomeFile) => {
      const candidate = sourcePath(file);
      return Boolean(
        candidate && localPath(candidate) && accepts(candidate) && (yfull ? canMakeYfull(file) : canMakeDfasta(file))
      );
    }}
    label={sourceLabel}
    {hint}
    manualHref={taskHref(kind)}
  />

  {#if yfull}
    {#if path && t2t}<ReferenceReadiness genome="T2Tv20" sourceBuild={selected?.build} />{/if}
    <p class="guided-note">
      {message("next.yfull.uploadHint")}
      <ExternalLink href={YFULL_UPLOAD_URL}>{message("next.yfull.uploadInstructions")}</ExternalLink>
    </p>
  {/if}

  <AllOptions bind:open={optionsOpen}>
    {#if yfull}
      <div class="sheet sheet-pad">
        <label class="guided-toggle">
          <input type="checkbox" bind:checked={t2t} aria-labelledby={`${id}-t2t`} aria-describedby={`${id}-t2t-help`} />
          <span>
            <strong id={`${id}-t2t`}>{message("next.yfull.t2tLabel")}</strong>
            <small id={`${id}-t2t-help`}>{yfullT2tHelp(path)}</small>
          </span>
        </label>
      </div>
    {/if}
    <GuidedOptionFields
      {options}
      {drafts}
      update={(name: string, value: Draft) => {
        drafts[name] = value;
      }}
    />
  </AllOptions>

  {#if path}
    <details class="guided-disclosure" open={Boolean(saved)}>
      <summary>{message("next.ui.guided.genomeExport.saved-results")}</summary>
      {#if saved}
        <p>
          <a class="ui-button" data-size="small" href={jobLink(saved.id)}>
            {message("next.ui.guided.convert.view-saved-result")}
          </a>
        </p>
        <ul>
          {#each saved.result?.outputs ?? [] as file (file.path)}<li><bdi>{outputName(file.path)}</bdi></li>{/each}
        </ul>
      {:else if lookup.state === "checking"}
        <p role="status">{message("next.ui.guided.ancestry.looking-for-saved-results-for-this")}</p>
      {:else if lookup.state === "unavailable"}
        <p>{message("next.ui.guided.ancestry.saved-results-couldn-t-be-checked")}</p>
        {#if installed}<button class="ui-button" type="button" onclick={() => history.retry()}>
            {message("next.ui.routes.personAncestry.check-saved-results-again")}
          </button>{/if}
      {:else}
        <p>{message("next.ui.guided.genomeExport.no-saved-result")}</p>
      {/if}
    </details>
  {/if}

  {#if !yfull}
    <HelpButton showLabel label={message("next.ui.guided.genomeExport.related-tools")}>
      <ul>
        <li>
          <a href={relatedTool("diploid-consensus", "consensus/to-gvcf")}>{message("next.personTasks.dfastaToGvcf")}</a>
        </li>
        <li><a href={relatedTool("consensus")}>{message("next.data.catalog.consensus-sequence")}</a></li>
        <li><a href={relatedTool("dfasta-compare")}>{message("next.data.catalog.compare-dfasta")}</a></li>
        <li><a href={relatedTool("dfasta-phase")}>{message("next.data.catalog.trio-phase-dfasta")}</a></li>
      </ul>
    </HelpButton>
  {/if}

  <GuidedRun {op} {params} {runs} {output} folderPrefix={kind} label={yfull ? message("next.yfull.action") : title} />
</article>

<style>
  :global(.page):has(> .genome-export) {
    display: flex;
    flex-direction: column;
  }
  .genome-export {
    flex: 1;
  }
  .guided-toggle {
    display: flex;
    gap: var(--sp-2);
    align-items: baseline;
  }
  .guided-toggle small {
    display: block;
  }
</style>
