<script lang="ts">
  import { toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="dna" tabindex="-1">
  <SectionHeading anchor="dna" title={message("next.ui.routes.dna.four-letters-arranged-in-pairs")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/dna">{message("next.ui.routes.dna.dna")}</a>
    {message("next.ui.routes.dna.deoxyribonucleic-acid-stores-inherited-instructions-using")}
    <a class="v2-term" href="/next/learn/glossary/strand">{message("next.ui.routes.dna.strand")}</a>.
  </p>
  <p>
    {message("next.ui.routes.dna.each-rung-is-one")}
    <a class="v2-term" href="/next/learn/glossary/bp">{message("next.ui.routes.dna.base-pair-bp")}</a>{message(
      "next.ui.routes.dna.when-a-lab-reports-a-bp"
    )}
  </p>
</section>
<section class="v2-section" id="chromosomes" tabindex="-1">
  <SectionHeading anchor="chromosomes" title={message("next.ui.routes.dna.chromosomes-and-mitochondrial-dna")} />
  <p>
    {message("next.ui.routes.dna.nuclear-dna-is-packaged-into")}
    <a class="v2-term" href="/next/learn/glossary/chromosome">
      {message("next.learn.glossary.chromosome.alias2")}
    </a>{message("next.ui.routes.dna.most-human-cells-carry-two-copies")}
  </p>
  <p>
    {message("next.ui.routes.dna.in-this-fictional-family-reginald-mcdonald")}<a
      class="v2-term"
      href="/next/learn/glossary/mtdna"
    >
      {message("next.ui.routes.dna.mtdna")}
    </a>{message("next.ui.routes.dna.passed-from-helen-to-reginald-through")}
  </p>
  <p>
    {message("next.ui.routes.dna.one-set-of-nuclear-chromosomes-spans")}
    <a class="v2-term" href="/next/learn/glossary/genome">
      {message("next.ui.routes.dna.whole-genome")}
    </a>
    {message("next.ui.routes.dna.test-reads-across-nearly-all-of")}
  </p>
  <figure data-diagram="genome-scale" class="v2-diagram">
    <svg
      viewBox="0 0 360 570"
      width="360"
      height="570"
      class=""
      role="img"
      aria-labelledby="v2-diagram-1-title"
      aria-describedby="v2-diagram-1-desc"
      focusable="false"
    >
      <title id="v2-diagram-1-title">{message("next.ui.routes.dna.from-a-cell-to-dna-letters")}</title>
      <desc id="v2-diagram-1-desc">
        {message("next.ui.routes.dna.a-typical-cell-holds-a-nucleus")}
      </desc>
      <text x="18" y="27" class="dg-heading">{message("next.ui.routes.dna.inside-a-typical-human-cell")}</text>
      <ellipse cx="98" cy="103" rx="80" ry="56" class="dg-panel"></ellipse>
      <ellipse cx="72" cy="96" rx="35" ry="29" class="dg-emphasis"></ellipse>
      <text x="72" y="101" class="dg-center">{message("next.ui.routes.dna.nucleus")}</text>
      <ellipse cx="139" cy="118" rx="25" ry="15" class="dg-organelle"></ellipse>
      <ellipse cx="139" cy="118" rx="9" ry="6" class="dg-ring"></ellipse>
      <path d="M164 112 L190 94" class="dg-line"></path>
      <text x="198" y="83" class="">{message("next.ui.routes.dna.mitochondrion")}</text>
      <text x="198" y="102" class="">{message("next.ui.routes.dna.with-circular")}</text>
      <text x="198" y="121" class="">{message("next.ui.routes.dna.mtdna-inside")}</text>
      <path d="M72 126 L72 186" class="dg-line"></path>
      <path d="M68 181 L72 186 L76 181" class="dg-line"></path>
      <text x="18" y="207" class="dg-heading">{message("next.ui.routes.dna.chromosome-pairs-xy-example")}</text>
      <rect x="25" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="35" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="33" y="269" class="dg-center dg-small">1</text>
      <rect x="53" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="63" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="61" y="269" class="dg-center dg-small">2</text>
      <rect x="81" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="91" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="89" y="269" class="dg-center dg-small">3</text>
      <rect x="109" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="119" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="117" y="269" class="dg-center dg-small">4</text>
      <rect x="137" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="147" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="145" y="269" class="dg-center dg-small">5</text>
      <rect x="165" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="175" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="173" y="269" class="dg-center dg-small">6</text>
      <rect x="193" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="203" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="201" y="269" class="dg-center dg-small">7</text>
      <rect x="221" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="231" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="229" y="269" class="dg-center dg-small">8</text>
      <rect x="249" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="259" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="257" y="269" class="dg-center dg-small">9</text>
      <rect x="277" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="287" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="285" y="269" class="dg-center dg-small">10</text>
      <rect x="305" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="315" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="313" y="269" class="dg-center dg-small">11</text>
      <rect x="333" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="343" y="225" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="341" y="269" class="dg-center dg-small">12</text>
      <rect x="25" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="35" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="33" y="333" class="dg-center dg-small">13</text>
      <rect x="53" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="63" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="61" y="333" class="dg-center dg-small">14</text>
      <rect x="81" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="91" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="89" y="333" class="dg-center dg-small">15</text>
      <rect x="109" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="119" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="117" y="333" class="dg-center dg-small">16</text>
      <rect x="137" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="147" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="145" y="333" class="dg-center dg-small">17</text>
      <rect x="165" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="175" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="173" y="333" class="dg-center dg-small">18</text>
      <rect x="193" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="203" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="201" y="333" class="dg-center dg-small">19</text>
      <rect x="221" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="231" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="229" y="333" class="dg-center dg-small">20</text>
      <rect x="249" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="259" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="257" y="333" class="dg-center dg-small">21</text>
      <rect x="277" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="287" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <text x="285" y="333" class="dg-center dg-small">22</text>
      <rect x="305" y="289" width="7" height="25" rx="5" class="dg-chromosome"></rect>
      <rect x="315" y="289" width="7" height="16" rx="5" class="dg-chromosome"></rect>
      <text x="313" y="333" class="dg-center dg-small">{message("next.ui.routes.dna.x-y")}</text>
      <text x="18" y="353" class="dg-muted">{message("next.ui.routes.dna.pairs-of-autosomes-plus-x-and")}</text>
      <text x="18" y="372" class="dg-muted">{message("next.ui.routes.dna.xx-is-also-common-other-complements")}</text>
      <path d="M83 385 L83 411" class="dg-line"></path>
      <path d="M79 406 L83 411 L87 406" class="dg-line"></path>
      <text x="95" y="403" class="dg-muted">{message("next.ui.routes.dna.zoom-into-one-dna-molecule")}</text>
      <path
        d="M35 470 L40 469.7537668119028 L45 469.0211303259031 L50 467.82013048376734 L55 466.180339887499 L60 464.14213562373095 L65 461.7557050458495 L70 459.07980999479093 L75 456.180339887499 L80 453.12868930080464 L85 450 L90 446.87131069919536 L95 443.8196601125011 L100 440.92019000520907 L105 438.2442949541505 L110 435.85786437626905 L115 433.8196601125011 L120 432.17986951623266 L125 430.9788696740969 L130 430.2462331880972 L135 430 L140 430.2462331880972 L145 430.9788696740969 L150 432.17986951623266 L155 433.819660112501 L160 435.85786437626905 L165 438.2442949541505 L170 440.92019000520907 L175 443.819660112501 L180 446.87131069919536 L185 450 L190 453.12868930080464 L195 456.1803398874989 L200 459.07980999479093 L205 461.7557050458495 L210 464.14213562373095 L215 466.1803398874989 L220 467.82013048376734 L225 469.0211303259031 L230 469.7537668119028 L235 470 L240 469.7537668119028 L245 469.0211303259031 L250 467.82013048376734 L255 466.180339887499 L260 464.14213562373095 L265 461.7557050458495 L270 459.07980999479093 L275 456.180339887499 L280 453.12868930080464 L285 450 L290 446.87131069919536 L295 443.8196601125011 L300 440.92019000520907 L305 438.2442949541505 L310 435.85786437626905 L315 433.8196601125011 L320 432.17986951623266 L325 430.9788696740969"
        class="dg-helix"
      ></path>
      <path
        d="M35 430 L40 430.2462331880972 L45 430.9788696740969 L50 432.17986951623266 L55 433.819660112501 L60 435.85786437626905 L65 438.2442949541505 L70 440.92019000520907 L75 443.819660112501 L80 446.87131069919536 L85 450 L90 453.12868930080464 L95 456.1803398874989 L100 459.07980999479093 L105 461.7557050458495 L110 464.14213562373095 L115 466.1803398874989 L120 467.82013048376734 L125 469.0211303259031 L130 469.7537668119028 L135 470 L140 469.7537668119028 L145 469.0211303259031 L150 467.82013048376734 L155 466.180339887499 L160 464.14213562373095 L165 461.7557050458495 L170 459.07980999479093 L175 456.180339887499 L180 453.12868930080464 L185 450 L190 446.87131069919536 L195 443.8196601125011 L200 440.92019000520907 L205 438.2442949541505 L210 435.85786437626905 L215 433.8196601125011 L220 432.17986951623266 L225 430.9788696740969 L230 430.2462331880972 L235 430 L240 430.2462331880972 L245 430.9788696740969 L250 432.17986951623266 L255 433.819660112501 L260 435.85786437626905 L265 438.2442949541505 L270 440.92019000520907 L275 443.819660112501 L280 446.87131069919536 L285 450 L290 453.12868930080464 L295 456.1803398874989 L300 459.07980999479093 L305 461.7557050458495 L310 464.14213562373095 L315 466.1803398874989 L320 467.82013048376734 L325 469.0211303259031"
        class="dg-helix"
      ></path>
      <path d="M45 430.9788696740969 L45 469.0211303259031" class="dg-rung"></path>
      <path d="M65 438.2442949541505 L65 461.7557050458495" class="dg-rung"></path>
      <path d="M85 450 L85 450" class="dg-rung"></path>
      <path d="M105 461.7557050458495 L105 438.2442949541505" class="dg-rung"></path>
      <path d="M125 469.0211303259031 L125 430.9788696740969" class="dg-rung"></path>
      <path d="M145 469.0211303259031 L145 430.9788696740969" class="dg-rung"></path>
      <path d="M165 461.7557050458495 L165 438.2442949541505" class="dg-rung"></path>
      <path d="M185 450 L185 450" class="dg-rung"></path>
      <path d="M205 438.2442949541505 L205 461.7557050458495" class="dg-rung"></path>
      <path d="M225 430.9788696740969 L225 469.0211303259031" class="dg-rung"></path>
      <path d="M245 430.9788696740969 L245 469.0211303259031" class="dg-rung"></path>
      <path d="M265 438.2442949541505 L265 461.7557050458495" class="dg-rung"></path>
      <path d="M285 450 L285 450" class="dg-rung"></path>
      <path d="M305 461.7557050458495 L305 438.2442949541505" class="dg-rung"></path>
      <text x="18" y="510" class="dg-heading">{message("next.ui.routes.dna.base-pairs-a-t-and-c")}</text>
      <text x="18" y="539" class="dg-muted">{message("next.ui.routes.dna.billion-base-pairs-per-nuclear-set")}</text>
      <text x="18" y="558" class="dg-muted">{message("next.ui.routes.dna.most-cells-carry-two-sets")}</text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.dna.illustration")}</strong>
      {message("next.ui.routes.dna.the-billion-figure-describes-roughly-one")}
    </figcaption>
  </figure>
  <p>
    <strong>{message("next.ui.routes.dna.try-it")}</strong>
    {message("next.ui.routes.dna.open")}
    <a class="v2-link" href={toolTaskHref("coverage")}>{message("next.ui.routes.dna.detailed-coverage")}</a>
    {message("next.ui.routes.dna.and-choose-an-aligned-file-to")}
  </p>
</section>
<section class="v2-section" id="genes" tabindex="-1">
  <SectionHeading anchor="genes" title={message("next.ui.routes.dna.genes-and-non-coding-dna")} />
  <p>
    {message("next.ui.routes.dna.a")}
    <a class="v2-term" href="/next/learn/glossary/gene">{message("next.ui.routes.dna.gene")}</a>
    {message("next.ui.routes.dna.is-a-stretch-of-dna-copied")}
  </p>
  <p>
    {message("next.ui.routes.dna.the-remaining-includes-regulatory-switches-that")}
  </p>
</section>
<section class="v2-section" id="variation" tabindex="-1">
  <SectionHeading anchor="variation" title={message("next.ui.routes.dna.variants-and-alleles")} />
  <p>
    {message("next.ui.routes.dna.unrelated-people-match-at-about-of")}
    <a class="v2-term" href="/next/learn/glossary/reference">
      {message("next.ui.routes.dna.reference-genome")}
    </a>{message("next.ui.routes.dna.a-shared-coordinate-map-built-from")}
  </p>
  <p>
    {message("next.ui.routes.dna.if-you-carry-a-g-where")}
    <a class="v2-term" href="/next/learn/glossary/variant">
      {message("next.ui.routes.dna.variant")}
    </a>{message("next.ui.routes.dna.the-alternative-versions-found-at-one")}
    <a class="v2-term" href="/next/learn/glossary/build">{message("next.ui.routes.dna.build")}</a>{message(
      "next.ui.routes.dna.chromosome-position-and-letter-change"
    )}
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.dna.try-it-2")} />
  <p>
    <a class="v2-link" href="/next/add">{message("next.ui.routes.dna.add-files")}</a>
    {message("next.ui.routes.dna.to-your-library-then-open")}
    <a class="v2-link" href={toolTaskHref("file-info")}>{message("next.ui.routes.dna.file-info-reference")}</a>
    {message("next.ui.routes.dna.to-check-an-aligned-file-s")}
  </p>
  <h2>{message("next.ui.routes.dna.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="/next/learn/glossary/dna">{message("next.ui.routes.dna.dna")}</a><a
      class="v2-link"
      href="/next/learn/glossary/chromosome"
    >
      {message("next.ui.routes.dna.chromosome")}
    </a><a class="v2-link" href="/next/learn/glossary/gene">{message("next.ui.routes.dna.gene-2")}</a><a
      class="v2-link"
      href="/next/learn/glossary/variant"
    >
      {message("next.ui.routes.dna.variant-2")}
    </a>
  </div>
</aside>
