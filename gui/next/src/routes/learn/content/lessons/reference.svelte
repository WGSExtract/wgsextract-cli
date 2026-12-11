<script lang="ts">
  import { toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
  import ExternalLink from "../../ExternalLink.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="reference" tabindex="-1">
  <SectionHeading anchor="reference" title={message("next.ui.routes.reference.a-shared-coordinate-grid-for-human")} />
  <p>
    {message("next.ui.routes.reference.a")}
    <a class="v2-term" href="/next/learn/glossary/reference">{message("next.ui.routes.reference.reference-genome")}</a>
    {message("next.ui.routes.reference.stores-standard-chromosome-sequences-in-a")}
  </p>
</section>
<section class="v2-section" id="builds" tabindex="-1">
  <SectionHeading
    anchor="builds"
    title={message("next.ui.routes.reference.major-human-assemblies-grch37-grch38-and")}
  />
  <ul>
    <li>
      <a class="v2-term" href="/next/learn/glossary/grch37">{message("next.ui.routes.reference.grch37")}</a>
      {message("next.ui.routes.reference.genome-reference-consortium-human-build-is")} <code>hg19</code>
      {message("next.ui.routes.reference.build-uses-the-same-autosomal-coordinates")}
      <code>chr</code>
      {message("next.ui.routes.reference.prefixes-and-uses-a-different-mitochondrial")}
    </li>
    <li>
      <a class="v2-term" href="/next/learn/glossary/grch38">{message("next.ui.routes.reference.grch38")}</a>
      {message("next.ui.routes.reference.build-closed-hundreds-of-gaps-added")}
    </li>
    <li>
      <a class="v2-term" href="/next/learn/glossary/t2t">{message("next.ui.routes.reference.t2t-chm13")}</a>
      {message("next.ui.routes.reference.telomere-to-telomere-chm13-finished-centromeres")}
    </li>
  </ul>
  <p>
    {message("next.ui.routes.reference.choose-the-assembly-that-matches-the")} <code>1</code>
    {message("next.ui.routes.reference.to")}
    <code>chr1</code>
    {message("next.ui.routes.reference.only-changes-contig-names-it-never")}
  </p>
</section>
<section class="v2-section" id="coordinates" tabindex="-1">
  <SectionHeading
    anchor="coordinates"
    title={message("next.ui.routes.reference.coordinate-shifts-and-based-vs-based")}
  />
  <p>
    {message("next.ui.routes.reference.closing-gaps-between-grch37-and-grch38")}
  </p>
  <p>
    {message("next.ui.routes.reference.formats-also-count-differently-inside-one")}<a
      class="v2-term"
      href="/next/learn/glossary/bed"
    >
      {message("next.ui.routes.reference.bed")}
    </a>{message("next.ui.routes.reference.starts-at-and-stops-before-the")} <code>0 100</code>
    {message("next.ui.routes.reference.equals-vcf-bases")}
  </p>
  <figure data-diagram="reference-builds" class="v2-diagram">
    <svg
      viewBox="0 0 360 440"
      width="360"
      height="440"
      class="dg-narrow"
      role="img"
      aria-labelledby="v2-diagram-9-title"
      aria-describedby="v2-diagram-9-desc"
      focusable="false"
    >
      <title id="v2-diagram-9-title">{message("next.ui.routes.reference.the-same-sequence-can-have-a")}</title>
      <desc id="v2-diagram-9-desc">
        {message("next.ui.routes.reference.two-reference-tracks-show-the-same")}
      </desc>
      <text x="18" y="27" class="dg-heading">
        {message("next.ui.routes.reference.same-gene-different-map-address")}
      </text>
      <text x="18" y="54" class="dg-muted">
        {message("next.ui.routes.reference.example-positions-not-a-real-gene")}
      </text>
      <text x="18" y="89" class="dg-heading">{message("next.ui.routes.reference.grch37")}</text>
      <path d="M18 114 L119 114" class="dg-line"></path>
      <path d="M191 114 L342 114" class="dg-line"></path>
      <rect x="119" y="101" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="155" y="120" class="dg-center">{message("next.ui.routes.reference.gene")}</text>
      <text x="155" y="147" class="dg-center">{message("next.ui.routes.reference.position")}</text>
      <text x="18" y="179" class="dg-heading">{message("next.ui.routes.reference.grch38")}</text>
      <path d="M18 204 L168 204" class="dg-line"></path>
      <path d="M240 204 L342 204" class="dg-line"></path>
      <rect x="168" y="191" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="204" y="210" class="dg-center">{message("next.ui.routes.reference.gene")}</text>
      <text x="204" y="237" class="dg-center">{message("next.ui.routes.reference.position-2")}</text>
      <text x="18" y="273" class="dg-heading">
        {message("next.ui.routes.reference.t2t-resolves-previously-missing-dna")}
      </text>
      <text x="18" y="304" class="">{message("next.ui.routes.reference.older-map")}</text>
      <path d="M124 299 L190 299" class="dg-helix"></path>
      <path d="M190 299 L270 299" class="dg-dashed"></path>
      <path d="M270 299 L342 299" class="dg-helix"></path>
      <text x="230" y="322" class="dg-center dg-muted">{message("next.ui.routes.reference.gap")}</text>
      <text x="18" y="352" class="">{message("next.ui.routes.reference.t2t-chm13")}</text>
      <path d="M124 347 L342 347" class="dg-helix"></path>
      <rect x="190" y="339" width="80" height="16" rx="5" class="dg-series-c"></rect>
      <text x="18" y="394" class="dg-muted">{message("next.ui.routes.reference.match-the-build-of-calls-and")}</text>
      <text x="18" y="413" class="dg-muted">{message("next.ui.routes.reference.v2-adds-a-y-from-another")}</text>
    </svg>
    <svg
      viewBox="0 0 720 330"
      width="720"
      height="330"
      class="dg-wide"
      role="img"
      aria-labelledby="v2-diagram-10-title"
      aria-describedby="v2-diagram-10-desc"
      focusable="false"
    >
      <title id="v2-diagram-10-title">{message("next.ui.routes.reference.the-same-sequence-can-have-a")}</title>
      <desc id="v2-diagram-10-desc">
        {message("next.ui.routes.reference.two-reference-tracks-show-the-same")}
      </desc>
      <text x="18" y="30" class="dg-heading">{message("next.ui.routes.reference.one-gene-two-map-addresses")}</text>
      <text x="386" y="30" class="dg-heading">{message("next.ui.routes.reference.t2t-fills-a-gap")}</text>
      <text x="18" y="73" class="dg-heading">{message("next.ui.routes.reference.grch37")}</text>
      <path d="M18 105 L119 105" class="dg-line"></path>
      <path d="M191 105 L338 105" class="dg-line"></path>
      <rect x="119" y="92" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="155" y="111" class="dg-center">{message("next.ui.routes.reference.gene")}</text>
      <text x="155" y="134" class="dg-center">{message("next.ui.routes.reference.position")}</text>
      <text x="386" y="73" class="dg-heading">{message("next.ui.routes.reference.older-assembly")}</text>
      <path d="M386 105 L468 105" class="dg-helix"></path>
      <path d="M554 105 L702 105" class="dg-helix"></path>
      <path d="M468 105 L554 105" class="dg-dashed"></path>
      <text x="511" y="134" class="dg-center dg-muted">{message("next.ui.routes.reference.gap")}</text>
      <text x="18" y="174" class="dg-heading">{message("next.ui.routes.reference.grch38")}</text>
      <path d="M18 206 L168 206" class="dg-line"></path>
      <path d="M240 206 L338 206" class="dg-line"></path>
      <rect x="168" y="193" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="204" y="212" class="dg-center">{message("next.ui.routes.reference.gene")}</text>
      <text x="204" y="235" class="dg-center">{message("next.ui.routes.reference.position-2")}</text>
      <text x="386" y="174" class="dg-heading">{message("next.ui.routes.reference.t2t-chm13")}</text>
      <path d="M386 206 L468 206" class="dg-helix"></path>
      <path d="M554 206 L702 206" class="dg-helix"></path>
      <rect x="468" y="198" width="86" height="16" rx="5" class="dg-series-c"></rect>
      <text x="18" y="283" class="dg-muted">{message("next.ui.routes.reference.illustrative-coordinates")}</text>
      <text x="18" y="302" class="dg-muted">
        {message("next.ui.routes.reference.real-mappings-vary-with-the-sequence")}
      </text>
      <text x="386" y="283" class="dg-muted">{message("next.ui.routes.reference.match-the-build-of-calls-and")}</text>
      <text x="386" y="302" class="dg-muted">{message("next.ui.routes.reference.v2-adds-a-y-from-another")}</text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.reference.illustration")}</strong>
      {message("next.ui.routes.reference.every-coordinate-belongs-to-a-specific")}
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="liftover" tabindex="-1">
  <SectionHeading
    anchor="liftover"
    title={message("next.ui.routes.reference.coordinate-liftover-versus-realigning-the-reads")}
  />
  <p>
    <a class="v2-term" href="/next/learn/glossary/liftover">{message("next.ui.routes.reference.liftover")}</a>
    {message("next.ui.routes.reference.translates-vcf-or-chip-coordinates-between")}
    <a class="v2-term" href="/next/learn/glossary/chain">{message("next.ui.routes.reference.chain-file")}</a>{message(
      "next.ui.routes.reference.but-sites-in-reworked-patches-can"
    )}
  </p>
  <p>
    <strong>{message("next.ui.routes.reference.try-it")}</strong>
    {message("next.ui.routes.reference.open")}
    <a class="v2-link" href={toolTaskHref("realign")}>{message("next.ui.routes.reference.realign")}</a>
    {message("next.ui.routes.reference.to-see-which-target-builds-you")}
  </p>
</section>
<section class="v2-section" id="cram" tabindex="-1">
  <SectionHeading anchor="cram" title={message("next.ui.routes.reference.why-cram-needs-the-exact-reference")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/cram">{message("next.ui.routes.reference.cram")}</a>
    {message("next.ui.routes.reference.omits-bases-matching-the-reference-and")}
  </p>
  <p>
    {message("next.ui.routes.reference.several-distinct-bundles-share-the-grch38")}
    <a class="v2-term" href="/next/learn/glossary/hs38">{message("next.ui.routes.reference.hs38")}</a>,
    <code>hs38d1</code>
    {message("next.ui.routes.reference.needed-by-alex-s-bam-and")} <code>hs38DH</code>{message(
      "next.ui.routes.reference.just-as-grch37-pipelines-use"
    )}
    <a class="v2-term" href="/next/learn/glossary/hs37d5">{message("next.ui.routes.reference.hs37d5")}</a>
    {message("next.ui.routes.reference.gordon-s-bam-each-bundle-adds")}
    <a class="v2-term" href="/next/learn/glossary/decoy">{message("next.ui.routes.reference.decoy")}</a>
    {message("next.ui.routes.reference.contigs-to-catch-stray-reads-record")}
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.reference.try-it-2")} />
  <p>
    {message("next.ui.routes.reference.browse")}
    <a class="v2-link" href="/next/references/genomes?genome=hs38">
      {message("next.ui.routes.reference.reference-data")}
    </a>
    {message("next.ui.routes.reference.to-compare")} <code>hs37d5</code>,
    <code>hs38</code>
    {message("next.ui.routes.reference.and")} <code>hs38d1</code>{message(
      "next.ui.routes.reference.or-see-what-is-needed-to"
    )} <a class="v2-link" href={toolTaskHref("align")}>{message("next.ui.routes.reference.align-fastq-reads")}</a>.
  </p>
  <h2>{message("next.ui.routes.reference.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="/next/learn/glossary/build">{message("next.ui.routes.reference.build")}</a><a
      class="v2-link"
      href="/next/learn/glossary/t2t"
    >
      {message("next.ui.routes.reference.t2t")}
    </a><a class="v2-link" href="/next/learn/glossary/liftover">
      {message("next.ui.routes.reference.liftover")}
    </a><a class="v2-link" href="/next/learn/glossary/chain">{message("next.ui.routes.reference.chain-file-2")}</a>
  </div>
  <h2>{message("next.ui.routes.reference.further-reading")}</h2>
  <p>
    {message("next.ui.routes.reference.the-h600-wiki-s")}
    <ExternalLink href="https://h600.org/wiki/Genome+Build">
      {message("next.ui.routes.reference.genome-build")}
    </ExternalLink>
    {message("next.ui.routes.reference.page-lists-which-build-each-testing")}
  </p>
</aside>
