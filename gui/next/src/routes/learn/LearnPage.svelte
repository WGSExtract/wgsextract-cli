<script module lang="ts">
  import { SvelteMap } from "svelte/reactivity";

  const scrollPositions = new SvelteMap<string, number>();
</script>

<script lang="ts">
  import { setContext, tick, untrack, type Component } from "svelte";
  import { ChevronLeft, ChevronRight } from "@lucide/svelte";
  import Index from "./Index.svelte";
  import Glossary from "./Glossary.svelte";
  import TermLink from "./TermLink.svelte";
  import { lessons } from "./content/lessons.ts";
  import { exampleDisclosures, learnHref, lessonPage, type ExampleDisclosures } from "./routes.ts";
  import { text } from "./text.ts";
  import "./learn.css";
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
    scroller: () => HTMLElement;
    backLink: () => HTMLAnchorElement | undefined;
  } = $props();
  const bodies = import.meta.glob<Component>("./content/lessons/*.svelte", { import: "default", eager: true });
  const index = $derived(lessons.findIndex((entry) => entry.id === page));
  const lesson = $derived(lessons[index]);
  const previous = $derived(lessons[index - 1]);
  const next = $derived(lessons[index + 1]);
  const Body = $derived(lesson && bodies[`./content/lessons/${lesson.id}.svelte`]);
  setContext(lessonPage, () => page);
  setContext<ExampleDisclosures>(exampleDisclosures, {
    isOpen: (id) => openExamples.includes(id),
    setOpen: rememberExample,
  });
  let root: HTMLDivElement;
  let glossaryQuery = $state("");
  let openExamples = $state.raw<readonly string[]>([]);
  let previousPage: string | undefined;

  type Visit = { hash: string; id: string; openExamples?: readonly string[] };
  type ReadingPosition = {
    hash: string;
    href: string;
    entryId?: string;
    linkIndex: number;
    top?: number;
    glossaryQuery: string;
    fromShell?: boolean;
  };

  $effect.pre(() => {
    const viewport = scroller();
    const id = targetFor(page, anchor);
    const hash = location.hash;
    const entry: { learnVisit?: Visit; learnPosition?: ReadingPosition } | null = history.state;
    const { learnVisit: knownVisit, learnPosition: savedPosition, ...otherState } = entry ?? {};
    const visit =
      knownVisit?.hash === hash
        ? knownVisit
        : {
            hash,
            id: crypto.getRandomValues(new Uint32Array(2)).join("-"),
            openExamples: previousPage === page ? untrack(() => openExamples) : [],
          };
    const restoring = restoreScroll;
    const position = restoring && savedPosition?.hash === hash ? savedPosition : undefined;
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
      const currentVisit: Visit | undefined = history.state?.learnVisit;
      // On popstate the URL has changed, but native scroll restoration has not run yet.
      if (currentVisit?.id === visit.id || (event?.type === "popstate" && currentVisit?.hash === location.hash)) {
        scrollPositions.set(visit.id, viewport.scrollTop);
      }
    };
    let active = true;
    void tick().then(() => {
      if (!active) return;
      if (position) {
        const origin = position.fromShell ? backLink() : linksTo(position.href, position.entryId)[position.linkIndex];
        (origin ?? target(id))?.focus({ preventScroll: true });
      } else {
        focusTarget(id, !restoring);
      }
      // Native restoration may have been clamped by the outgoing page's height.
      if (lastTop !== undefined) viewport.scrollTop = lastTop;
      rememberScroll();
      viewport.addEventListener("scroll", rememberScroll, { passive: true });
      window.addEventListener("popstate", rememberScroll);
    });
    return () => {
      active = false;
      viewport.removeEventListener("scroll", rememberScroll);
      window.removeEventListener("popstate", rememberScroll);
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
    if (element?.id) element.scrollIntoView();
    else scroller().scrollTop = 0;
  }

  function linksTo(href: string, entryId?: string) {
    const scope = entryId ? root.querySelector(`#${CSS.escape(entryId)}`) : root;
    return Array.from(scope?.querySelectorAll<HTMLAnchorElement>("a[href]") ?? []).filter(
      (link) => link.getAttribute("href") === href
    );
  }

  function updateGlossaryQuery(query: string) {
    glossaryQuery = query;
    const state = history.state;
    const position: ReadingPosition | undefined = state?.learnPosition;
    if (position?.hash === location.hash && position.glossaryQuery !== query) {
      history.replaceState({ ...state, learnPosition: { ...position, glossaryQuery: query } }, "");
    }
  }

  function rememberExample(id: string, open: boolean) {
    const state = history.state;
    const visit: Visit | undefined = state?.learnVisit;
    if (visit?.hash !== location.hash || open === openExamples.includes(id)) return;
    openExamples = open ? [...openExamples, id] : openExamples.filter((entry) => entry !== id);
    history.replaceState({ ...state, learnVisit: { ...visit, openExamples } }, "");
  }

  function handleLink(event: MouseEvent) {
    if (event.defaultPrevented || event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey)
      return;
    const link = event.target instanceof Element ? event.target.closest("a") : null;
    const href = link?.getAttribute("href");
    if (!link || !href?.startsWith("#")) return;
    const fromShell = link === backLink();
    if (href === location.hash) {
      event.preventDefault();
      focusTarget(targetFor(page, anchor));
    } else if (fromShell || root.contains(link)) {
      // The article may no longer be mounted when native history restores scrolling.
      const top = scroller().scrollTop;
      const entryId = link.closest("article[id]")?.id;
      const position: ReadingPosition = {
        hash: location.hash,
        href,
        entryId,
        linkIndex: linksTo(href, entryId).indexOf(link),
        top,
        glossaryQuery,
        fromShell,
      };
      const visit: Visit | undefined = history.state?.learnVisit;
      if (visit) scrollPositions.set(visit.id, top);
      history.replaceState({ ...history.state, learnPosition: position }, "");
    }
  }
</script>

<svelte:document onclick={handleLink} />

<div class="learn" bind:this={root}>
  {#if page === "index" || page === "glossary"}
    <Index />
    <Glossary
      anchor={page === "glossary" ? anchor : undefined}
      showReturn={page === "glossary"}
      bind:query={() => glossaryQuery, updateGlossaryQuery}
    />
    <nav class="v2-lesson__nav" aria-label={text.lessonNav}>
      <a class="v2-link" href="#library" rel="prev"><ChevronLeft size={14} aria-hidden="true" />Back to your library</a>
      <a class="v2-link" href={learnHref("dna")} rel="next">
        Start: DNA &amp; genomes<ChevronRight size={14} aria-hidden="true" />
      </a>
    </nav>
  {:else if lesson && Body}
    <article class="learn-article">
      <header class="v2-head">
        <div class="v2-head__text">
          <h1 tabindex="-1">{lesson.title}</h1>
          <p class="v2-head__sub">
            {#each lesson.intro as part (part)}{#if typeof part === "string"}{part}{:else}<TermLink term={part[0]}>
                  {part[1]}
                </TermLink>{/if}{/each}
          </p>
        </div>
        <p class="learn-example-note v2-small v2-muted">{text.exampleNote}</p>
      </header>
      {#key page}
        <Body />
      {/key}
      <nav class="v2-lesson__nav" aria-label={text.lessonNav}>
        <a class="v2-link" href={learnHref(previous?.id)} rel="prev">
          <ChevronLeft size={14} aria-hidden="true" />{previous?.title ?? text.basics}
        </a>
        <span class="v2-small v2-muted">{text.position(index + 1, lessons.length)}</span>
        <a class="v2-link" href={learnHref(next?.id ?? "glossary")} rel="next">
          {next ? text.next(next.title) : text.finish}<ChevronRight size={14} aria-hidden="true" />
        </a>
      </nav>
    </article>
  {:else}
    <h1 tabindex="-1">{text.missing}</h1>
    <p><a class="v2-link" href={learnHref()}>{text.basics}</a></p>
  {/if}
</div>
