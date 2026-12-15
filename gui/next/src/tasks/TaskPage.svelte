<script lang="ts">
  import { ChevronLeft } from "@lucide/svelte";
  import Avatar from "../components/Avatar.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import AllOptions from "../guided/AllOptions.svelte";
  import WgseIcon from "../icons/WgseIcon.svelte";
  import { toolIcon } from "../icons/wgse-icons.ts";
  import { untrack, type Snippet } from "svelte";
  import type { Person } from "../library.ts";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";
  import { allOperationsDisallowed } from "../use-type.ts";
  import ToolPanel from "../tools/ToolPanel.svelte";
  import { fileInferenceKey } from "../tools/context.ts";
  import type { TaskHeading } from "./guided-state.ts";
  import HealthGate from "./HealthGate.svelte";
  import { healthTasks } from "./health.svelte.ts";
  import { taskById, type TaskPageKind } from "./registry.ts";
  import { defaultTool, geneHref, taskHref, tasksHref } from "./routes.ts";
  import { partForFiles, taskParts, type ToolContext } from "./task-tools.ts";
  import { taskText as t } from "./text.ts";

  let {
    route,
    id,
    personSlug,
    fileSlug,
    query,
    person,
    fileId,
    ambiguous,
    loading,
    forcedTool,
    tools,
    guided,
  }: {
    route: string;
    id: string;
    personSlug?: string;
    fileSlug?: string;
    query: URLSearchParams;
    /** The person the route names, once the Library resolves it. */
    person?: Person;
    fileId?: string;
    ambiguous: boolean;
    loading: boolean;
    /** The Gene page's own route always shows the Gene page. */
    forcedTool?: string;
    tools: ToolContext;
    /** The guided page that leads a task, rendered with the app's guided state. */
    guided: Snippet<[Exclude<TaskPageKind, "tools">, TaskHeading]>;
  } = $props();
  const headingId = $props.id();
  const { useType } = desktopLocation();
  const task = $derived(taskById(id));
  const parts = $derived(task ? taskParts(task) : []);
  const requested = $derived(forcedTool ?? query.get("tool"));
  const preselected = $derived(person?.files.find((file) => file.id === fileId));
  const requestedOp = $derived(query.get("op"));
  const explicit = $derived(
    requested
      ? parts.find(({ tool }) => tool.slug === requested)
      : parts.find(({ ops }) => requestedOp && ops.includes(requestedOp))
  );
  const requestedSelector = $derived(query.get("selector"));
  const guidedKind = $derived(task && task.page !== "tools" ? task.page : undefined);
  const guidedExportLink = $derived(
    (guidedKind === "yfull" &&
      (!requested || requested === "yfull") &&
      (!requestedOp || requestedOp === "reads/extract") &&
      (!requestedSelector || requestedSelector === "ymt")) ||
      (guidedKind === "dfasta" &&
        (!requested || requested === "diploid-consensus") &&
        (!requestedOp || requestedOp === "consensus/dfasta"))
  );
  const linkedTool = $derived(
    Boolean(query.get("receipt") || query.get("callers") || (!guidedExportLink && (requested || requestedOp)))
  );
  const infer = $derived(
    !requested &&
      !explicit &&
      parts.length > 1 &&
      (!guidedKind || linkedTool) &&
      (!task?.health || healthTasks.acknowledged)
      ? fileSlug
        ? preselected && [preselected]
        : person?.files
      : undefined
  );
  const inferKey = $derived(infer?.length ? JSON.stringify(infer.map(fileInferenceKey)) : undefined);
  const inferenceContext = $derived({ route, parts });
  let inferred = $state.raw<{ context: typeof inferenceContext; part?: (typeof parts)[number] }>();
  let edited = $state.raw<typeof inferenceContext>();
  const inferredHere = $derived(inferred?.context === inferenceContext ? inferred : undefined);
  const waitingForPart = $derived(inferKey !== undefined && !inferredHere && edited !== inferenceContext);
  const active = $derived(explicit ?? (requested ? undefined : (inferredHere?.part ?? parts[0])));

  $effect(() => {
    const key = inferKey;
    const files = untrack(() => infer);
    if (key === undefined || !files) return;
    const context = inferenceContext;
    const scope = new AbortController();
    void partForFiles(context.parts, files, scope.signal).then((part) => {
      if (!scope.signal.aborted && edited !== context) inferred = { context, part };
    });
    return () => scope.abort();
  });
  const missingPerson = $derived(
    Boolean(guidedKind) && ((Boolean(personSlug) && personSlug !== "unassigned" && !person) || ambiguous)
  );

  function partHref(slug: string, op?: string, matrix = false) {
    const segments = { personSegment: personSlug, fileSegment: fileSlug };
    if (slug === "gene" && !op && !matrix) return geneHref(segments);
    if (!task) return tasksHref();
    const keepSelector = slug === active?.tool.slug && (op === requestedOp || (!requestedOp && op === active?.ops[0]));
    return taskHref(task.id, {
      ...segments,
      tool: slug === defaultTool(task, segments) ? undefined : slug,
      op,
      selector: keepSelector ? query.get("selector") : undefined,
      callers: matrix ? "several" : undefined,
    });
  }
