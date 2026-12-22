<script module lang="ts">
  import { SvelteMap } from "svelte/reactivity";

  const scrollPositions = new SvelteMap<string, number>();
</script>

<script lang="ts">
  import { message } from "../../locale.ts";
  import { setContext, tick, untrack, type Component } from "svelte";
  import { ChevronLeft, ChevronRight } from "@lucide/svelte";
  import LazyView from "../../LazyView.svelte";
  import { makeLazy, type LazyComponent } from "../../route-loaders.ts";
  import Index from "./Index.svelte";
  import Glossary from "./Glossary.svelte";
  import TermLink from "./TermLink.svelte";
  import { lessons } from "./content/lessons.ts";
  import { exampleDisclosures, learnHref, lessonPage, type ExampleDisclosures } from "./routes.ts";
  import { learnHistory, type ReadingPosition } from "./history.ts";
  import { currentPath, isInternalNextHref } from "../../router.ts";
  import { scrollIntoScrollParent } from "../../scroll-into-view.ts";
  import { text } from "./text.ts";
  import "./learn.css";
  import "./app-learn.css";
  import "./diagrams.css";

  let {
    page,
    anchor,
    restoreScroll,
    scroller,
    backLink,
  }: {
    page: string;
    anchor?: string;
    restoreScroll: boolean;
    scroller: () => HTMLElement | undefined;
    backLink: () => HTMLAnchorElement | undefined;
  } = $props();
  const bodyModules = import.meta.glob<{ default: Component }>("./content/lessons/*.svelte");
  const bodyLoaders: Record<string, LazyComponent<Component>> = Object.fromEntries(
    Object.entries(bodyModules).map(([path, factory]) => [path, makeLazy(factory)])
  );
  const index = $derived(lessons.findIndex((entry) => entry.id === page));
  const lesson = $derived(lessons[index]);
  const previous = $derived(lessons[index - 1]);
  const next = $derived(lessons[index + 1]);
  const bodyLoader = $derived(lesson ? bodyLoaders[`./content/lessons/${lesson.id}.svelte`] : undefined);
  setContext(lessonPage, () => page);
  setContext<ExampleDisclosures>(exampleDisclosures, {
    isOpen: (id) => openExamples.includes(id),
    setOpen: rememberExample,
  });
  let root: HTMLDivElement;
  let glossaryQuery = $state("");
  let openExamples = $state.raw<readonly string[]>([]);
  let previousPage: string | undefined;

  $effect.pre(() => {
    let viewport: HTMLElement | undefined;
    const effectiveAnchor =
      anchor || (typeof location !== "undefined" ? location.hash.replace(/^#/, "") || undefined : undefined);
    const id = targetFor(page, effectiveAnchor);
    const path = currentPath();
    const { learnVisit: knownVisit, learnPosition: savedPosition, ...otherState } = learnHistory();
    const visit =
      knownVisit?.path === path
        ? knownVisit
        : {
            path,
            id: crypto.getRandomValues(new Uint32Array(2)).join("-"),
            openExamples: previousPage === page ? untrack(() => openExamples) : [],
          };
    const restoring = restoreScroll;
    const position = restoring && savedPosition?.path === path ? savedPosition : undefined;
    // Keep the link and search for future traversals, but use the departure offset only once.
    if (visit !== knownVisit || (savedPosition && (!position || position.top !== undefined))) {
      history.replaceState(
        {
          ...otherState,
          learnVisit: visit,
          ...(position && { learnPosition: { ...position, top: undefined } }),
        },
        ""
      );
    }
    const lastTop = restoring ? (untrack(() => scrollPositions.get(visit.id)) ?? position?.top) : undefined;
    glossaryQuery = position?.glossaryQuery ?? "";
    // Let the article render its saved height before restoring focus and scroll.
    openExamples = visit.openExamples ?? [];
    previousPage = page;
    const rememberScroll = (event?: Event) => {
      if (!viewport) return;
      const { learnVisit: currentVisit } = learnHistory();
      // On popstate the URL has changed, but native scroll restoration has not run yet.
      if (currentVisit?.id === visit.id || (event?.type === "popstate" && currentVisit?.path === currentPath())) {
        scrollPositions.set(visit.id, viewport.scrollTop);
      }
    };
    let active = true;
    let ready = false;
    const waitForBody =
      bodyLoader && !bodyLoader.current ? bodyLoader.load().catch(() => undefined) : Promise.resolve();
    void waitForBody
      .then(() => tick())
      .then(() => {
        if (!active) return;
        // Read after mount so parent <main bind:this={main}> is bound on preloaded initial visits.
        viewport = scroller();
        if (position) {
          const origin = position.fromShell ? backLink() : linksTo(position.href, position.entryId)[position.linkIndex];
          (origin ?? target(id))?.focus({ preventScroll: true });
        } else {
          focusTarget(id, !restoring);
        }
        // Native restoration may have been clamped by the outgoing page's height.
        if (viewport && lastTop !== undefined) viewport.scrollTop = lastTop;
        ready = true;
        rememberScroll();
        viewport?.addEventListener("scroll", rememberScroll, { passive: true });
        window.addEventListener("popstate", rememberScroll, true);
      });
    return () => {
      active = false;
      if (ready && viewport) scrollPositions.set(visit.id, viewport.scrollTop);
      viewport?.removeEventListener("scroll", rememberScroll);
      window.removeEventListener("popstate", rememberScroll, true);
    };
  });

  function targetFor(page: string, anchor?: string) {
    return page === "glossary" ? (anchor ? `term-${anchor}` : "learn-glossary") : anchor;
  }

  function target(id?: string) {
    return (
      (id && root.querySelector<HTMLElement>(`#${CSS.escape(id)}`)) ||
      (page === "glossary" && root.querySelector<HTMLElement>("#learn-glossary")) ||
      root.querySelector<HTMLElement>("h1")
    );
  }

  function focusTarget(id: string | undefined, scroll = true) {
    const element = target(id);
    element?.focus({ preventScroll: true });
    if (!scroll) return;
    if (element?.id) scrollIntoScrollParent(element, { block: "start" });
    else {
      const viewport = scroller();
      if (viewport) viewport.scrollTop = 0;
    }
  }

  function linksTo(href: string, entryId?: string) {
    const scope = entryId ? root.querySelector(`#${CSS.escape(entryId)}`) : root;
    return Array.from(scope?.querySelectorAll<HTMLAnchorElement>("a[href]") ?? []).filter(
      (link) => link.getAttribute("href") === href
    );
  }

  function updateGlossaryQuery(query: string) {
    glossaryQuery = query;
    const state = learnHistory();
    const position = state.learnPosition;
    if (position?.path === currentPath() && position.glossaryQuery !== query) {
      history.replaceState({ ...state, learnPosition: { ...position, glossaryQuery: query } }, "");
    }
  }

  function rememberExample(id: string, open: boolean) {
    const state = learnHistory();
    const visit = state.learnVisit;
    if (visit?.path !== currentPath() || open === openExamples.includes(id)) return;
    openExamples = open ? [...openExamples, id] : openExamples.filter((entry) => entry !== id);
    history.replaceState({ ...state, learnVisit: { ...visit, openExamples } }, "");
  }

  function handleLink(event: MouseEvent) {
    if (event.defaultPrevented || event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey)
      return;
    const link = event.target instanceof Element ? event.target.closest("a") : null;
    const href = link?.getAttribute("href");
    if (!link || !href || !isInternalNextHref(href)) return;
    const fromShell = link === backLink();
    const here = currentPath();
    if (href === here) {
      event.preventDefault();
      focusTarget(targetFor(page, anchor));
    } else if (fromShell || root.contains(link)) {
      // The article may no longer be mounted when native history restores scrolling.
      const top = scroller()?.scrollTop ?? 0;
      const entryId = link.closest("article[id]")?.id;
      const position: ReadingPosition = {
        path: here,
        href,
        entryId,
        linkIndex: linksTo(href, entryId).indexOf(link),
        top,
        glossaryQuery,
        fromShell,
      };
      const state = learnHistory();
      const visit = state.learnVisit;
      if (visit) scrollPositions.set(visit.id, top);
      history.replaceState({ ...state, learnPosition: position }, "");
    }
  }
</script>

<svelte:document onclickcapture={handleLink} />

<div class="learn" bind:this={root}>
  {#if page === "index" || page === "glossary"}
    <Index />
    <Glossary
      anchor={page === "glossary" ? anchor : undefined}
      showReturn={page === "glossary"}
      bind:query={() => glossaryQuery, updateGlossaryQuery}
    />
    <nav class="v2-lesson__nav" aria-label={text.lessonNav}>
      <a class="v2-link" href="/next/" rel="prev">
        <ChevronLeft size={16} aria-hidden="true" />{message("next.ui.routes.learnPage.back-to-your-library")}
      </a>
      <a class="v2-link" href={learnHref("dna")} rel="next">
        {message("next.ui.routes.learnPage.start-dna-genomes")}<ChevronRight size={16} aria-hidden="true" />
      </a>
    </nav>
  {:else if lesson && bodyLoader}
    <article class="learn-article">
      <header class="heading">
        <div class="learn-heading-text">
          <h1 tabindex="-1">{message(lesson.title)}</h1>
          <p class="learn-intro">
            {#each lesson.intro as part (part)}{#if typeof part === "string"}{message(part)}{:else}<TermLink
                  term={part[0]}
                >
                  {message(part[1])}
                </TermLink>{/if}{/each}
          </p>
        </div>
        <p class="learn-example-note v2-small v2-muted">{text.exampleNote}</p>
      </header>
      {#key page}
        <LazyView loader={bodyLoader}>
          {#snippet children(Body)}
            <Body />
          {/snippet}
        </LazyView>
      {/key}
      <nav class="v2-lesson__nav" aria-label={text.lessonNav}>
        <a class="v2-link" href={learnHref(previous?.id)} rel="prev">
          <ChevronLeft size={16} aria-hidden="true" />{previous ? message(previous.title) : text.basics}
        </a>
        <span class="v2-small v2-muted">{text.position(index + 1, lessons.length)}</span>
        <a class="v2-link" href={learnHref(next?.id ?? "glossary")} rel="next">
          {next ? text.next(message(next.title)) : text.finish}<ChevronRight size={16} aria-hidden="true" />
        </a>
      </nav>
    </article>
  {:else}
    <h1 tabindex="-1">{text.missing}</h1>
    <p><a class="v2-link" href={learnHref()}>{text.basics}</a></p>
  {/if}
</div>
