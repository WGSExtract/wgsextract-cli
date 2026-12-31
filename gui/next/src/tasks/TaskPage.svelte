<script lang="ts">
  import { ChevronLeft, Users } from "@lucide/svelte";
  import Avatar from "../components/Avatar.svelte";
  import LibrarySourcePickerDialog from "../components/LibrarySourcePickerDialog.svelte";
  import type { LibrarySourceChoice } from "../components/library-source-picker.ts";
  import { desktopLocation } from "../desktop-location.ts";
  import AllOptions from "../guided/AllOptions.svelte";
  import WgseIcon from "../icons/WgseIcon.svelte";
  import { toolIcon } from "../icons/wgse-icons.ts";
  import { untrack, type Snippet } from "svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import {
    provideTaskSourceNavigation,
    useLibraryCatalog,
    type PreservedToolManualDrafts,
  } from "../library-catalog-context.ts";
  import { message } from "../locale.ts";
  import { currentPath, navigate, routeHref } from "../router.ts";
  import { text } from "../strings.ts";
  import { allOperationsDisallowed } from "../use-type.ts";
  import ToolPanel from "../tools/ToolPanel.svelte";
  import { describe } from "../tools/api.ts";
  import { fileInferenceKey, primaryInputs, sourceFormats, sourcePath } from "../tools/context.ts";
  import type { TaskHeading } from "./guided-state.ts";
  import HealthGate from "./HealthGate.svelte";
  import { healthTasks } from "./health.svelte.ts";
  import { taskById, type TaskPageKind } from "./registry.ts";
  import { defaultTool, geneHref, taskHref, tasksHref } from "./routes.ts";
  import { inferenceFilesForTask, partForFiles, taskParts, type ToolContext } from "./task-tools.ts";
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
  const { remote, useType } = desktopLocation();
  const task = $derived(taskById(id));
  const parts = $derived(task ? taskParts(task) : []);
  const requested = $derived(forcedTool ?? query.get("tool"));
  const preselected = $derived(person?.files.find((file) => file.id === fileId));
  const catalog = useLibraryCatalog();
  const unassignedFile = $derived(
    !person && personSlug === "unassigned" && fileId
      ? catalog.unassigned().find((file) => file.id === fileId)
      : undefined
  );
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
      (guidedKind === "cfasta" &&
        (!requested || requested === "consensus-fasta") &&
        (!requestedOp || requestedOp === "consensus/cfasta"))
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
      ? inferenceFilesForTask({
          fileSlug,
          fileId,
          person,
          personSlug,
          unassigned: catalog.unassigned(),
        })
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
  let headerPickerOpen = $state(false);
  let reportedFormats = $state<readonly string[] | undefined>(undefined);
  let probedFormats = $state<readonly string[] | undefined>(undefined);
  let manualDraftsGetter: (() => PreservedToolManualDrafts | undefined) | undefined;
  let sameRoutePickHandler: ((choice: LibrarySourceChoice) => void) | undefined;
  let pendingManualDrafts: PreservedToolManualDrafts | undefined;
  let lastTaskId: string | undefined;

  const headerOps = $derived(requestedOp ? [requestedOp] : active ? active.ops : []);

  $effect(() => {
    const currentTaskId = task?.id;
    if (lastTaskId !== undefined && lastTaskId !== currentTaskId) {
      pendingManualDrafts = undefined;
    }
    lastTaskId = currentTaskId;
  });

  $effect(() => {
    const opsToProbe = headerOps;
    const needed = (!guidedKind || linkedTool) && Boolean(person) && !remote() && reportedFormats === undefined;
    if (!needed || opsToProbe.length === 0) {
      if (!needed) probedFormats = undefined;
      return;
    }
    const scope = new AbortController();
    void Promise.allSettled(opsToProbe.map((op) => describe(op, scope.signal))).then((results) => {
      if (scope.signal.aborted) return;
      const formats: string[] = [];
      for (const result of results) {
        if (result.status !== "fulfilled") continue;
        const desc = result.value;
        for (const field of primaryInputs(desc.op, desc.params, active?.tool.slug)) {
          formats.push(...sourceFormats(desc.op, field.name, active?.tool.slug));
        }
      }
      probedFormats = formats;
    });
    return () => scope.abort();
  });

  const resolvedFormats = $derived(reportedFormats ?? probedFormats);
  const taskAcceptedFormats = $derived(new Set((resolvedFormats ?? []).map((format) => format.toUpperCase())));
  const canShowHeaderPicker = $derived(
    !remote() &&
      Boolean(person) &&
      (catalog.people().length > 0 || catalog.unassigned().length > 0) &&
      taskAcceptedFormats.size > 0
  );

  function acceptsForTask(file: GenomeFile) {
    return taskAcceptedFormats.has(file.tag.toUpperCase());
  }

  function selectTaskSource(choice: LibrarySourceChoice) {
    if (!task) return;
    if (guidedKind && !linkedTool) {
      navigate(taskHref(task.id, { person: choice.person, file: choice.file }));
      return;
    }
    const nextOptions = { person: choice.person, file: choice.file };
    const slug = active?.tool.slug;
    const target =
      forcedTool === "gene" && !requestedOp
        ? geneHref(nextOptions)
        : taskHref(task.id, {
            ...nextOptions,
            tool: slug && slug !== defaultTool(task, nextOptions) ? slug : undefined,
            op: requestedOp ?? undefined,
            selector: requestedSelector ?? undefined,
            callers: query.get("callers") ?? undefined,
          });
    if (routeHref(target) === currentPath()) {
      sameRoutePickHandler?.(choice);
      return;
    }
    pendingManualDrafts = manualDraftsGetter?.();
    navigate(target);
  }

  provideTaskSourceNavigation({
    taskId: () => task?.id ?? id,
    unassignedFilePath: () => (unassignedFile ? sourcePath(unassignedFile) : undefined),
    selectSource: selectTaskSource,
    setPrimaryFormats: (formats) => {
      reportedFormats = formats;
    },
    registerManualDrafts: (getter) => {
      manualDraftsGetter = getter;
    },
    consumeManualDrafts: (op, slug) => {
      if (!pendingManualDrafts || pendingManualDrafts.op !== op || pendingManualDrafts.slug !== slug) return undefined;
      const saved = { drafts: { ...pendingManualDrafts.drafts }, mode: pendingManualDrafts.mode };
      pendingManualDrafts = undefined;
      return saved;
    },
    registerSameRoutePick: (handler) => {
      sameRoutePickHandler = handler;
    },
  });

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

