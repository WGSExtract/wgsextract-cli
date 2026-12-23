<script lang="ts">
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import { message } from "../locale.ts";
  const catalog = useLibraryCatalog();
  import StateNotice from "../components/StateNotice.svelte";
  import BatchTasks from "../batch/BatchTasks.svelte";
  import type { BatchPlan } from "../batch/plan.ts";
  import type { createBatchRun } from "../batch/run.svelte.ts";
  import type { ResolvedAppRoute } from "../app-routing.ts";
  import LazyView from "../LazyView.svelte";
  import { makeLazy } from "../route-loaders.ts";
  import type { ParsedRoute } from "../router.ts";
  import { text } from "../strings.ts";
  import type { GuidedState, TaskHeading } from "./guided-state.ts";
  import type { TaskPageKind } from "./registry.ts";
  import { tasksHref } from "./routes.ts";
  import { taskText } from "./text.ts";
  import type { ToolContext } from "./task-tools.ts";
  import TaskPage from "./TaskPage.svelte";
  import TasksPage from "./TasksPage.svelte";

  const AncestryView = makeLazy(() => import("../guided/Ancestry.svelte"));
  const ConvertView = makeLazy(() => import("../guided/Convert.svelte"));
  const DnaTestView = makeLazy(() => import("../guided/DnaTest.svelte"));
  const GenomeExportView = makeLazy(() => import("../guided/GenomeExport.svelte"));
  const HirisPlexView = makeLazy(() => import("../guided/HirisPlex.svelte"));

  // The Tasks page, a task page or the Gene page, from the app's resolved route.
  let {
    route,
    parsed,
    resolved,
    loading,
    tools,
    guided,
    batch,
    batchRequest,
    confirmAnalysis,
  }: {
    route: string;
    parsed: ParsedRoute;
    resolved: ResolvedAppRoute;
    loading: boolean;
    tools: ToolContext;
    guided: GuidedState;
    batch: ReturnType<typeof createBatchRun>;
    batchRequest: number;
    confirmAnalysis?: (plan: BatchPlan, opener: HTMLElement) => void;
  } = $props();
  const section = $derived(parsed.task ?? (parsed.gene ? { id: "gene", ...parsed.gene } : undefined));
</script>

{#snippet guidedPage(kind: Exclude<TaskPageKind, "tools">, header: TaskHeading)}
  {#if kind === "dna-test"}
    {#key resolved.dnaFormKey}
      <LazyView loader={DnaTestView} loadingLabel={text.loading}>
        {#snippet children(DnaTest)}
          <DnaTest
            {header}
            person={resolved.taskPerson}
            fileId={resolved.taskFile}
            formKey={resolved.dnaFormKey}
            sources={guided.dnaSources}
            submissions={guided.dnaSubmissions}
            api={guided.api}
            demo={guided.demo}
          />
        {/snippet}
      </LazyView>
    {/key}
  {:else if kind === "convert"}
    {#key parsed.path}
      <LazyView loader={ConvertView} loadingLabel={text.loading}>
        {#snippet children(Convert)}
          <Convert
            {header}
            person={resolved.taskPerson}
            fileId={resolved.taskFile}
            submissions={guided.conversions}
            followUps={guided.conversionFollowUps}
            trackConversion={guided.trackConversion}
            installed={guided.installed}
            historyRevision={guided.historyRevision}
          />
        {/snippet}
      </LazyView>
    {/key}
  {:else if kind === "yfull" || kind === "cfasta"}
    {#key parsed.path}
      <LazyView loader={GenomeExportView} loadingLabel={text.loading}>
        {#snippet children(GenomeExport)}
          <GenomeExport
            {kind}
            {header}
            person={resolved.taskPerson}
            fileId={resolved.taskFile}
            runs={guided.exportRuns}
            installed={guided.installed}
            historyRevision={guided.historyRevision}
          />
        {/snippet}
      </LazyView>
    {/key}
  {:else if kind === "hirisplex-s"}
    {#key parsed.path}
      <LazyView loader={HirisPlexView} loadingLabel={text.loading}>
        {#snippet children(HirisPlex)}
          <HirisPlex
            {header}
            person={resolved.taskPerson}
            fileId={resolved.taskFile}
            installed={guided.installed}
            historyRevision={guided.historyRevision}
            submissions={guided.hirisplexSubmissions}
          />
        {/snippet}
      </LazyView>
    {/key}
  {:else}
    {#key parsed.path}
      <LazyView loader={AncestryView} loadingLabel={text.loading}>
        {#snippet children(Ancestry)}
          <Ancestry
            {header}
            person={resolved.taskPerson}
            fileId={resolved.taskFile}
            runs={guided.ancestryRuns}
            installed={guided.installed}
            historyRevision={guided.historyRevision}
          />
        {/snippet}
      </LazyView>
    {/key}
  {/if}
{/snippet}

{#if section}
  <TaskPage
    {route}
    {...section}
    query={parsed.query}
    person={resolved.taskPerson}
    fileId={resolved.taskFile}
    ambiguous={resolved.taskAmbiguous}
    {loading}
    forcedTool={parsed.gene ? "gene" : undefined}
    {tools}
    guided={guidedPage}
  />
{:else if parsed.tasks?.personSlug && !resolved.tasksPerson}
  <div class="heading"><div><h1>{text.allTools}</h1></div></div>
  {#if loading}
    <p role="status">{text.loading}</p>
  {:else}
    <StateNotice
      kind="info"
      title={resolved.personAmbiguous
        ? text.linkAmbiguous
        : catalog.truncated()
          ? message("next.library.limit.notListed")
          : text.personUnavailable}
      announce="status"
    >
      {#snippet actions()}<a class="back" href={tasksHref()}>{taskText.showAll}</a>{/snippet}
    </StateNotice>
  {/if}
{:else}
  <TasksPage person={resolved.tasksPerson}>
    {#snippet batchTasks()}
      {#if confirmAnalysis && tools.library && tools.jobs && !resolved.tasksPerson}
        <BatchTasks
          people={tools.library.people}
          unassigned={tools.library.unassigned}
          jobs={tools.jobs}
          {batch}
          confirm={confirmAnalysis}
          openRequest={parsed.query.get("batch") === "1" ? batchRequest : undefined}
        />
      {/if}
    {/snippet}
  </TasksPage>
{/if}
