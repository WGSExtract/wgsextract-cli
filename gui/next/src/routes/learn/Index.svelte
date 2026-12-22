<script lang="ts">
  import { formatNumber, message } from "../../locale.ts";
  import ExternalLink from "./ExternalLink.svelte";
  import TermLink from "./TermLink.svelte";
  import { lessons } from "./content/lessons.ts";
  import { learnSite } from "./site-mode.ts";
  import { learnHref } from "./routes.ts";

  const site = learnSite();
</script>

<header class={site ? "v2-head" : "heading"}>
  <div class={site ? "v2-head__text" : "learn-heading-text"}>
    <h1 tabindex="-1">{message("next.ui.routes.index.understand-your-genome")}</h1>
    <p class={site ? "v2-head__sub" : "learn-intro"}>
      {message("next.ui.routes.index.eight-short-guides-written-for-curious")}
    </p>
  </div>
  <a class="v2-btn v2-btn--sm" href={learnHref("glossary")}>{message("next.ui.routes.index.glossary")}</a>
</header>
<section class="v2-section">
  <div class="v2-section__head">
    <h2>{message("next.ui.routes.index.genomics-basics")}</h2>
  </div>
  <nav class="v2-lesson-list" aria-label={message("next.ui.routes.index.genomics-basics-lessons")}>
    {#each lessons as lesson, index (lesson.id)}
      <a href={learnHref(lesson.id)}>
        <strong><span class="v2-lesson-list__n">{formatNumber(index + 1)}</span>{message(lesson.title)}</strong>
        <span>{message(lesson.summary)}</span>
        <small>{formatNumber(lesson.duration, { style: "unit", unit: "minute" })}</small>
      </a>
    {/each}
  </nav>
</section>
<aside class="learn-index-note">
  <p><strong>{message("next.ui.routes.index.if-you-aren-t-sure-what")}</strong></p>
  <p>
    {message("next.ui.routes.index.start-with")}
    <a class="v2-link" href="/next/learn/files">{message("next.ui.routes.index.your-file-journey")}</a>{message(
      "next.ui.routes.index.a"
    )}
    <TermLink term="bam" />
    {message("next.ui.routes.index.binary-alignment-map-keeps-all")}
    <TermLink term="align">{message("next.ui.routes.index.aligned")}</TermLink>
    {message("next.ui.routes.index.reads-gb-a-variant-only")}
    <TermLink term="vcf" />
    {message("next.ui.routes.index.variant-call-format-lists-differences-from")}
    <TermLink term="reference">{message("next.ui.routes.index.reference-genome")}</TermLink>
    {message("next.ui.routes.index.a-few-hundred-mb-both-are")}
  </p>
  <p><strong>{message("next.ui.routes.index.going-further")}</strong></p>
  <p>
    {message("next.ui.routes.index.the")}
    <ExternalLink href="https://h600.org/wiki/HomePage">
      {message("next.ui.routes.index.h600-project-wiki")}
    </ExternalLink>
    {message("next.ui.routes.index.is-kept-by-one-of-wgs")}
    <ExternalLink href="https://h600.org/wiki/WGS+Extract">
      {message("next.ui.routes.index.page-on-wgs-extract")}
    </ExternalLink>
    {message("next.ui.routes.index.itself")}
  </p>
</aside>
