<script lang="ts">
  import ExternalLink from "./ExternalLink.svelte";
  import TermLink from "./TermLink.svelte";
  import { lessons } from "./content/lessons.ts";
  import { learnHref } from "./routes.ts";
</script>

<header class="v2-head">
  <div class="v2-head__text">
    <h1 tabindex="-1">Understand your genome</h1>
    <p class="v2-head__sub">
      Eight short guides written for curious readers without a biology background. Start with the first, or jump to the
      one about the file on your screen.
    </p>
  </div>
  <a class="v2-btn v2-btn--sm" href={learnHref("glossary")}>Glossary</a>
</header>
<section class="v2-section">
  <div class="v2-section__head">
    <h2>Genomics basics</h2>
    <span class="v2-small v2-muted">In order, or jump to any one</span>
  </div>
  <nav class="v2-lesson-list" aria-label="Genomics basics lessons">
    {#each lessons as lesson, index (lesson.id)}
      <a href={learnHref(lesson.id)}>
        <strong><span class="v2-lesson-list__n">{index + 1}</span>{lesson.title}</strong>
        <span>{lesson.summary}</span><small>{lesson.duration}</small>
      </a>
    {/each}
  </nav>
</section>
<aside class="v2-sheet v2-sheet__pad learn-index-note">
  <p><strong>If you aren’t sure what kind of file the lab sent</strong></p>
  <p>
    Start with <a class="v2-link" href="#learn/files">Your file journey</a>. A <TermLink term="bam" /> (Binary Alignment Map)
    keeps all <TermLink term="align">aligned</TermLink> reads (~60–100 GB); a variant-only <TermLink term="vcf" /> (Variant
    Call Format) lists differences from the <TermLink term="reference">reference genome</TermLink> (a few hundred MB). Both
    are research files, not clinical diagnoses.
  </p>
  <p><strong>Going further</strong></p>
  <p>
    The <ExternalLink href="https://h600.org/wiki/HomePage">H600 Project wiki</ExternalLink> is kept by one of WGS Extract’s
    creators. It covers testing companies, file formats and genome builds in more detail than these lessons, and has a <ExternalLink
      href="https://h600.org/wiki/WGS+Extract"
    >
      page on WGS Extract
    </ExternalLink> itself.
  </p>
</aside>
