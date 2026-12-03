<script lang="ts">
  import { tick, type Component } from "svelte";
  import { ChevronLeft, ChevronRight } from "@lucide/svelte";
  import Index from "./Index.svelte";
  import Glossary from "./Glossary.svelte";
  import { lessons } from "./content/lessons.ts";
  import { learnHref } from "./routes.ts";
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
  let root: HTMLDivElement;
  let clickedHash = "";
  let first = true;
  $effect(() => {
    const id = targetFor(page, anchor);
    const scroll = first || clickedHash === location.hash;
    // Let the browser restore the previous reading position on Back or Forward.
    first = false;
    clickedHash = "";
    let active = true;
    void tick().then(() => {
      if (active) focusTarget(id, scroll);
    });
    return () => { active = false; };
  });

  function targetFor(page: string, anchor?: string) {
    return page === "glossary" ? (anchor ? `term-${anchor}` : "learn-glossary") : anchor;
  }

  function focusTarget(id: string | undefined, scroll: boolean) {
    const element = (id && root.querySelector<HTMLElement>(`#${CSS.escape(id)}`))
      || root.querySelector<HTMLElement>("h1");
    element?.focus({ preventScroll: true });
    if (!scroll) return;
    if (id && element?.id === id) element.scrollIntoView();
    else window.scrollTo(0, 0);
  }

  function handleLink(event: MouseEvent) {
    if (event.defaultPrevented || event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const href = event.target instanceof Element ? event.target.closest("a")?.getAttribute("href") : null;
    if (!href || !(href === "#learn" || href.startsWith("#learn/"))) return;
    if (href === location.hash) {
      event.preventDefault();
      focusTarget(targetFor(page, anchor), true);
    } else {
      clickedHash = href;
    }
  }
</script>

<svelte:document onclick={handleLink} />

<div class="learn" bind:this={root}>
  {#if page === "index" || page === "glossary"}
    <Index />
    <Glossary anchor={page === "glossary" ? anchor : undefined} />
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