</script>

{#snippet header(heading: string, description?: string, actions?: Snippet)}
  <header class="heading">
    <div>
      {#if person}
        <a class="back task-back" href={tasksHref(person)}>
          <ChevronLeft size={16} aria-hidden="true" />{t.backToTasks}
        </a>
      {/if}
      <div class="task-heading-title">
        {#if person}<Avatar {person} size={64} class="task-avatar" />{/if}
        <h1 id={headingId} tabindex="-1">{heading}</h1>
      </div>
      {#if description}<p>{description}</p>{/if}
      {@render actions?.()}
    </div>
  </header>
{/snippet}

{#snippet toolArea()}
  {#if parts.length > 1}
    <nav class="task-parts" aria-label={t.chooseTool}>
      <ul>
        {#each parts as { tool, ops } (tool.slug)}
          {@const icon = toolIcon(tool.slug)}
          {@const restricted = allOperationsDisallowed(ops, useType())}
          <li>
            <a
              href={partHref(tool.slug)}
              aria-current={!waitingForPart && active?.tool.slug === tool.slug ? "page" : undefined}
            >
              {#if icon}<WgseIcon name={icon} size={16} aria-hidden="true" />{/if}{tool.label}{#if restricted}
                <span class="tag" data-kind="plain">{message("next.policy.unavailableTag")}</span>
              {/if}
            </a>
          </li>
        {/each}
      </ul>
    </nav>
  {/if}
  {#if waitingForPart}
    <p role="status">{message("next.ui.tools.toolsPage.loading-the-operation-catalog")}</p>
  {:else if active}
    <article class="task-tool">
      {#key active.tool.slug}
        <ToolPanel
          {route}
          tool={active.tool}
          ops={active.ops}
          {personSlug}
          {fileSlug}
          {query}
          href={(op?: string, matrix?: boolean) => partHref(active.tool.slug, op, matrix)}
          moreLabel={guidedKind ? undefined : t.allOptions}
          onEdited={() => (edited = inferenceContext)}
          {...tools}
        />
      {/key}
    </article>
  {:else}
    <p role="alert">{message("next.ui.tools.toolsPage.tool-not-found")}</p>
  {/if}
{/snippet}

{#if !task}
  {@render header(t.notFound, t.notFoundHelp)}
{:else if task.health && !healthTasks.acknowledged}
  {@render header(task.name, task.about)}
  <HealthGate heading="h2" focusAfter={headingId} />
{:else if missingPerson}
  {@render header(task.name, task.about)}
  {#if loading}
    <p role="status">{text.loading}</p>
  {:else}
    <p role="status">{ambiguous ? text.linkAmbiguous : text.personUnavailable}</p>
    <a class="back" href={taskHref(task.id)}>{text.useDifferentFile}</a>
  {/if}
{:else if guidedKind}
  <!-- A link to one of the task's tools opens the full form on its own; the guided page is one click away. -->
  {#if linkedTool}
    {@render header(task.name, task.about)}
    <a class="back" href={taskHref(task.id, { personSegment: personSlug, fileSegment: fileSlug })}>{t.fewerOptions}</a>
    <div class="linked-options">
      {#key route}<AllOptions open scrollOnMount>{@render toolArea()}</AllOptions>{/key}
    </div>
  {:else}
    {@render guided(guidedKind, header)}
  {/if}
{:else}
  {@render header(task.name, task.about)}
  {@render toolArea()}
{/if}

<style>
  .task-heading-title {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .task-heading-title :global(.task-avatar) {
    width: 28px;
    height: 28px;
    font-size: 12px;
    font-weight: 650;
  }
  .task-parts ul {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    list-style: none;
    margin: 0 0 var(--sp-3);
    padding: 0;
  }
  .task-parts a {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    min-block-size: 32px;
    padding: 4px 12px;
    border: 1px solid var(--c-border-strong);
    border-radius: 999px;
    color: var(--c-text-2);
    text-decoration: none;
  }
  .task-parts a:hover {
    background: var(--c-surface-2);
  }
  .task-parts a[aria-current="page"] {
    color: var(--c-primary-soft-text);
    background: var(--c-primary-soft);
    border-color: transparent;
    font-weight: 650;
  }
  .task-tool {
    min-width: 0;
  }
  .task-back {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .linked-options {
    margin-block-start: var(--sp-4);
  }
  .linked-options :global(.sticky-actions.actionbar) {
    margin-inline: calc(-1 * var(--page-outset));
    padding-inline: var(--page-outset);
    box-shadow: 0 -6px 20px rgb(17 26 46 / 0.07);
  }
  @media (max-width: 800px), (pointer: coarse) {
    .task-back,
    .task-parts a {
      min-block-size: var(--touch-target);
    }
  }
</style>
