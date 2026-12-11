<script lang="ts">
  import { taskHref, toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
  import ExternalLink from "../../ExternalLink.svelte";
  import ExamplePanel from "../../ExamplePanel.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="lineage" tabindex="-1">
  <SectionHeading anchor="lineage" title={message("next.ui.routes.ancestry.y-dna-and-mtdna-haplogroups")} />
  <p>
    {message("next.ui.routes.ancestry.a")}
    <a class="v2-term" href="/next/learn/glossary/haplogroup">{message("next.ui.routes.ancestry.haplogroup")}</a>
    {message("next.ui.routes.ancestry.names-a-migration-tree-branch-defined")}<a
      class="v2-term"
      href="/next/learn/glossary/ydna"
    >
      {message("next.ui.routes.ancestry.y-dna")}
    </a>{message("next.ui.routes.ancestry.passes-from-father-to-son-so")} <code>J-ZS241</code>{message(
      "next.ui.routes.ancestry.helen-has-no-y-chromosome-and"
    )}<a class="v2-term" href="/next/learn/glossary/mtdna">
      {message("next.ui.routes.ancestry.mtdna")}
    </a>{message("next.ui.routes.ancestry.passes-from-mother-to-child-through")} <code>K1a1b1a</code>
    {message("next.ui.routes.ancestry.and-gordon-s")}
    <code>H1c</code>
    {message("next.ui.routes.ancestry.stops-with-gordon")}
  </p>
  <p>
    {message("next.ui.routes.ancestry.ten-generations-back-you-have-ancestor")}<a
      class="v2-term"
      href="/next/learn/glossary/ystr"
    >
      {message("next.ui.routes.ancestry.y-strs")}
    </a>{message("next.ui.routes.ancestry.where-short-reads-size-long-repeats")}
    <a class="v2-term" href="/next/learn/glossary/heteroplasmy">{message("next.ui.routes.ancestry.heteroplasmy")}</a>.
  </p>
  <figure data-diagram="inheritance-lines" class="v2-diagram">
    <svg
      viewBox="0 0 360 430"
      width="360"
      height="430"
      class="dg-narrow"
      role="img"
      aria-labelledby="v2-diagram-13-title"
      aria-describedby="v2-diagram-13-desc"
      focusable="false"
    >
      <title id="v2-diagram-13-title">{message("next.ui.routes.ancestry.three-ways-dna-reaches-reginald")}</title>
      <desc id="v2-diagram-13-desc">
        {message("next.ui.routes.ancestry.gordon-mcdonald-reginald-s-father-passes")}
      </desc>
      <text x="18" y="27" class="dg-heading">{message("next.ui.routes.ancestry.the-mcdonald-family")}</text>
      <rect x="18" y="48" width="150" height="69" rx="5" class="dg-panel"></rect>
      <rect x="192" y="48" width="150" height="69" rx="5" class="dg-panel"></rect>
      <text x="30" y="75" class="">{message("next.ui.routes.ancestry.gordon")}</text>
      <text x="30" y="94" class="">{message("next.ui.routes.ancestry.father")}</text>
      <text x="204" y="75" class="">{message("next.ui.routes.ancestry.helen")}</text>
      <text x="204" y="94" class="">{message("next.ui.routes.ancestry.mother")}</text>
      <path d="M91 123 L91 211" class="dg-paternal-line"></path>
      <path d="M267 123 L267 211" class="dg-maternal-line"></path>
      <text x="102" y="150" class="dg-paternal">{message("next.ui.routes.ancestry.y")}</text>
      <text x="102" y="169" class="dg-paternal">{message("next.ui.routes.ancestry.to-sons")}</text>
      <text x="255" y="150" class="dg-maternal dg-end">{message("next.ui.routes.ancestry.mtdna")}</text>
      <text x="255" y="169" class="dg-maternal dg-end">{message("next.ui.routes.ancestry.to-all-children")}</text>
      <path d="M87 204 L91 211 L95 204" class="dg-paternal-line"></path>
      <path d="M263 204 L267 211 L271 204" class="dg-maternal-line"></path>
      <rect x="18" y="220" width="324" height="58" rx="5" class="dg-panel"></rect>
      <text x="180" y="245" class="dg-center dg-heading">{message("next.ui.routes.ancestry.reginald-their-son")}</text>
      <text x="180" y="266" class="dg-center">{message("next.ui.routes.ancestry.y-from-gordon-mtdna-from-helen")}</text>
      <text x="18" y="313" class="dg-heading">
        {message("next.ui.routes.ancestry.autosomes-one-copy-from-each-parent")}
      </text>
      <text x="18" y="342" class="">{message("next.ui.routes.ancestry.from-gordon")}</text>
      <text x="18" y="372" class="">{message("next.ui.routes.ancestry.from-helen")}</text>
      <rect x="138" y="327" width="37" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="138" y="357" width="37" height="18" rx="5" class="dg-series-d"></rect>
      <rect x="177" y="327" width="37" height="18" rx="5" class="dg-series-b"></rect>
      <rect x="177" y="357" width="37" height="18" rx="5" class="dg-series-c"></rect>
      <rect x="216" y="327" width="37" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="216" y="357" width="37" height="18" rx="5" class="dg-series-d"></rect>
      <rect x="255" y="327" width="37" height="18" rx="5" class="dg-series-b"></rect>
      <rect x="255" y="357" width="37" height="18" rx="5" class="dg-series-c"></rect>
      <rect x="294" y="327" width="37" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="294" y="357" width="37" height="18" rx="5" class="dg-series-d"></rect>
      <text x="18" y="402" class="dg-muted">
        {message("next.ui.routes.ancestry.each-copy-mixes-earlier-ancestors")}
      </text>
      <text x="18" y="421" class="dg-muted">
        {message("next.ui.routes.ancestry.the-coloured-blocks-are-illustrative")}
      </text>
    </svg>
    <svg
      viewBox="0 0 720 352"
      width="720"
      height="352"
      class="dg-wide"
      role="img"
      aria-labelledby="v2-diagram-14-title"
      aria-describedby="v2-diagram-14-desc"
      focusable="false"
    >
      <title id="v2-diagram-14-title">{message("next.ui.routes.ancestry.three-ways-dna-reaches-reginald")}</title>
      <desc id="v2-diagram-14-desc">
        {message("next.ui.routes.ancestry.gordon-mcdonald-reginald-s-father-passes")}
      </desc>
      <text x="18" y="30" class="dg-heading">{message("next.ui.routes.ancestry.the-mcdonald-family")}</text>
      <rect x="18" y="57" width="170" height="66" rx="5" class="dg-panel"></rect>
      <text x="103" y="84" class="dg-center dg-heading">{message("next.ui.routes.ancestry.gordon")}</text>
      <text x="103" y="103" class="dg-center dg-heading">{message("next.ui.routes.ancestry.father")}</text>
      <rect x="275" y="57" width="170" height="66" rx="5" class="dg-panel"></rect>
      <text x="360" y="84" class="dg-center dg-heading">{message("next.ui.routes.ancestry.reginald")}</text>
      <text x="360" y="103" class="dg-center dg-heading">{message("next.ui.routes.ancestry.their-son")}</text>
      <rect x="532" y="57" width="170" height="66" rx="5" class="dg-panel"></rect>
      <text x="617" y="84" class="dg-center dg-heading">{message("next.ui.routes.ancestry.helen")}</text>
      <text x="617" y="103" class="dg-center dg-heading">{message("next.ui.routes.ancestry.mother")}</text>
      <path d="M199 103 L264 103" class="dg-paternal-line"></path>
      <path d="M258 99 L264 103 L258 107" class="dg-paternal-line"></path>
      <path d="M521 103 L456 103" class="dg-maternal-line"></path>
      <path d="M462 99 L456 103 L462 107" class="dg-maternal-line"></path>
      <text x="232" y="82" class="dg-center dg-paternal">{message("next.ui.routes.ancestry.y")}</text>
      <text x="489" y="82" class="dg-center dg-maternal">{message("next.ui.routes.ancestry.mtdna")}</text>
      <text x="18" y="151" class="dg-muted">{message("next.ui.routes.ancestry.y-father-to-son-mtdna-mother")}</text>
      <text x="18" y="191" class="dg-heading">{message("next.ui.routes.ancestry.autosomes-from-both-parents")}</text>
      <text x="18" y="224" class="">{message("next.ui.routes.ancestry.from-gordon")}</text>
      <text x="360" y="224" class="dg-center">{message("next.ui.routes.ancestry.reginald-s-two-copies")}</text>
      <text x="702" y="260" class="dg-end">{message("next.ui.routes.ancestry.from-helen")}</text>
      <rect x="18" y="238" width="22" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="291" y="238" width="26" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="584" y="274" width="22" height="18" rx="5" class="dg-series-d"></rect>
      <rect x="291" y="274" width="26" height="18" rx="5" class="dg-series-d"></rect>
      <rect x="42" y="238" width="22" height="18" rx="5" class="dg-series-b"></rect>
      <rect x="319" y="238" width="26" height="18" rx="5" class="dg-series-b"></rect>
      <rect x="608" y="274" width="22" height="18" rx="5" class="dg-series-c"></rect>
      <rect x="319" y="274" width="26" height="18" rx="5" class="dg-series-c"></rect>
      <rect x="66" y="238" width="22" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="347" y="238" width="26" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="632" y="274" width="22" height="18" rx="5" class="dg-series-d"></rect>
      <rect x="347" y="274" width="26" height="18" rx="5" class="dg-series-d"></rect>
      <rect x="90" y="238" width="22" height="18" rx="5" class="dg-series-b"></rect>
      <rect x="375" y="238" width="26" height="18" rx="5" class="dg-series-b"></rect>
      <rect x="656" y="274" width="22" height="18" rx="5" class="dg-series-c"></rect>
      <rect x="375" y="274" width="26" height="18" rx="5" class="dg-series-c"></rect>
      <rect x="114" y="238" width="22" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="403" y="238" width="26" height="18" rx="5" class="dg-series-a"></rect>
      <rect x="680" y="274" width="22" height="18" rx="5" class="dg-series-d"></rect>
      <rect x="403" y="274" width="26" height="18" rx="5" class="dg-series-d"></rect>
      <path d="M148 247 L278 247" class="dg-line"></path>
      <path d="M272 243 L278 247 L272 251" class="dg-line"></path>
      <path d="M573 283 L444 283" class="dg-line"></path>
      <path d="M450 279 L444 283 L450 287" class="dg-line"></path>
      <text x="18" y="332" class="dg-muted">
        {message("next.ui.routes.ancestry.each-transmitted-copy-mixes-earlier-ancestors")}
      </text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.ancestry.fictional-family")}</strong>
      {message("next.ui.routes.ancestry.reginald-inherits-autosomes-from-both-parents")}
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="autosomal" tabindex="-1">
  <SectionHeading anchor="autosomal" title={message("next.ui.routes.ancestry.autosomal-ancestry-percentages")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/admixture">
      {message("next.ui.routes.ancestry.ancestry-proportions")}
    </a>
    {message("next.ui.routes.ancestry.compare-shuffled-markers-across-chromosomes-against")}
    <a class="v2-term" href="/next/learn/glossary/refpop">{message("next.ui.routes.ancestry.reference-populations")}</a>
    {message("next.ui.routes.ancestry.from-cohorts-like-the-human-genome")}<a
      class="v2-term"
      href="/next/learn/glossary/hgdp"
    >
      HGDP
    </a>{message("next.ui.routes.ancestry.and")}
    <a class="v2-term" href="/next/learn/glossary/kg1000">{message("next.ui.routes.ancestry.genomes")}</a>
    {message("next.ui.routes.ancestry.donors")}
  </p>
  <ExamplePanel
    id="reference-panel-example"
    title={message("next.ui.routes.ancestry.example-reading-an-ancestry-interval")}
    note="In this fictional example, a model estimates 52% for its European component (47–57% resampling interval). That describes a match to this reference panel, not an ethnicity."
    disclosure="Compare two reference panels"
  >
    <dl>
      <dt>{message("next.ui.routes.ancestry.within-this-panel")}</dt>
      <dd>{message("next.ui.routes.ancestry.the-range-describes-how-the-estimate")}</dd>
      <dt>{message("next.ui.routes.ancestry.with-a-different-panel")}</dt>
      <dd>
        {message("next.ui.routes.ancestry.a-panel-with-different-donors-might")}
      </dd>
    </dl>
  </ExamplePanel>
</section>
<section class="v2-section" id="relatives" tabindex="-1">
  <SectionHeading anchor="relatives" title={message("next.ui.routes.ancestry.checking-family-ties-across-files-on")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/relatedness">{message("next.ui.routes.ancestry.relatedness")}</a>
    {message("next.ui.routes.ancestry.and-kinship-tools-measure-shared-dna")}
  </p>
</section>
<section class="v2-section" id="limits" tabindex="-1">
  <SectionHeading anchor="limits" title={message("next.ui.routes.ancestry.confidence-ranges-and-reference-gaps")} />
  <p>
    {message("next.ui.routes.ancestry.a")}
    <a class="v2-term" href="/next/learn/glossary/interval">{message("next.ui.routes.ancestry.interval")}</a>
    {message("next.ui.routes.ancestry.measures-how-much-a-percentage-shifts")}
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.ancestry.try-it")} />
  <p>
    {message("next.ui.routes.ancestry.choose-your-file-in")}
    <a class="v2-link" href={taskHref("haplogroups")}>{message("next.ui.routes.ancestry.ancestry-lineage")}</a>{message(
      "next.ui.routes.ancestry.or-open"
    )}
    <a class="v2-link" href={toolTaskHref("relatedness")}>{message("next.ui.routes.ancestry.relatedness")}</a>
    {message("next.ui.routes.ancestry.to-compare-local-files")}
  </p>
  <h2>{message("next.ui.routes.ancestry.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="/next/learn/glossary/haplogroup">{message("next.ui.routes.ancestry.haplogroup-2")}</a><a
      class="v2-link"
      href="/next/learn/glossary/ydna"
    >
      {message("next.ui.routes.ancestry.y-dna")}
    </a><a class="v2-link" href="/next/learn/glossary/mtdna">{message("next.ui.routes.ancestry.mtdna")}</a><a
      class="v2-link"
      href="/next/learn/glossary/relatedness"
    >
      {message("next.ui.routes.ancestry.kinship")}
    </a>
  </div>
  <h2>{message("next.ui.routes.ancestry.further-reading")}</h2>
  <p>
    {message("next.ui.routes.ancestry.the")}
    <ExternalLink href="https://h600.org/wiki/HomePage">{message("next.ui.routes.ancestry.h600-wiki")}</ExternalLink>
    {message("next.ui.routes.ancestry.covers-genetic-genealogy-in-depth-including")}
    <ExternalLink href="https://wiki.h600.org/STR+Extraction+from+BAM+files">
      {message("next.ui.routes.ancestry.pull-y-str-values-from-a")}
    </ExternalLink>.
  </p>
</aside>
