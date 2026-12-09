<script lang="ts">
  import { toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
  import ExternalLink from "../../ExternalLink.svelte";
  import ExamplePanel from "../../ExamplePanel.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<aside class="v2-sheet v2-sheet__pad v2-section">
  <strong>{message("next.ui.routes.health.before-acting-on-anything-health-related")}</strong>
  <p>
    {message("next.ui.routes.health.wgs-extract-runs-research-tools-on")}
  </p>
</aside>
<section class="v2-section" id="annotation" tabindex="-1">
  <SectionHeading anchor="annotation" title={message("next.ui.routes.health.how-annotation-labels-a-raw-variant")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/annotation">{message("next.ui.routes.health.annotation")}</a>
    {message("next.ui.routes.health.tools-such-as-ensembl-s-variant")}<a
      class="v2-term"
      href="/next/learn/glossary/vep"
    >
      {message("next.ui.routes.health.vep")}
    </a>{message("next.ui.routes.health.compare-each-variant-in-a-vcf")}
    <a class="v2-term" href="/next/learn/glossary/missense">{message("next.ui.routes.health.missense")}</a>
    {message("next.ui.routes.health.variant-swaps-one-amino-acid-in")}
  </p>
</section>
<section class="v2-section" id="clinvar" tabindex="-1">
  <SectionHeading anchor="clinvar" title={message("next.ui.routes.health.reading-clinvar-entries-and-review-stars")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/clinvar">{message("next.ui.routes.health.clinvar")}</a>
    {message("next.ui.routes.health.clinical-variation-database-gathers-lab-interpretations")}<code>0/1</code>{message(
      "next.ui.routes.health.usually-indicates-carrier-status-and-many"
    )}
  </p>
  <p>
    {message("next.ui.routes.health.sparse-or-divided-evidence-earns-a")}<a
      class="v2-term"
      href="/next/learn/glossary/vus"
    >
      {message("next.ui.routes.health.vus")}
    </a>{message("next.ui.routes.health.label-which-guidelines-treat-as-unactionable")}<a
      class="v2-term"
      href="/next/learn/glossary/acmg"
    >
      {message("next.ui.routes.health.acmg")}
    </a>{message("next.ui.routes.health.in-two-ways-the-acmg-secondary")}<a
      class="v2-term"
      href="/next/learn/glossary/amp"
    >
      {message("next.ui.routes.health.amp")}
    </a>{message("next.ui.routes.health.evidence-rules-labs-use-to-classify")}
  </p>
  <figure data-diagram="evidence-ladder" class="v2-diagram">
    <svg
      viewBox="0 0 360 460"
      width="360"
      height="460"
      class="dg-narrow"
      role="img"
      aria-labelledby="v2-diagram-11-title"
      aria-describedby="v2-diagram-11-desc"
      focusable="false"
    >
      <title id="v2-diagram-11-title">{message("next.ui.routes.health.five-clinical-variant-classifications")}</title>
      <desc id="v2-diagram-11-desc">
        {message("next.ui.routes.health.five-equal-size-boxes-list-the")}
      </desc>
      <text x="18" y="27" class="dg-heading">{message("next.ui.routes.health.acmg-amp-classification")}</text>
      <text x="18" y="51" class="dg-muted">
        {message("next.ui.routes.health.evidence-categories-not-a-risk-score")}
      </text>
      <rect x="18" y="72" width="324" height="42" rx="5" class="dg-ramp dg-ramp-0"></rect>
      <text x="32" y="99" class="dg-heading">{message("next.ui.routes.health.benign")}</text>
      <rect x="18" y="125" width="324" height="42" rx="5" class="dg-ramp dg-ramp-1"></rect>
      <text x="32" y="152" class="dg-heading">{message("next.ui.routes.health.likely-benign")}</text>
      <rect x="18" y="178" width="324" height="42" rx="5" class="dg-ramp dg-ramp-2 dg-vus"></rect>
      <text x="32" y="205" class="dg-heading">{message("next.ui.routes.health.vus-uncertain-significance")}</text>
      <rect x="18" y="231" width="324" height="42" rx="5" class="dg-ramp dg-ramp-3"></rect>
      <text x="32" y="258" class="dg-heading">{message("next.ui.routes.health.likely-pathogenic")}</text>
      <rect x="18" y="284" width="324" height="42" rx="5" class="dg-ramp dg-ramp-4"></rect>
      <text x="32" y="311" class="dg-heading">{message("next.ui.routes.health.pathogenic")}</text>
      <text x="18" y="365" class="dg-muted">{message("next.ui.routes.health.condition-and-inheritance-matter")}</text>
      <text x="18" y="384" class="dg-muted">{message("next.ui.routes.health.pathogenic-does-not-mean-you-are")}</text>
      <path d="M18 403 L342 403" class="dg-line"></path>
      <text x="18" y="432" class="dg-heading">{message("next.ui.routes.health.confirm-clinically-before-acting")}</text>
    </svg>
    <svg
      viewBox="0 0 720 290"
      width="720"
      height="290"
      class="dg-wide"
      role="img"
      aria-labelledby="v2-diagram-12-title"
      aria-describedby="v2-diagram-12-desc"
      focusable="false"
    >
      <title id="v2-diagram-12-title">{message("next.ui.routes.health.five-clinical-variant-classifications")}</title>
      <desc id="v2-diagram-12-desc">
        {message("next.ui.routes.health.five-equal-size-boxes-list-the")}
      </desc>
      <text x="18" y="30" class="dg-heading">{message("next.ui.routes.health.acmg-amp-classification")}</text>
      <rect x="18" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-0"></rect>
      <text x="82" y="126" class="dg-center">{message("next.ui.routes.health.benign")}</text>
      <rect x="157" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-1"></rect>
      <text x="221" y="108" class="dg-center">{message("next.ui.routes.health.likely")}</text>
      <text x="221" y="127" class="dg-center">{message("next.ui.routes.health.benign-2")}</text>
      <rect x="296" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-2 dg-vus"></rect>
      <text x="360" y="108" class="dg-center">{message("next.ui.routes.health.vus")}</text>
      <text x="360" y="127" class="dg-center">{message("next.ui.routes.health.uncertain")}</text>
      <text x="360" y="146" class="dg-center">{message("next.ui.routes.health.significance")}</text>
      <rect x="435" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-3"></rect>
      <text x="499" y="108" class="dg-center">{message("next.ui.routes.health.likely")}</text>
      <text x="499" y="127" class="dg-center">{message("next.ui.routes.health.pathogenic-2")}</text>
      <rect x="574" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-4"></rect>
      <text x="638" y="126" class="dg-center">{message("next.ui.routes.health.pathogenic")}</text>
      <text x="18" y="211" class="dg-muted">
        {message("next.ui.routes.health.condition-and-inheritance-matter-these-categories")}
      </text>
      <path d="M18 237 L702 237" class="dg-line"></path>
      <text x="18" y="268" class="dg-heading">{message("next.ui.routes.health.confirm-clinically-before-acting")}</text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.health.illustration")}</strong>
      {message("next.ui.routes.health.classification-describes-a-variant-in-a")}
    </figcaption>
  </figure>
  <ExamplePanel
    id="review-stars-example"
    title={message("next.ui.routes.health.example-review-stars-and-read-support")}
    note="These records are fictional. Review stars describe how a classification was reviewed, not whether a variant is present in your reads."
    disclosure="Compare review stars and evidence"
  >
    <dl>
      <dt>{message("next.ui.routes.health.pathogenic-three-stars-condition-a")}</dt>
      <dd>
        {message("next.ui.routes.health.an-expert-panel-reviewed-the-association")}
      </dd>
      <dt>{message("next.ui.routes.health.conflicting-classifications-one-star-condition-b")}</dt>
      <dd>
        {message("next.ui.routes.health.submitters-supplied-criteria-but-disagreed-check")}
      </dd>
      <dt>{message("next.ui.routes.health.alternate-allele-seen-in-of-reads")}</dt>
      <dd>
        {message("next.ui.routes.health.this-is-evidence-about-how-the")}
      </dd>
    </dl>
    {#snippet actions()}
      <p>
        {message("next.ui.routes.health.compare-the")}
        <a class="v2-link" href="/next/learn/variants/read-support-example">
          {message("next.ui.routes.health.read-support")}
        </a>
        {message("next.ui.routes.health.examples-before-interpreting-a-call")}
      </p>
    {/snippet}
  </ExamplePanel>
</section>
<section class="v2-section" id="frequency" tabindex="-1">
  <SectionHeading anchor="frequency" title={message("next.ui.routes.health.checking-how-common-a-variant-is")} />
  <p>
    {message("next.ui.routes.health.the-genome-aggregation-database")}<a
      class="v2-term"
      href="/next/learn/glossary/gnomad"
    >
      {message("next.ui.routes.health.gnomad")}
    </a>{message("next.ui.routes.health.reports")}
    <a class="v2-term" href="/next/learn/glossary/af">{message("next.ui.routes.health.allele-frequency-af")}</a>
    {message("next.ui.routes.health.across-hundreds-of-thousands-of-people")}
  </p>
</section>
<section class="v2-section" id="scores" tabindex="-1">
  <SectionHeading anchor="scores" title={message("next.ui.routes.health.computational-scores-rank-candidates")} />
  <ul>
    <li>
      {message("next.ui.routes.health.combined-annotation-dependent-depletion")}<a
        class="v2-term"
        href="/next/learn/glossary/cadd"
      >
        {message("next.ui.routes.health.cadd")}
      </a>{message("next.ui.routes.health.scores-genome-wide-changes-a-scaled")}
    </li>
    <li>
      {message("next.ui.routes.health.rare-exome-variant-ensemble-learner")}<a
        class="v2-term"
        href="/next/learn/glossary/revel"
      >
        {message("next.ui.routes.health.revel")}
      </a>{message("next.ui.routes.health.scores-missense-changes-from-to-protein")}
    </li>
    <li>
      <a class="v2-term" href="/next/learn/glossary/spliceai">{message("next.ui.routes.health.spliceai")}</a>{message(
        "next.ui.routes.health.a-deep-learning-model-from-illumina"
      )}
    </li>
  </ul>
  <p>
    {message("next.ui.routes.health.because-many-predictors-draw-on-the")}
  </p>
</section>
<section class="v2-section" id="medicines" tabindex="-1">
  <SectionHeading anchor="medicines" title={message("next.ui.routes.health.genes-that-influence-how-medicines-work")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/pgx">{message("next.ui.routes.health.pharmacogenomics-pgx")}</a>
    {message("next.ui.routes.health.studies-genes-affecting-drug-metabolism-the")}<a
      class="v2-term"
      href="/next/learn/glossary/pharmcat"
    >
      {message("next.ui.routes.health.pharmcat")}
    </a>{message("next.ui.routes.health.links-genotypes-to-clinical-pharmacogenetics-implementation")}
    <a class="v2-term" href="/next/learn/glossary/staralleles">{message("next.ui.routes.health.star-alleles")}</a>
    {message("next.ui.routes.health.like")} <code>CYP2C19*2</code>.
  </p>
  <p>
    {message("next.ui.routes.health.unread-sites-in-a-variant-only")}
    <a class="v2-term" href="/next/learn/glossary/cyp2d6">{message("next.ui.routes.health.cyp2d6")}</a>
    {message("next.ui.routes.health.cytochrome-p450-d6-and-human-leukocyte")}<a
      class="v2-term"
      href="/next/learn/glossary/hla"
    >
      {message("next.ui.routes.health.hla")}
    </a>{message("next.ui.routes.health.loci-require-specialized-callers-and-clinical")}
  </p>
</section>
<section class="v2-section" id="polygenic" tabindex="-1">
  <SectionHeading
    anchor="polygenic"
    title={message("next.ui.routes.health.polygenic-scores-and-population-percentiles")}
  />
  <p>
    {message("next.ui.routes.health.a")}
    <a class="v2-term" href="/next/learn/glossary/pgs">
      {message("next.ui.routes.health.polygenic-score-pgs")}
    </a>{message("next.ui.routes.health.called-a")}
    <a class="v2-term" href="/next/learn/glossary/prs">{message("next.ui.routes.health.polygenic-risk-score-prs")}</a>
    {message("next.ui.routes.health.when-applied-to-disease-sums-small")}
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.health.try-it")} />
  <p>
    {message("next.ui.routes.health.open")}
    <a class="v2-link" href={toolTaskHref("clinvar")}>{message("next.ui.routes.health.clinvar-lookup")}</a>
    {message("next.ui.routes.health.to-compare-a-local-vcf-with")}
    <a class="v2-link" href={toolTaskHref("report")}>{message("next.ui.routes.health.personal-report")}</a>
    {message("next.ui.routes.health.to-see-the-inputs-for-a")}
    <a class="v2-link" href="/next/references/data">{message("next.ui.routes.health.reference-data")}</a>
    {message("next.ui.routes.health.for-installed-clinvar-releases")}
  </p>
  <h2>{message("next.ui.routes.health.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="/next/learn/glossary/annotation">{message("next.ui.routes.health.annotation")}</a><a
      class="v2-link"
      href="/next/learn/glossary/vus"
    >
      {message("next.ui.routes.health.vus")}
    </a><a class="v2-link" href="/next/learn/glossary/gnomad">{message("next.ui.routes.health.gnomad")}</a><a
      class="v2-link"
      href="/next/learn/glossary/acmg"
    >
      {message("next.ui.routes.health.acmg")}
    </a><a class="v2-link" href="/next/learn/glossary/pgs">PGS</a>
  </div>
  <h2>{message("next.ui.routes.health.further-reading")}</h2>
  <p>
    <ExternalLink
      href="https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#clinvar-review-evidence-is-not-sequencing-confidence"
    >
      {message("next.ui.routes.health.clinvar-review-evidence-and-sequencing-confidence")}
    </ExternalLink>
  </p>
</aside>
