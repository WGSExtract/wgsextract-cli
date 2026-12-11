<script lang="ts">
  import { toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
  import ExternalLink from "../../ExternalLink.svelte";
  import ExamplePanel from "../../ExamplePanel.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="types" tabindex="-1">
  <SectionHeading anchor="types" title={message("next.ui.routes.variants.from-single-letter-swaps-to-large")} />
  <ul>
    <li>
      {message("next.ui.routes.variants.single-nucleotide-variants")}<a class="v2-term" href="/next/learn/glossary/snv">
        {message("next.ui.routes.variants.snvs")}
      </a>{message("next.ui.routes.variants.swap-one-dna-deoxyribonucleic-acid-base")}<a
        class="v2-term"
        href="/next/learn/glossary/snp"
      >
        {message("next.ui.routes.variants.snps")}
      </a>).
    </li>
    <li>
      {message("next.ui.routes.variants.insertions-and-deletions")}<a class="v2-term" href="/next/learn/glossary/indel">
        {message("next.ui.routes.variants.indels")}
      </a>{message("next.ui.routes.variants.add-or-remove-short-stretches-under")}
    </li>
    <li>
      {message("next.ui.routes.variants.structural-variants")}<a class="v2-term" href="/next/learn/glossary/sv">
        {message("next.ui.routes.variants.svs")}
      </a>{message("next.ui.routes.variants.rearrange-bases-via-deletions-duplications-inversions")}
    </li>
    <li>
      {message("next.ui.routes.variants.copy-number-variants")}<a class="v2-term" href="/next/learn/glossary/cnv">
        {message("next.ui.routes.variants.cnvs")}
      </a>{message("next.ui.routes.variants.delete-or-duplicate-whole-segments-altering")}
    </li>
    <li>
      {message("next.ui.routes.variants.short-tandem-repeats")}<a class="v2-term" href="/next/learn/glossary/str">
        {message("next.ui.routes.variants.strs")}
      </a>{message("next.ui.routes.variants.repeat-motifs-like")} <code>CAG</code>{message(
        "next.ui.routes.variants.long-expansions-outgrow-short-reads-and"
      )}
    </li>
  </ul>
  <p>
    {message("next.ui.routes.variants.catalogued-sites-have-a-reference-snp")}<a
      class="v2-term"
      href="/next/learn/glossary/rsid"
    >
      {message("next.ui.routes.variants.rsid")}
    </a>{message("next.ui.routes.variants.such-as")} <code>rs429358</code>
    {message("next.ui.routes.variants.from-dbsnp-single-nucleotide-polymorphism-database")}
  </p>
