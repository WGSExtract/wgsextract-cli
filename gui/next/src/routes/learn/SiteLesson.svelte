<script lang="ts">
  import { message } from "../../locale.ts";
  import type { Component } from "svelte";
  import { ChevronLeft, ChevronRight } from "@lucide/svelte";
  import TermLink from "./TermLink.svelte";
  import { lessons } from "./content/lessons.ts";
  import { learnHref } from "./routes.ts";
  import { text } from "./text.ts";

  // The website's lesson page: the same header, body and lesson navigation as LearnPage, without app routing.
  let { id, Body }: { id: string; Body: Component } = $props();
  const index = $derived(lessons.findIndex((entry) => entry.id === id));
  const lesson = $derived(lessons[index]);
  const previous = $derived(lessons[index - 1]);
  const next = $derived(lessons[index + 1]);
</script>

<div class="learn">
  {#if lesson}<article class="learn-article">
      <header class="v2-head">
        <div class="v2-head__text">
          <h1 tabindex="-1">{message(lesson.title)}</h1>
          <p class="v2-head__sub">
            {#each lesson.intro as part (part)}{#if typeof part === "string"}{message(part)}{:else}<TermLink
                  term={part[0]}
                >
                  {message(part[1])}
                </TermLink>{/if}{/each}
          </p>
        </div>
        <p class="learn-example-note v2-small v2-muted">{text.exampleNote}</p>
      </header>
      <Body />
      <nav class="v2-lesson__nav" aria-label={text.lessonNav}>
        <a class="v2-link" href={learnHref(previous?.id)} rel="prev">
          <ChevronLeft size={16} aria-hidden="true" />{previous ? message(previous.title) : text.basics}
        </a>
        <span class="v2-small v2-muted">{text.position(index + 1, lessons.length)}</span>
        <a class="v2-link" href={learnHref(next?.id ?? "glossary")} rel="next">
          {next ? text.next(message(next.title)) : text.finish}<ChevronRight size={16} aria-hidden="true" />
        </a>
      </nav>
    </article>{/if}
</div>
