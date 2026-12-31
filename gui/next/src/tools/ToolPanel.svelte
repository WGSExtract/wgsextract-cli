<script lang="ts">
  import { desktopLocation } from "../desktop-location.ts";
  import { formatList, message } from "../locale.ts";
  import { onMount, untrack } from "svelte";
  import { disallowedForOperation } from "../use-type.ts";
  import ToolForm from "./ToolForm.svelte";
  import JobReceipt from "./JobReceipt.svelte";
  import { readOperations, type Operation } from "./api.ts";
  import { operationLabels } from "./catalog.ts";
  import { recipeFor, scoresOp } from "./recipes.ts";
  import { fileInferenceKey, opForFiles } from "./context.ts";
  import type { Library } from "../library.ts";
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import type { Job, JobsApi } from "../jobs/api.ts";
  import { operationLabel } from "../jobs/details.ts";
  import type { BatchPlan } from "../batch/plan.ts";
  import type { createBatchRun } from "../batch/run.svelte.ts";
  import CallerMatrix from "../caller-batch/CallerMatrix.svelte";
  import { entrySlugs } from "../caller-batch/matrix.ts";
  import ModeChooser from "./ModeChooser.svelte";
  import { compactRecipes } from "./compatibility.ts";
  import GenePage from "./gene/GenePage.svelte";
  import type { OpenViewer } from "../routes/access/viewer.ts";
  import { navigate, routeFileKeys } from "../router.ts";
  import { buildKeyMap, resolveBySlug, resolveJobRoute, resolveManyBySlug } from "../slugs.ts";
  import { text } from "../strings.ts";
  import type { WrappedTool } from "../tasks/task-tools.ts";
  import "./tools.css";

  // One wrapped tool form on a task page: its operation choice, receipts,
  // the several-callers matrix and the Gene page, from the task route.
  let {
    route,
    tool,
    ops,
    personSlug,
    fileSlug,
    query,
    href,
    moreLabel,
    displayedIntroduction,
    library,
    jobsApi,
    jobs,
    jobsReady = true,
    onEdited,
    onSubmitted,
    openViewer,
    batch,
    confirmBatch,
  }: {
    route: string;
    tool: WrappedTool;
    /** The operations this task offers from the tool. */
    ops: readonly string[];
    personSlug?: string;
    fileSlug?: string;
    query: URLSearchParams;
    /** A link to this tool on the same task page. */
    href: (op?: string, matrix?: boolean) => string;
    moreLabel?: string;
    displayedIntroduction?: string;
    library?: Library;
    jobsApi: JobsApi;
    jobs?: ReadonlyMap<string, Job>;
    jobsReady?: boolean;
    onEdited?: () => void;
    onSubmitted?: (id: string) => void;
    openViewer?: OpenViewer;
    batch: ReturnType<typeof createBatchRun>;
    confirmBatch: (plan: BatchPlan, opener: HTMLElement) => void;
  } = $props();
  let operations = $state<Operation[]>();
  let failure = $state(false);
  const scope = new AbortController();
  const catalog = useLibraryCatalog();
  const { useType } = desktopLocation();
  const available = $derived(new Map(operations?.map((op) => [op.op, op])));
  const toolOps = $derived(tool.slug === "scores" ? [scoresOp, ...ops] : ops);
  const offered = $derived(toolOps.filter((op) => available.has(op)));
  const preferred = $derived(query.get("op"));
  const personLookup = $derived(
    personSlug && personSlug !== "unassigned"
      ? resolveBySlug(library?.people ?? [], personSlug)
      : ({ status: "empty" } as const)
  );
  const personObj = $derived(personLookup.status === "matched" ? personLookup.item : undefined);
  const person = $derived(personObj?.id ?? (personSlug && personSlug !== "unassigned" ? personSlug : null));
  const allFiles = $derived(library ? [...library.people.flatMap((entry) => entry.files), ...library.unassigned] : []);
  const fileKeys = $derived.by(() => {
    const shared = routeFileKeys();
    if (allFiles.every((entry) => shared.has(entry.id))) return shared;
    return buildKeyMap(
      allFiles.map((entry) => entry.id),
      shared
    );
  });
  const fileLookup = $derived(
    fileSlug
      ? personSlug === "unassigned"
        ? resolveBySlug(library?.unassigned ?? [], fileSlug, fileKeys)
        : personObj
          ? resolveBySlug(personObj.files, fileSlug, fileKeys)
          : ({ status: "empty" } as const)
      : ({ status: "empty" } as const)
  );
  const fileObj = $derived(fileLookup.status === "matched" ? fileLookup.item : undefined);
  const file = $derived(fileObj?.id ?? fileSlug ?? null);
  const sourceLookups = $derived.by(() => {
    if (!query.has("source")) return undefined;
    return resolveManyBySlug(allFiles, query.getAll("source").filter(Boolean), fileKeys);
  });
  const linkedFiles = $derived(
    sourceLookups?.map(({ item, lookup }) => (lookup.status === "matched" ? lookup.item.id : item))
  );
  const linkAmbiguous = $derived(
    library !== undefined &&
      (personLookup.status === "ambiguous" ||
        fileLookup.status === "ambiguous" ||
        Boolean(sourceLookups?.some(({ lookup }) => lookup.status === "ambiguous")))
  );
  const receiptSlug = $derived(query.get("receipt"));
  const receiptLookup = $derived(resolveJobRoute(receiptSlug, jobs?.values() ?? [], jobsReady));
  const receiptAmbiguous = $derived(receiptLookup.status === "ambiguous");
  const receipt = $derived(receiptLookup.status === "matched" ? receiptLookup.id : null);
  const receiptResolving = $derived(receiptLookup.status === "resolving");
  const matrixEntry = $derived(entrySlugs.has(tool.slug));
  const matrixMode = $derived(matrixEntry && query.get("callers") === "several");
  const infer = $derived(preferred === null && offered.length > 1 ? fileObj : undefined);
  // A refresh can rebuild the same ordered list. Repeating inference would unmount the form and lose edits.
  const inferKey = $derived(infer && JSON.stringify([fileInferenceKey(infer), tool.slug, offered]));
  let inferred = $state.raw<{ key: string; op?: string }>();
  // The linked file picks the operation, so a form shown before the Library loads would be replaced and lose edits.
  const awaitingFile = $derived(
    Boolean(fileSlug) && preferred === null && offered.length > 1 && !library && !inferred && catalog.loading()
  );
  const inferring = $derived(inferKey !== undefined && inferred?.key !== inferKey);
  const selected = $derived(
    preferred === null ? ((inferKey && inferred?.op) ?? offered[0]) : offered.find((name) => name === preferred)
  );

  $effect(() => {
    const key = inferKey;
    const { file, ops, slug } = untrack(() => ({ file: infer, ops: offered, slug: tool.slug }));
    if (key === undefined || !file) return;
    const inference = new AbortController();
    void opForFiles(ops, [file], inference.signal, slug).then((op) => {
      if (!inference.signal.aborted) inferred = { key, op };
    });
    return () => inference.abort();
  });

  async function load() {
    failure = false;
    try {
      operations = (await readOperations(scope.signal)).ops;
    } catch {
      if (!scope.signal.aborted) failure = true;
    }
  }

  onMount(() => {
    void load();
    return () => scope.abort();
  });
