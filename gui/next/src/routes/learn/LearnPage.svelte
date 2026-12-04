<script lang="ts">
  import { setContext, tick, type Component } from "svelte";
  import { ChevronLeft, ChevronRight } from "@lucide/svelte";
  import Index from "./Index.svelte";
  import Glossary from "./Glossary.svelte";
  import { lessons } from "./content/lessons.ts";
  import { learnHref, lessonPage } from "./routes.ts";
  import { text } from "./text.ts";
  import "./learn.css";
  import "./diagrams.css";

  let { page, anchor }: { page: string; anchor?: string } = $props();
  const bodies = import.meta.glob<Component>("./content/lessons/*.svelte", { import: "default", eager: true });
  const index = $derived(lessons.findIndex((entry) => entry.id === page));
  const lesson = $derived(lessons[index]);
  const previous = $derived(lessons[index - 1]);
  const next = $derived(lessons[index + 1]);
  const Body = $derived(lesson && bodies[`./content/lessons/${lesson.id}.svelte`]);
  setContext(lessonPage, () => page);
  let root: HTMLDivElement;
  let glossaryQuery = $state("");

  type ReadingPosition = { hash: string; href: string; linkIndex: number; top: number; glossaryQuery: string };

  $effect.pre(() => {
    const id = targetFor(page, anchor);
    const position: ReadingPosition | undefined = history.state?.learnPosition;
    glossaryQuery = position?.hash === location.hash ? position.glossaryQuery : "";
    let active = true;
    void tick().then(() => {
      if (!active) return;
      if (position?.hash === location.hash) {
        const origin = linksTo(position.href)[position.linkIndex];
        (origin ?? target(id))?.focus({ preventScroll: true });
        window.scrollTo(0, position.top);
      } else {
        focusTarget(id);
      }
    });
    return () => { active = false; };
  });

  function targetFor(page: string, anchor?: string) {
    return page === "glossary" ? (anchor ? `term-${anchor}` : "learn-glossary") : anchor;
  }

  function target(id?: string) {
    return (id && root.querySelector<HTMLElement>(`#${CSS.escape(id)}`))
      || (page === "glossary" && root.querySelector<HTMLElement>("#learn-glossary"))
      || root.querySelector<HTMLElement>("h1");
  }

  function focusTarget(id?: string) {
    const element = target(id);
    element?.focus({ preventScroll: true });
    if (element?.id) element.scrollIntoView();
    else window.scrollTo(0, 0);
  }

  function linksTo(href: string) {
    return Array.from(root.querySelectorAll<HTMLAnchorElement>("a[href]"))
      .filter((link) => link.getAttribute("href") === href);
  }

  function handleLink(event: MouseEvent) {
    if (event.defaultPrevented || event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const link = event.target instanceof Element ? event.target.closest("a") : null;
    const href = link?.getAttribute("href");
    if (!link || !href?.startsWith("#")) return;
    if (href === location.hash) {
      event.preventDefault();
      focusTarget(targetFor(page, anchor));
    } else if (root.contains(link)) {
      // The article may no longer be mounted when native history restores scrolling.
      const position: ReadingPosition = {
        hash: location.hash, href, linkIndex: linksTo(href).indexOf(link), top: window.scrollY, glossaryQuery,
      };
      history.replaceState({ ...history.state, learnPosition: position }, "");
    }
  }
</script>

<svelte:document onclick={handleLink} />

<div class="learn" bind:this={root}>
  {#if page === "index" || page === "glossary"}
    <Index />
    <Glossary anchor={page === "glossary" ? anchor : undefined} bind:query={glossaryQuery} />
    <nav class="v2-lesson__nav" aria-label={text.lessonNav}>
      <a class="v2-link" href="#library" rel="prev"><ChevronLeft size={14} aria-hidden="true" />Back to your library</a>
      <a class="v2-link" href={learnHref("dna")} rel="next">Start: DNA &amp; genomes<ChevronRight size={14} aria-hidden="true" /></a>
    </nav>
  {:else if lesson && Body}
    <article>
      <header class="v2-head">
        <div>
          <a class="v2-link v2-small" href={learnHref()}>{text.title}</a>
          <h1 tabindex="-1">{lesson.title}</h1>
          <p class="v2-head__sub">{lesson.intro}</p>
          <p class="v2-small v2-muted">{text.exampleNote}</p>
        </div>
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
