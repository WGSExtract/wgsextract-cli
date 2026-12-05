<script lang="ts">
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="dna" tabindex="-1">
  <SectionHeading anchor="dna" title="Four letters arranged in pairs" />
  <p>
    <a class="v2-term" href="#learn/glossary/dna">DNA</a> (deoxyribonucleic acid) stores inherited instructions using
    four chemical bases: A, C, G and T. Two chains twist together like a spiral ladder, with A pairing with T and C
    pairing with G on the opposite <a class="v2-term" href="#learn/glossary/strand">strand</a>.
  </p>
  <p>
    Each rung is one <a class="v2-term" href="#learn/glossary/bp">base pair (bp)</a>. When a lab reports a 150 bp read,
    it has read 150 positions along one strand, not 300 separate letters.
  </p>
</section>
<section class="v2-section" id="chromosomes" tabindex="-1">
  <SectionHeading anchor="chromosomes" title="Chromosomes and mitochondrial DNA" />
  <p>
    Nuclear DNA is packaged into <a class="v2-term" href="#learn/glossary/chromosome">chromosomes</a>. Most human cells
    carry two copies of chromosomes 1–22 (autosomes), one from each parent, plus sex chromosomes. XX and XY are the most
    common pairings, and other chromosome combinations and mosaic cell mixtures also occur naturally.
  </p>
  <p>
    In this fictional family, Reginald McDonald inherited half his autosomes and his Y chromosome from his father
    Gordon, and the other half plus his X chromosome from his mother Helen. Outside the nucleus, cell mitochondria carry
    a separate 16,569-base ring of mitochondrial DNA (<a class="v2-term" href="#learn/glossary/mtdna">mtDNA</a>) passed
    from Helen to Reginald through the egg cell.
  </p>
  <p>
    One set of nuclear chromosomes spans roughly 3.1 billion bases. A <a class="v2-term" href="#learn/glossary/genome">
      whole-genome
    </a> test reads across nearly all of them, leaving gaps mainly inside dense repeats.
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
      <title id="v2-diagram-1-title">From a cell to DNA letters</title>
      <desc id="v2-diagram-1-desc">
        A typical cell holds a nucleus and mitochondria. An XY nucleus has 22 pairs of autosomes plus X and Y, drawn as
        23 pairs of rods; XX is also common, and other chromosome sets exist. Mitochondria carry their own circular DNA.
        Each chromosome is a long DNA double helix with A paired to T and C paired to G. One nuclear chromosome set has
        roughly 3.1 billion base pairs, and most cells carry two sets.
      </desc>
      <text x="18" y="27" class="dg-heading">Inside a typical human cell</text>
      <ellipse cx="98" cy="103" rx="80" ry="56" class="dg-panel"></ellipse>
      <ellipse cx="72" cy="96" rx="35" ry="29" class="dg-emphasis"></ellipse>
      <text x="72" y="101" class="dg-center">Nucleus</text>
      <ellipse cx="139" cy="118" rx="25" ry="15" class="dg-organelle"></ellipse>
      <ellipse cx="139" cy="118" rx="9" ry="6" class="dg-ring"></ellipse>
      <path d="M164 112 L190 94" class="dg-line"></path>
      <text x="198" y="83" class="">Mitochondrion</text>
      <text x="198" y="102" class="">with circular</text>
      <text x="198" y="121" class="">mtDNA inside</text>
      <path d="M72 126 L72 186" class="dg-line"></path>
      <path d="M68 181 L72 186 L76 181" class="dg-line"></path>
      <text x="18" y="207" class="dg-heading">23 chromosome pairs · XY example</text>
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
      <text x="313" y="333" class="dg-center dg-small">X/Y</text>
      <text x="18" y="353" class="dg-muted">22 pairs of autosomes, plus X and Y.</text>
      <text x="18" y="372" class="dg-muted">XX is also common; other complements exist.</text>
      <path d="M83 385 L83 411" class="dg-line"></path>
      <path d="M79 406 L83 411 L87 406" class="dg-line"></path>
      <text x="95" y="403" class="dg-muted">Zoom into one DNA molecule</text>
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
      <text x="18" y="510" class="dg-heading">Base pairs: A–T and C–G</text>
      <text x="18" y="539" class="dg-muted">~3.1 billion base pairs per nuclear set.</text>
      <text x="18" y="558" class="dg-muted">Most cells carry two sets.</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> The 3.1 billion figure describes roughly one set of nuclear chromosomes. Mitochondria
      carry a separate, much smaller circular genome.
    </figcaption>
  </figure>
  <p>
    <strong>Try it:</strong> Open <a class="v2-link" href="#tools/coverage">Detailed Coverage</a> and choose an aligned file
    to compare depth across chromosomes.
  </p>
</section>
<section class="v2-section" id="genes" tabindex="-1">
  <SectionHeading anchor="genes" title="Genes and non-coding DNA" />
  <p>
    A <a class="v2-term" href="#learn/glossary/gene">gene</a> is a stretch of DNA copied into RNA (ribonucleic acid), often
    as the template for building a protein. Protein-coding segments make up under 2% of human DNA.
  </p>
  <p>
    The remaining 98% includes regulatory switches that control when and where genes turn on, plus long stretches of
    repeated sequence. A change inside a gene can be harmless, and a change in a regulatory region outside a gene can
    still affect how that gene works.
  </p>
</section>
<section class="v2-section" id="variation" tabindex="-1">
  <SectionHeading anchor="variation" title="Variants and alleles" />
  <p>
    Unrelated people match at about 99.9% of bases, leaving 4 to 5 million small differences per genome. Software spots
    them by comparing your reads against a <a class="v2-term" href="#learn/glossary/reference">reference genome</a>, a
    shared coordinate map built from volunteer donors.
  </p>
  <p>
    If you carry a G where that map has an A, software records a <a class="v2-term" href="#learn/glossary/variant">
      variant
    </a>; the alternative versions found at one site are alleles. Almost all of those millions of variants are ordinary
    human variation. Naming any single one takes four pieces of information: the reference
    <a class="v2-term" href="#learn/glossary/build">build</a>, chromosome, position and letter change.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    <a class="v2-link" href="#add">Add files</a> to your library, then open
    <a class="v2-link" href="#tools/file-info">File info &amp; reference</a> to check an aligned file’s build.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/dna">DNA</a><a class="v2-link" href="#learn/glossary/chromosome">
      Chromosome
    </a><a class="v2-link" href="#learn/glossary/gene">Gene</a><a class="v2-link" href="#learn/glossary/variant">
      Variant
    </a>
  </div>
</aside>