</script>

{#if linkAmbiguous}
  <p role="alert">{text.linkAmbiguous}</p>
  <a class="back" href={href()}>{message("next.ui.tools.toolsPage.back-to-tool-options")}</a>
{:else if tool.slug === "gene" && openViewer && receiptSlug === null && (!preferred || preferred === "lookup/gene")}
  {#if (!personSlug && !fileSlug) || library !== undefined}
    {#key `${route}:${person ?? ""}:${file ?? ""}`}<GenePage {library} {person} {file} {openViewer} />{/key}
  {:else}
    <p role="status">{message("next.ui.tools.toolsPage.loading-the-operation-catalog")}</p>
  {/if}
{:else if failure}
  <p role="alert">{message("next.ui.tools.toolsPage.could-not-reach-the-operation-catalog")}</p>
  <button type="button" class="ui-button" onclick={load}>{message("next.ui.tools.toolsPage.try-again")}</button>
{:else if !operations || receiptResolving || inferring}
  <p role="status">{message("next.ui.tools.toolsPage.loading-the-operation-catalog")}</p>
{:else if receiptAmbiguous}
  <a class="back" href={href(selected)}>{message("next.ui.tools.toolsPage.back-to-tool-options")}</a>
  <p role="alert">{text.jobAmbiguous}</p>
{:else if matrixMode && receipt === null}
  <a class="back" href={href(selected)}>{message("next.callers.back")}</a>
  {#key route}
    <CallerMatrix {route} {available} {library} {person} {file} {batch} confirm={confirmBatch} />
  {/key}
{:else if !selected}
  <p>
    {preferred
      ? message("next.ui.tools.toolsPage.the-connected-server-does-not-offer", {
          preferred: operationLabel(
            preferred,
            preferred === "qc/coverage" && tool.slug === "coverage-sample" ? "quick" : undefined
          ),
        })
      : message("next.ui.tools.toolsPage.the-connected-server-does-not-offer-2", {
          value1: formatList(
            ops.map((op) =>
              operationLabel(op, op === "qc/coverage" && tool.slug === "coverage-sample" ? "quick" : undefined)
            )
          ),
        })}
  </p>
  {#if offered.length}<a class="ui-button" data-size="small" href={href()}>
      {message("next.ui.tools.toolsPage.choose-an-available-operation")}
    </a>
  {:else}<p>{message("next.ui.tools.toolsPage.try-classic-or-update-the-cli")}</p>{/if}
{:else if receipt !== null}
  <a class="back" href={href(selected)}>{message("next.ui.tools.toolsPage.back-to-tool-options")}</a>
  {#if /^[A-Za-z0-9-]{1,64}$/.test(receipt)}
    {#key route}<JobReceipt id={receipt} op={selected} api={jobsApi} {openViewer} reader />{/key}
  {:else}<p role="alert">{message("next.ui.tools.toolsPage.this-is-not-a-valid-job")}</p>{/if}
{:else}
  {#if matrixEntry}
    <a class="ui-button" href={href(selected, true)}>{message("next.callers.mode")}</a>
  {/if}
  {#if toolOps.length > 1}
    <div class="operation">
      <ModeChooser
        segmented={compactRecipes.has(selected)}
        label={tool.slug === "scores"
          ? message("next.recipe.annotationMode")
          : tool.slug === "convert-format" || tool.slug === "mtdna"
            ? message("next.recipe.outputMode")
            : message("next.recipe.operation")}
        value={selected}
        options={toolOps.map((op) => {
          const baseLabel =
            tool.slug === "scores" && op === scoresOp
              ? message("next.recipe.combineScores")
              : (operationLabels[op] ?? recipeFor(op, tool.slug)?.action ?? operationLabel(op));
          const restricted = disallowedForOperation(op, useType()).some((item) => item.status === "disallowed");
          return {
            value: op,
            label: restricted ? `${baseLabel} · ${message("next.policy.unavailableTag")}` : baseLabel,
            disabled: !available.has(op),
          };
        })}
        change={(op: string) => navigate(href(op))}
      />
    </div>
  {/if}
  {#if awaitingFile}
    <p role="status">{message("next.ui.tools.toolsPage.loading-the-operation-catalog")}</p>
  {:else}
    {#key `${route}/${selected}`}
      <ToolForm
        op={selected}
        slug={tool.slug}
        {library}
        {jobsApi}
        {person}
        {file}
        {linkedFiles}
        repair={query.get("repair")}
        selector={query.get("selector")}
        {moreLabel}
        {displayedIntroduction}
        {onEdited}
        {onSubmitted}
      />
    {/key}
  {/if}
{/if}

<style>
  .operation {
    display: flex;
    gap: 8px;
    align-items: center;
    font-weight: 600;
    margin-bottom: 12px;
  }
</style>