</section>
<section class="v2-section" id="genotype" tabindex="-1">
  <SectionHeading anchor="genotype" title={message("next.ui.routes.variants.reading-and-genotypes")} />
  <p>
    {message("next.ui.routes.variants.a")}
    <a class="v2-term" href="/next/learn/glossary/genotype">{message("next.ui.routes.variants.genotype")}</a>
    {message("next.ui.routes.variants.codes-the-reference-allele-as")} <code>0</code>
    {message("next.ui.routes.variants.and-alternate-alleles-as")} <code>1</code>, <code>2</code>
    {message("next.ui.routes.variants.and-so-on-with-reference-a")}
  </p>
  <ul>
    <li><code>0/0</code> {message("next.ui.routes.variants.a-a-homozygous-reference")}</li>
    <li><code>0/1</code> {message("next.ui.routes.variants.a-g-heterozygous-one-of-each")}</li>
    <li><code>1/1</code> {message("next.ui.routes.variants.g-g-homozygous-alternate")}</li>
    <li><code>./.</code> {message("next.ui.routes.variants.uncalled-due-to-missing-or-weak")}</li>
  </ul>
  <p>
    <a class="v2-term" href="/next/learn/glossary/zygosity">{message("next.ui.routes.variants.zygosity")}</a>
    {message("next.ui.routes.variants.states-whether-two-copies-match-or")}
    <a class="v2-term" href="/next/learn/glossary/ploidy">{message("next.ui.routes.variants.ploidy")}</a>
    {message("next.ui.routes.variants.counts-chromosome-copies-at-that-locus")} <code>1</code>{message(
      "next.ui.routes.variants.not"
    )} <code>1/1</code>).
  </p>
  <figure data-diagram="genotypes" class="v2-diagram">
    <svg
      viewBox="0 0 360 480"
      width="360"
      height="480"
      class=""
      role="img"
      aria-labelledby="v2-diagram-7-title"
      aria-describedby="v2-diagram-7-desc"
      focusable="false"
    >
      <title id="v2-diagram-7-title">{message("next.ui.routes.variants.two-chromosome-copies-one-position")}</title>
      <desc id="v2-diagram-7-desc">
        {message("next.ui.routes.variants.at-a-two-copy-site-with")}
      </desc>
      <text x="18" y="27" class="dg-heading">{message("next.ui.routes.variants.two-copies-ref-a-alt-g")}</text>
      <text x="68" y="66" class="dg-center dg-heading">0/0</text>
      <path d="M32 112 L54 112" class="dg-chromosome-line"></path>
      <path d="M82 112 L104 112" class="dg-chromosome-line"></path>
      <rect x="55" y="99" width="26" height="26" rx="5" class="dg-panel"></rect>
      <text x="68" y="118" class="dg-center dg-base">{message("next.ui.routes.variants.a")}</text>
      <path d="M32 142 L54 142" class="dg-chromosome-line"></path>
      <path d="M82 142 L104 142" class="dg-chromosome-line"></path>
      <rect x="55" y="129" width="26" height="26" rx="5" class="dg-panel"></rect>
      <text x="68" y="148" class="dg-center dg-base">{message("next.ui.routes.variants.a")}</text>
      <text x="68" y="180" class="dg-center">{message("next.ui.routes.variants.a-a")}</text>
      <text x="180" y="66" class="dg-center dg-heading">0/1</text>
      <path d="M144 112 L166 112" class="dg-chromosome-line"></path>
      <path d="M194 112 L216 112" class="dg-chromosome-line"></path>
      <rect x="167" y="99" width="26" height="26" rx="5" class="dg-panel"></rect>
      <text x="180" y="118" class="dg-center dg-base">{message("next.ui.routes.variants.a")}</text>
      <path d="M144 142 L166 142" class="dg-chromosome-line"></path>
      <path d="M194 142 L216 142" class="dg-chromosome-line"></path>
      <rect x="167" y="129" width="26" height="26" rx="5" class="dg-highlight"></rect>
      <text x="180" y="148" class="dg-center dg-base">{message("next.ui.routes.variants.g")}</text>
      <text x="180" y="180" class="dg-center">{message("next.ui.routes.variants.a-g")}</text>
      <text x="292" y="66" class="dg-center dg-heading">1/1</text>
      <path d="M256 112 L278 112" class="dg-chromosome-line"></path>
      <path d="M306 112 L328 112" class="dg-chromosome-line"></path>
      <rect x="279" y="99" width="26" height="26" rx="5" class="dg-highlight"></rect>
      <text x="292" y="118" class="dg-center dg-base">{message("next.ui.routes.variants.g")}</text>
      <path d="M256 142 L278 142" class="dg-chromosome-line"></path>
      <path d="M306 142 L328 142" class="dg-chromosome-line"></path>
      <rect x="279" y="129" width="26" height="26" rx="5" class="dg-highlight"></rect>
      <text x="292" y="148" class="dg-center dg-base">{message("next.ui.routes.variants.g")}</text>
      <text x="292" y="180" class="dg-center">{message("next.ui.routes.variants.g-g")}</text>
      <text x="18" y="211" class="dg-muted">{message("next.ui.routes.variants.heterozygous-one-of-each-allele")}</text>
      <text x="18" y="230" class="dg-muted">{message("next.ui.routes.variants.means-no-complete-call-not-a")}</text>
      <text x="18" y="275" class="dg-heading">{message("next.ui.routes.variants.three-small-sequence-changes")}</text>
      <text x="152" y="306" class="dg-center dg-muted">{message("next.ui.routes.variants.reference")}</text>
      <text x="285" y="306" class="dg-center dg-muted">{message("next.ui.routes.variants.changed")}</text>
      <text x="18" y="339" class="">SNV</text>
      <text x="152" y="339" class="dg-center dg-base">{message("next.ui.routes.variants.a-c-t")}</text>
      <text x="220" y="339" class="dg-center dg-muted">→</text>
      <text x="285" y="339" class="dg-center dg-base">{message("next.ui.routes.variants.a-g-t")}</text>
      <text x="18" y="382" class="">{message("next.ui.routes.variants.insertion")}</text>
      <text x="152" y="382" class="dg-center dg-base">{message("next.ui.routes.variants.a-c-t-2")}</text>
      <text x="220" y="382" class="dg-center dg-muted">→</text>
      <text x="285" y="382" class="dg-center dg-base">{message("next.ui.routes.variants.a-c-g-t")}</text>
      <text x="18" y="425" class="">{message("next.ui.routes.variants.deletion")}</text>
      <text x="152" y="425" class="dg-center dg-base">{message("next.ui.routes.variants.a-c-t")}</text>
      <text x="220" y="425" class="dg-center dg-muted">→</text>
      <text x="285" y="425" class="dg-center dg-base">{message("next.ui.routes.variants.a-t")}</text>
      <text x="18" y="466" class="dg-muted">
        {message("next.ui.routes.variants.dashes-show-gaps-in-this-alignment")}
      </text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.variants.illustration")}</strong>
      {message("next.ui.routes.variants.in-a-vcf-genotype-means-ref")}
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="missing" tabindex="-1">
  <SectionHeading anchor="missing" title={message("next.ui.routes.variants.why-an-unlisted-site-in-a")} />
  <p>
    {message("next.ui.routes.variants.if-position-is-absent-from-helen")}<code>0/0</code>{message(
      "next.ui.routes.variants.have-zero-read-coverage-at-that"
    )}
    <a class="v2-term" href="/next/learn/glossary/gvcf">{message("next.ui.routes.variants.gvcf")}</a>
    {message("next.ui.routes.variants.genomic-vcf-nothing-in-her-mb")}
  </p>
  <figure data-diagram="missing-not-reference" class="v2-diagram">
    <svg
      viewBox="0 0 360 410"
      width="360"
      height="410"
      class=""
      role="img"
      aria-labelledby="v2-diagram-8-title"
      aria-describedby="v2-diagram-8-desc"
      focusable="false"
    >
      <title id="v2-diagram-8-title">{message("next.ui.routes.variants.a-missing-vcf-row-is-not")}</title>
      <desc id="v2-diagram-8-desc">
        {message("next.ui.routes.variants.a-simplified-variant-only-vcf-has")}
      </desc>
      <text x="18" y="27" class="dg-heading">{message("next.ui.routes.variants.a-variant-only-vcf")}</text>
      <rect x="18" y="48" width="324" height="136" rx="5" class="dg-panel"></rect>
      <text x="30" y="74" class="dg-muted">{message("next.ui.routes.variants.position")}</text>
      <text x="150" y="74" class="dg-muted">{message("next.ui.routes.variants.ref")}</text>
      <text x="220" y="74" class="dg-muted">{message("next.ui.routes.variants.alt")}</text>
      <text x="287" y="74" class="dg-muted">GT</text>
      <text x="30" y="104" class="dg-base">99</text>
      <text x="150" y="104" class="dg-base">{message("next.ui.routes.variants.c")}</text>
      <text x="220" y="104" class="dg-base">{message("next.ui.routes.variants.t")}</text>
      <text x="287" y="104" class="dg-base">0/1</text>
      <text x="30" y="163" class="dg-base">101</text>
      <text x="150" y="163" class="dg-base">{message("next.ui.routes.variants.g")}</text>
      <text x="220" y="163" class="dg-base">{message("next.ui.routes.variants.a")}</text>
      <text x="287" y="163" class="dg-base">1/1</text>
      <path d="M30 130 L330 130" class="dg-dashed"></path>
      <text x="180" y="212" class="dg-center dg-heading">{message("next.ui.routes.variants.position-has-no-row")}</text>
      <path d="M180 222 L180 243" class="dg-line"></path>
      <path d="M176 238 L180 243 L184 238" class="dg-line"></path>
      <rect x="18" y="252" width="324" height="96" rx="5" class="dg-panel"></rect>
      <text x="30" y="277" class="">{message("next.ui.routes.variants.no-usable-reads")}</text>
      <text x="30" y="296" class="">{message("next.ui.routes.variants.a-call-removed-by-filtering")}</text>
      <text x="30" y="315" class="">{message("next.ui.routes.variants.actually-reference-a-a")}</text>
      <text x="180" y="382" class="dg-center dg-heading">
        {message("next.ui.routes.variants.from-absence-alone-unknown")}
      </text>
      <text x="180" y="403" class="dg-center dg-muted">
        {message("next.ui.routes.variants.do-not-fill-the-gap-with")}
      </text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.variants.illustration")}</strong>
      {message("next.ui.routes.variants.an-absent-vcf-row-has-several")}
    </figcaption>
  </figure>
  <p>
    <strong>{message("next.ui.routes.variants.next")}</strong>
    {message("next.ui.routes.variants.compare-the")}
    <a class="v2-link" href="/next/learn/variants/read-support-example">
      {message("next.ui.routes.variants.read-support-examples")}
    </a>{message("next.ui.routes.variants.an-empty-lookup-does-not-mean")} <code>0/0</code>.
  </p>