{#snippet header(heading: string, description?: string, actions?: Snippet, showAvatar = true)}
  <header class="heading">
    <div>
      {#if person}
        <a class="back task-back" href={tasksHref(person)}>
          <ChevronLeft size={16} aria-hidden="true" />{t.backToTasks}
        </a>
      {/if}
      <div class="task-heading-title">
        {#if person && showAvatar}<Avatar {person} size={64} class="task-avatar" />{/if}
        <h1 id={headingId} tabindex="-1">{heading}</h1>
      </div>
      {#if description}<p>{description}</p>{/if}
      {@render actions?.()}
    </div>
  </header>
{/snippet}

{#snippet guidedHeader(heading: string, description: string, actions?: Snippet)}
  {@render header(heading, description, actions, false)}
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
          displayedIntroduction={task?.id === "hirisplex-s" ? task.about : undefined}
          onEdited={() => (edited = inferenceContext)}
          {...tools}
        />
      {/key}
    </article>
  {:else}
    <p role="alert">{message("next.ui.tools.toolsPage.tool-not-found")}</p>
  {/if}
{/snippet}

{#snippet toolPersonSwitcher()}
  {#if person && canShowHeaderPicker}
    <div class="task-person-bar">
      <span class="task-person-identity">
        <Avatar {person} size={64} class="task-person-avatar" />
        <strong>{person.name}</strong>
      </span>
      <button type="button" class="ui-button" data-size="small" onclick={() => (headerPickerOpen = true)}>
        <Users size={16} aria-hidden="true" />
        {message("next.ui.guided.sourceField.change-person-or-file")}
      </button>
    </div>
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
    <p role="status">
      {ambiguous
        ? text.linkAmbiguous
        : catalog.truncated()
          ? message("next.library.limit.notListed")
          : text.personUnavailable}
    </p>
    <a class="back" href={taskHref(task.id)}>{text.useDifferentFile}</a>
  {/if}
{:else if guidedKind}
  <!-- A link to one of the task's tools opens the full form on its own; the guided page is one click away. -->
  {#if linkedTool}
    {@render header(task.name, task.about, toolPersonSwitcher, !canShowHeaderPicker)}
    <a class="back" href={taskHref(task.id, { personSegment: personSlug, fileSegment: fileSlug })}>{t.fewerOptions}</a>
    <div class="linked-options">
      {#key route}<AllOptions open scrollOnMount>{@render toolArea()}</AllOptions>{/key}
    </div>
  {:else}
    {@render guided(guidedKind, guidedHeader)}
  {/if}
{:else}
  {@render header(task.name, task.about, toolPersonSwitcher, !canShowHeaderPicker)}
  {@render toolArea()}
{/if}

{#if (!guidedKind || linkedTool) && person && canShowHeaderPicker}
  <LibrarySourcePickerDialog
    bind:open={headerPickerOpen}
    accepts={acceptsForTask}
    allowNeedsFix
    selectedPersonId={person.id}
    selectedPath={preselected ? sourcePath(preselected) : undefined}
    onSelect={selectTaskSource}
  />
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
  .task-person-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-2) var(--sp-3);
    margin-block-start: var(--sp-2);
  }
  .task-person-identity {
    display: inline-flex;
    align-items: center;
    gap: var(--sp-2);
  }
  .task-person-identity :global(.task-person-avatar) {
    width: 28px;
    height: 28px;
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
