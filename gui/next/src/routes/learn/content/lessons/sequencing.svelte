<script lang="ts">
  import { toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
  import CoverageBreadth from "../../CoverageBreadth.svelte";
  import ExternalLink from "../../ExternalLink.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
  import SequencingOverview from "../../SequencingOverview.svelte";
  import TermLink from "../../TermLink.svelte";
</script>

<SequencingOverview />
<section class="v2-section" id="sample" tabindex="-1">
  <SectionHeading anchor="sample" title={message("next.ui.routes.sequencing.from-saliva-or-blood-to-raw")} />
  <p>
    {message("next.ui.routes.sequencing.labs-extract-dna-deoxyribonucleic-acid-from")}
    <TermLink term="fastq">{message("next.ui.routes.sequencing.fastq")}</TermLink>
    {message("next.ui.routes.sequencing.fasta-with-quality-scores-files")}
  </p>
  <p>
    {message("next.ui.routes.sequencing.consumer-kits-like-alex-s-andme")}
    <TermLink term="chip">{message("next.ui.routes.sequencing.microarray")}</TermLink>
    {message("next.ui.routes.sequencing.chip-that-probes-fixed-markers-whole")}
  </p>
</section>
<section class="v2-section" id="reads" tabindex="-1">
  <SectionHeading anchor="reads" title={message("next.ui.routes.sequencing.reading-both-ends-of-each-dna")} />
  <p>
    {message("next.ui.routes.sequencing.each-sequenced-snippet-is-a")}
    <TermLink term="reads">{message("next.ui.routes.sequencing.read")}</TermLink>{message(
      "next.ui.routes.sequencing.reginald-s-genome-holds-million-of"
    )}
  </p>
  <p>
    {message("next.ui.routes.sequencing.most-short-read-runs-are")}
    <TermLink term="paired">{message("next.ui.routes.sequencing.paired-end")}</TermLink>
    {message("next.ui.routes.sequencing.bp-two-reads-of-base-pairs")}
  </p>
</section>
<section class="v2-section" id="platforms" tabindex="-1">
  <SectionHeading anchor="platforms" title={message("next.ui.routes.sequencing.short-reads-and-long-reads")} />
  <ul>
    <li>
      <TermLink term="illumina">{message("next.ui.routes.sequencing.illumina")}</TermLink>
      {message("next.ui.routes.sequencing.produces-accurate-bp-short-reads-at")}
    </li>
    <li>
      <TermLink term="pacbio">{message("next.ui.routes.sequencing.pacbio-hifi")}</TermLink>
      {message("next.ui.routes.sequencing.pacific-biosciences-high-fidelity-reads-circularized")}
    </li>
    <li>
      <TermLink term="ont">{message("next.ui.routes.sequencing.oxford-nanopore-ont")}</TermLink>
      {message("next.ui.routes.sequencing.measures-changes-in-electrical-current-as")}
    </li>
  </ul>
  <p>
    <TermLink term="longreads">{message("next.ui.routes.sequencing.long-reads")}</TermLink>
    {message("next.ui.routes.sequencing.span-repeats-and-structural-rearrangements-directly")}
    <TermLink term="n50">{message("next.ui.routes.sequencing.n50")}</TermLink>
    {message("next.ui.routes.sequencing.half-of-all-sequenced-bases-sit")}
    <TermLink term="methylation">{message("next.ui.routes.sequencing.methylation")}</TermLink>
    {message("next.ui.routes.sequencing.marks-that-standard-illumina-amplification-erases")}
  </p>
  <figure data-diagram="short-vs-long-reads" class="v2-diagram">
    <svg
      viewBox="0 0 360 405"
      width="360"
      height="405"
      class=""
      role="img"
      aria-labelledby="v2-diagram-2-title"
      aria-describedby="v2-diagram-2-desc"
      focusable="false"
    >
      <title id="v2-diagram-2-title">{message("next.ui.routes.sequencing.long-reads-can-bridge-repeats")}</title>
      <desc id="v2-diagram-2-desc">
        {message("next.ui.routes.sequencing.paired-end-sequencing-reads-bases-from")}
      </desc>
      <text x="18" y="27" class="dg-heading">{message("next.ui.routes.sequencing.paired-end-two-ends-of-one")}</text>
      <path d="M25 70 L335 70" class="dg-dashed"></path>
      <rect x="25" y="59" width="83" height="22" rx="5" class="dg-series-a"></rect>
      <rect x="252" y="59" width="83" height="22" rx="5" class="dg-series-a"></rect>
      <text x="67" y="105" class="dg-center">{message("next.ui.routes.sequencing.r1-bp")}</text>
      <text x="293" y="105" class="dg-center">{message("next.ui.routes.sequencing.r2-bp")}</text>
      <text x="180" y="132" class="dg-center dg-muted">{message("next.ui.routes.sequencing.middle-not-read")}</text>
      <text x="18" y="181" class="dg-heading">
        {message("next.ui.routes.sequencing.repeated-dna-can-hide-the-location")}
      </text>
      <rect x="18" y="201" width="66" height="27" rx="5" class="dg-panel"></rect>
      <rect x="87" y="201" width="91" height="27" rx="5" class="dg-repeat"></rect>
      <rect x="181" y="201" width="91" height="27" rx="5" class="dg-repeat"></rect>
      <rect x="275" y="201" width="67" height="27" rx="5" class="dg-panel"></rect>
      <text x="51" y="220" class="dg-center">{message("next.ui.routes.sequencing.unique")}</text>
      <text x="132" y="220" class="dg-center">{message("next.ui.routes.sequencing.repeat")}</text>
      <text x="226" y="220" class="dg-center">{message("next.ui.routes.sequencing.repeat")}</text>
      <text x="308" y="220" class="dg-center">{message("next.ui.routes.sequencing.unique")}</text>
      <rect x="147" y="255" width="47" height="13" rx="5" class="dg-series-a"></rect>
      <path d="M158 250 L132 234 M183 250 L226 234" class="dg-dashed"></path>
      <text x="180" y="291" class="dg-center">{message("next.ui.routes.sequencing.short-read-which-copy")}</text>
      <rect x="26" y="313" width="308" height="14" rx="5" class="dg-series-c"></rect>
      <text x="180" y="349" class="dg-center">
        {message("next.ui.routes.sequencing.long-read-spans-both-unique-flanks")}
      </text>
      <text x="18" y="378" class="dg-muted">{message("next.ui.routes.sequencing.hifi-often-kb-ont-tens-of")}</text>
      <text x="18" y="397" class="dg-muted">
        {message("next.ui.routes.sequencing.schematic-lengths-are-not-to-scale")}
      </text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.sequencing.illustration")}</strong>
      {message("next.ui.routes.sequencing.paired-end-reads-leave-the-middle")}
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="depth" tabindex="-1">
  <SectionHeading anchor="depth" title={message("next.ui.routes.sequencing.depth-and-coverage")} />
  <p>
    <TermLink term="depth">{message("next.ui.routes.sequencing.depth")}</TermLink>
    {message("next.ui.routes.sequencing.is-the-number-of-usable-reads")}
  </p>
  <p>
    {message("next.ui.routes.sequencing.coverage-can-mean-either-average-depth")}
  </p>
  <CoverageBreadth />
  <figure id="diagram-read-pileup" tabindex="-1" data-diagram="read-pileup" class="v2-diagram">
    <svg
      viewBox="0 0 360 510"
      width="360"
      height="510"
      class="dg-narrow"
      role="img"
      aria-labelledby="v2-diagram-3-title"
      aria-describedby="v2-diagram-3-desc"
      focusable="false"
    >
      <title id="v2-diagram-3-title">
        {message("next.ui.routes.sequencing.depth-varies-from-position-to-position")}
      </title>
      <desc id="v2-diagram-3-desc">
        {message("next.ui.routes.sequencing.eight-short-reads-align-beneath-a")}
      </desc>
      <text x="18" y="27" class="dg-heading">
        {message("next.ui.routes.sequencing.a-small-window-into-aligned-reads")}
      </text>
      <text x="18" y="52" class="dg-muted">
        {message("next.ui.routes.sequencing.reads-shown-an-illustrative-window")}
      </text>
      <rect x="146" y="75" width="24" height="278" rx="5" class="dg-highlight"></rect>
      <rect x="276" y="75" width="50" height="278" rx="5" class="dg-highlight"></rect>
      <text x="18" y="74" class="dg-muted">{message("next.ui.routes.sequencing.reference")}</text>
      <text x="28" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="54" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="80" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="184" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="236" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="262" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="288" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="314" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="18" y="131" class="dg-muted">{message("next.ui.routes.sequencing.reads")}</text>
      <rect x="17" y="142" width="257" height="23" rx="5" class="dg-read"></rect>
      <text x="28" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="54" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="80" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="159" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="184" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="236" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="262" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <rect x="43" y="168" width="283" height="23" rx="5" class="dg-read"></rect>
      <text x="54" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="80" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="184" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="236" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="262" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="288" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="314" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <rect x="17" y="194" width="205" height="23" rx="5" class="dg-read"></rect>
      <text x="28" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="54" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="80" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="211" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="184" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <rect x="69" y="220" width="179" height="23" rx="5" class="dg-read"></rect>
      <text x="80" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="184" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="236" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <rect x="43" y="246" width="231" height="23" rx="5" class="dg-read"></rect>
      <text x="54" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="80" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="263" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="184" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="236" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="262" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <rect x="95" y="272" width="127" height="23" rx="5" class="dg-read"></rect>
      <text x="106" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="184" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <rect x="69" y="298" width="205" height="23" rx="5" class="dg-read"></rect>
      <text x="80" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="315" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="184" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="236" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="262" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <rect x="17" y="324" width="231" height="23" rx="5" class="dg-read"></rect>
      <text x="28" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="54" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="80" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="106" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="132" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="158" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="184" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="210" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="236" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <path d="M301 358 L301 374" class="dg-line"></path>
      <path d="M297 369 L301 374 L305 369" class="dg-line"></path>
      <path d="M158 358 L158 434" class="dg-line"></path>
      <path d="M154 429 L158 434 L162 429" class="dg-line"></path>
      <text x="340" y="395" class="dg-end">{message("next.ui.routes.sequencing.only-read-covers-here")}</text>
      <text x="340" y="414" class="dg-end">{message("next.ui.routes.sequencing.low-depth")}</text>
      <text x="180" y="455" class="dg-center dg-heading">
        {message("next.ui.routes.sequencing.about-half-the-reads-say-g")}
      </text>
      <text x="180" y="474" class="dg-center dg-heading">
        {message("next.ui.routes.sequencing.evidence-for-heterozygous-a-g")}
      </text>
      <text x="18" y="500" class="dg-muted">
        {message("next.ui.routes.sequencing.mean-depth-can-still-contain-gaps")}
      </text>
    </svg>
    <svg
      viewBox="0 0 720 460"
      width="720"
      height="460"
      class="dg-wide"
      role="img"
      aria-labelledby="v2-diagram-4-title"
      aria-describedby="v2-diagram-4-desc"
      focusable="false"
    >
      <title id="v2-diagram-4-title">
        {message("next.ui.routes.sequencing.depth-varies-from-position-to-position")}
      </title>
      <desc id="v2-diagram-4-desc">
        {message("next.ui.routes.sequencing.eight-short-reads-align-beneath-a")}
      </desc>
      <text x="18" y="27" class="dg-heading">
        {message("next.ui.routes.sequencing.a-small-window-into-aligned-reads")}
      </text>
      <text x="18" y="52" class="dg-muted">
        {message("next.ui.routes.sequencing.reads-shown-an-illustrative-window")}
      </text>
      <rect x="312" y="75" width="24" height="278" rx="5" class="dg-highlight"></rect>
      <rect x="572" y="75" width="76" height="278" rx="5" class="dg-highlight"></rect>
      <text x="18" y="74" class="dg-muted">{message("next.ui.routes.sequencing.reference")}</text>
      <text x="64" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="116" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="168" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="376" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="480" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="532" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="584" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="636" y="101" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="18" y="131" class="dg-muted">{message("next.ui.routes.sequencing.reads")}</text>
      <rect x="53" y="142" width="517" height="23" rx="5" class="dg-read"></rect>
      <text x="64" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="116" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="168" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="159" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="376" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="480" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="532" y="159" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <rect x="105" y="168" width="569" height="23" rx="5" class="dg-read"></rect>
      <text x="116" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="168" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="376" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="480" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="532" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="584" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="636" y="185" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <rect x="53" y="194" width="413" height="23" rx="5" class="dg-read"></rect>
      <text x="64" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="116" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="168" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="211" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="376" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="211" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <rect x="157" y="220" width="361" height="23" rx="5" class="dg-read"></rect>
      <text x="168" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="376" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="480" y="237" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <rect x="105" y="246" width="465" height="23" rx="5" class="dg-read"></rect>
      <text x="116" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="168" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="263" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="376" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="480" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="532" y="263" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <rect x="209" y="272" width="257" height="23" rx="5" class="dg-read"></rect>
      <text x="220" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="376" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="289" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <rect x="157" y="298" width="413" height="23" rx="5" class="dg-read"></rect>
      <text x="168" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="315" class="dg-center dg-base dg-alt">{message("next.ui.routes.sequencing.g")}</text>
      <text x="376" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="480" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="532" y="315" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <rect x="53" y="324" width="465" height="23" rx="5" class="dg-read"></rect>
      <text x="64" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="116" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="168" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="220" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.g")}</text>
      <text x="272" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <text x="324" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="376" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.a")}</text>
      <text x="428" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.t")}</text>
      <text x="480" y="341" class="dg-center dg-base">{message("next.ui.routes.sequencing.c")}</text>
      <path d="M610 358 L610 374" class="dg-line"></path>
      <path d="M606 369 L610 374 L614 369" class="dg-line"></path>
      <path d="M324 358 L324 374" class="dg-line"></path>
      <path d="M320 369 L324 374 L328 369" class="dg-line"></path>
      <text x="610" y="395" class="dg-center">{message("next.ui.routes.sequencing.only-read-covers-here")}</text>
      <text x="610" y="414" class="dg-center">{message("next.ui.routes.sequencing.low-depth")}</text>
      <text x="324" y="395" class="dg-center dg-heading">
        {message("next.ui.routes.sequencing.about-half-the-reads-say-g")}
      </text>
      <text x="324" y="414" class="dg-center dg-heading">
        {message("next.ui.routes.sequencing.evidence-for-heterozygous-a-g")}
      </text>
      <text x="18" y="447" class="dg-muted">
        {message("next.ui.routes.sequencing.mean-depth-can-still-contain-gaps")}
      </text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.sequencing.illustration")}</strong>
      {message("next.ui.routes.sequencing.half-the-reads-here-support-g")}
    </figcaption>
  </figure>
  <p>
    <strong>{message("next.ui.routes.sequencing.try-it")}</strong>
    {message("next.ui.routes.sequencing.open")}
    <a class="v2-link" href={toolTaskHref("coverage")}>{message("next.ui.routes.sequencing.detailed-coverage")}</a>
    {message("next.ui.routes.sequencing.and-choose-an-aligned-file-to")}
  </p>
</section>
<section class="v2-section" id="female-y-coverage" tabindex="-1">
  <SectionHeading anchor="female-y-coverage" title={message("next.ui.routes.sequencing.female-y-heading")} />
  <p>{message("next.ui.routes.sequencing.female-y-intro")}</p>
  <ul>
    <li>{message("next.ui.routes.sequencing.female-y-par")}</li>
    <li>{message("next.ui.routes.sequencing.female-y-crossmap")}</li>
    <li>{message("next.ui.routes.sequencing.female-y-ngaps")}</li>
  </ul>
  <p>{message("next.ui.routes.sequencing.female-y-sex-check")}</p>
</section>
<section class="v2-section" id="quality" tabindex="-1">
  <SectionHeading anchor="quality" title={message("next.ui.routes.sequencing.base-mapping-and-genotype-quality")} />
  <ul>
    <li>
      <TermLink term="phred">{message("next.ui.routes.sequencing.base-quality")}</TermLink>
      {message("next.ui.routes.sequencing.uses-the-logarithmic-phred-scale-per")}
    </li>
    <li>
      {message("next.ui.routes.sequencing.mapping-quality")}<TermLink term="mapq">
        {message("next.ui.routes.sequencing.mapq")}
      </TermLink>{message("next.ui.routes.sequencing.scores-confidence-in-where-the-whole")}
    </li>
    <li>
      {message("next.ui.routes.sequencing.genotype-quality")}<TermLink term="gq">GQ</TermLink>{message(
        "next.ui.routes.sequencing.scores-how-strongly-stacked-reads-favor"
      )}
    </li>
  </ul>
  <p>
    {message("next.ui.routes.sequencing.high-scores-do-not-rule-out")}
    <TermLink term="contamination">
      {message("next.ui.routes.sequencing.contamination")}
    </TermLink>
    {message("next.ui.routes.sequencing.from-another-person-s-dna-roughly")}
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.sequencing.try-it-2")} />
  <p>
    {message("next.ui.routes.sequencing.open")}
    <a class="v2-link" href={toolTaskHref("read-quality")}>{message("next.ui.routes.sequencing.read-quality")}</a>
    {message("next.ui.routes.sequencing.for-fastq-inputs-or")}
    <a class="v2-link" href={toolTaskHref("coverage")}>{message("next.ui.routes.sequencing.detailed-coverage")}</a>
    {message("next.ui.routes.sequencing.for-aligned-files")}
  </p>
  <h2>{message("next.ui.routes.sequencing.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <TermLink term="reads">{message("next.ui.routes.sequencing.read-2")}</TermLink><TermLink term="depth">
      {message("next.ui.routes.sequencing.depth")}
    </TermLink><TermLink term="phred">
      {message("next.ui.routes.sequencing.phred")}
    </TermLink><TermLink term="mapq">{message("next.ui.routes.sequencing.mapq")}</TermLink>
  </div>
  <h2>{message("next.ui.routes.sequencing.further-reading")}</h2>
  <p>
    {message("next.ui.routes.sequencing.the-h600-wiki-describes-the-three")}
    <ExternalLink href="https://h600.org/wiki/Waves">
      {message("next.ui.routes.sequencing.waves-of-dna-testing")}
    </ExternalLink>
    {message("next.ui.routes.sequencing.and-keeps-a-list-of")}
    <ExternalLink href="https://wiki.h600.org/WGS+Test+Companies">
      {message("next.ui.routes.sequencing.whole-genome-sequencing-companies")}
    </ExternalLink>{message("next.ui.routes.sequencing.including-ones-that-have-closed")}
  </p>
</aside>
