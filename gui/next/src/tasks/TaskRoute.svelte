<script lang="ts">
  import type { ResolvedAppRoute } from "../app-routing.ts";
  import Ancestry from "../guided/Ancestry.svelte";
  import Convert from "../guided/Convert.svelte";
  import DnaTest from "../guided/DnaTest.svelte";
  import GenomeExport from "../guided/GenomeExport.svelte";
  import HirisPlex from "../guided/HirisPlex.svelte";
  import type { ParsedRoute } from "../router.ts";
  import { text } from "../strings.ts";
  import type { GuidedState, TaskHeading } from "./guided-state.ts";
  import type { TaskPageKind } from "./registry.ts";
  import { tasksHref } from "./routes.ts";
  import { taskText } from "./text.ts";
  import type { ToolContext } from "./task-tools.ts";
  import TaskPage from "./TaskPage.svelte";
  import TasksPage from "./TasksPage.svelte";

  // The Tasks page, a task page or the Gene page, from the app's resolved route.
  let {
    route,
    parsed,
    resolved,
    loading,
    tools,
    guided,
  }: {
    route: string;
    parsed: ParsedRoute;
    resolved: ResolvedAppRoute;
    loading: boolean;
    tools: ToolContext;
    guided: GuidedState;
  } = $props();
  const section = $derived(parsed.task ?? (parsed.gene ? { id: "gene", ...parsed.gene } : undefined));
</script>

{#snippet guidedPage(kind: Exclude<TaskPageKind, "tools">, header: TaskHeading)}
  {#if kind === "dna-test"}
    {#key resolved.dnaFormKey}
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
    {/key}
  {:else if kind === "convert"}
    {#key parsed.path}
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
    {/key}
  {:else if kind === "yfull" || kind === "dfasta"}
    {#key parsed.path}
      <GenomeExport
        {kind}
        {header}
        person={resolved.taskPerson}
        fileId={resolved.taskFile}
        runs={guided.exportRuns}
        installed={guided.installed}
        historyRevision={guided.historyRevision}
      />
    {/key}
  {:else if kind === "hirisplex-s"}
    {#key parsed.path}
      <HirisPlex
        {header}
        person={resolved.taskPerson}
        fileId={resolved.taskFile}
        installed={guided.installed}
        historyRevision={guided.historyRevision}
        submissions={guided.hirisplexSubmissions}
      />
    {/key}
  {:else}
    {#key parsed.path}
      <Ancestry
        {header}
        person={resolved.taskPerson}
        fileId={resolved.taskFile}
        runs={guided.ancestryRuns}
        installed={guided.installed}
        historyRevision={guided.historyRevision}
      />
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
  <h1>{text.allTools}</h1>
  {#if loading}
    <p role="status">{text.loading}</p>
  {:else}
    <p role="status">{resolved.personAmbiguous ? text.linkAmbiguous : text.personUnavailable}</p>
    <a class="back" href={tasksHref()}>{taskText.showAll}</a>
  {/if}
{:else}
  <TasksPage person={resolved.tasksPerson} />
{/if}