</section>
<section class="v2-section" id="confidence" tabindex="-1">
  <SectionHeading anchor="confidence" title={message("next.ui.routes.variants.checking-the-reads-behind-a-call")} />
  <p>
    {message("next.ui.routes.variants.a")} <code>PASS</code>
    {message("next.ui.routes.variants.flag-only-means-routine-caller-thresholds")} <code>0/1</code>
    {message("next.ui.routes.variants.calls-usually-split-reads-near-not")}
  </p>
  <p>
    {message("next.ui.routes.variants.reads-from-repetitive-dna-can-misalign")}
    <a class="v2-term" href="/next/learn/glossary/clinvar">
      {message("next.ui.routes.variants.clinvar")}
    </a>
    {message("next.ui.routes.variants.clinical-variation-database-entries-because-clinvar")}
    <a class="v2-term" href="/next/learn/glossary/denovo">{message("next.ui.routes.variants.de-novo")}</a>
    {message("next.ui.routes.variants.variant-in-reginald-that-neither-gordon")}
  </p>
  <p>
    {message("next.ui.routes.variants.the")}
    <a class="v2-link" href="/next/viewer">{message("next.ui.routes.variants.genome-viewer")}</a>
    {message("next.ui.routes.variants.lays-local-reads-out-under-the")}
    <ExternalLink href="https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#inspect-the-reads">
      {message("next.ui.routes.variants.guide-to-inspecting-reads")}
    </ExternalLink>
    {message("next.ui.routes.variants.explains-these-checks-in-more-detail")}
  </p>
  <ExamplePanel
    id="read-support-example"
    title={message("next.ui.routes.variants.example-three-patterns-in-aligned-reads")}
    note="These invented read patterns illustrate what to inspect. They are not thresholds or results from the viewer."
    disclosure="Compare read patterns"
  >
    <dl>
      <dt>{message("next.ui.routes.variants.only-one-strand")}</dt>
      <dd>
        {message("next.ui.routes.variants.the-alternate-base-appears-in-of")}
      </dd>
      <dt>{message("next.ui.routes.variants.two-plausible-placements")}</dt>
      <dd>
        {message("next.ui.routes.variants.alternate-reads-cluster-in-a-repeat")}
      </dd>
      <dt>{message("next.ui.routes.variants.possible-new-variant")}</dt>
      <dd>
        {message("next.ui.routes.variants.the-child-has-alternate-reads-of")}
      </dd>
    </dl>
    {#snippet actions()}
      <p>
        {message("next.ui.routes.variants.use-the")}
        <a class="v2-link" href="/next/viewer">{message("next.ui.routes.variants.genome-viewer")}</a>
        {message("next.ui.routes.variants.to-inspect-your-own-aligned-reads")}
      </p>
    {/snippet}
  </ExamplePanel>
</section>
<section class="v2-section" id="phasing" tabindex="-1">
  <SectionHeading anchor="phasing" title={message("next.ui.routes.variants.phasing-and-imputation")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/phasing">{message("next.ui.routes.variants.phasing")}</a>
    {message("next.ui.routes.variants.links-variants-onto-individual-parental-chromosomes")} <code>0|1</code>
    {message("next.ui.routes.variants.inside-phase-blocks-built-from-long")}
  </p>
  <p>
    <a class="v2-term" href="/next/learn/glossary/imputation">{message("next.ui.routes.variants.imputation")}</a>
    {message("next.ui.routes.variants.estimates-untyped-common-markers-on-microarrays")}
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.variants.try-it")} />
  <p>
    {message("next.ui.routes.variants.open")}
    <a class="v2-link" href={toolTaskHref("vcf-quality")}>{message("next.ui.routes.variants.vcf-quality")}</a>
    {message("next.ui.routes.variants.for-call-statistics-or")}
    <a class="v2-link" href={toolTaskHref("variant-table")}>{message("next.ui.routes.variants.variant-table")}</a>
    {message("next.ui.routes.variants.to-inspect-the-fields-your-vcf")}
  </p>
  <h2>{message("next.ui.routes.variants.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="/next/learn/glossary/genotype">{message("next.ui.routes.variants.genotype-2")}</a><a
      class="v2-link"
      href="/next/learn/glossary/ploidy"
    >
      {message("next.ui.routes.variants.ploidy-2")}
    </a><a class="v2-link" href="/next/learn/glossary/gq">GQ</a><a class="v2-link" href="/next/learn/glossary/sv">
      SV
    </a><a class="v2-link" href="/next/learn/glossary/imputation">
      {message("next.ui.routes.variants.imputation")}
    </a>
  </div>
</aside>
