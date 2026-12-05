<script lang="ts">
  import ExternalLink from "../../ExternalLink.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="sample" tabindex="-1">
  <SectionHeading anchor="sample" title="From saliva or blood to raw reads" />
  <p>
    Labs extract DNA (deoxyribonucleic acid) from saliva or blood, break it into fragments and run those molecules past
    optical or electrical sensors. Basecalling software converts the raw signals into A, C, G and T strings plus quality
    scores in <a class="v2-term" href="#learn/glossary/fastq">FASTQ</a> (FASTA with Quality scores) files.
  </p>
  <p>
    Consumer kits like Alex’s 23andMe file use a <a class="v2-term" href="#learn/glossary/chip">microarray</a> chip that probes
    ~640,000 fixed markers. Whole-genome sequencing reads continuous fragments across every chromosome, catching rare variants
    that chips never test.
  </p>
</section>
<section class="v2-section" id="reads" tabindex="-1">
  <SectionHeading anchor="reads" title="Reading both ends of each DNA fragment" />
  <p>
    Each sequenced snippet is a <a class="v2-term" href="#learn/glossary/reads">read</a>; Reginald’s genome holds 876
    million of them, stacked so random read errors wash out.
  </p>
  <p>
    Most short-read runs are <a class="v2-term" href="#learn/glossary/paired">paired-end</a> (“2 × 150 bp”, two reads of 150
    base pairs). From a DNA fragment several hundred bases long, the sequencer reads 150 bases from one end into R1 and 150
    from the other into R2. The expected distance between the two ends helps software place the pair on the genome.
  </p>
</section>
<section class="v2-section" id="platforms" tabindex="-1">
  <SectionHeading anchor="platforms" title="Short reads and long reads" />
  <ul>
    <li>
      <a class="v2-term" href="#learn/glossary/illumina">Illumina</a> produces accurate 100–150 bp short reads at low cost,
      but those short pieces are hard to place uniquely inside long repeats.
    </li>
    <li>
      <a class="v2-term" href="#learn/glossary/pacbio">PacBio HiFi</a> (Pacific Biosciences High-Fidelity) reads circularized
      fragments repeatedly to yield accurate 10–25 kilobase reads.
    </li>
    <li>
      <a class="v2-term" href="#learn/glossary/ont">Oxford Nanopore (ONT)</a> measures changes in electrical current as DNA
      passes through tiny pores, producing reads tens of kilobases or longer whose accuracy depends on the pore chemistry
      and basecaller version.
    </li>
  </ul>
  <p>
    <a class="v2-term" href="#learn/glossary/longreads">Long reads</a> span repeats and structural rearrangements
    directly. Labs summarize piece size with read <a class="v2-term" href="#learn/glossary/n50">N50</a> (half of all
    sequenced bases sit in reads at least N50 long) and match callers to each platform’s error profile. When
    modification tags are kept, PacBio and Nanopore runs also retain native DNA
    <a class="v2-term" href="#learn/glossary/methylation">methylation</a> marks that standard Illumina amplification erases.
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
      <title id="v2-diagram-2-title">Long reads can bridge repeats</title>
      <desc id="v2-diagram-2-desc">
        Paired-end sequencing reads 150 bases from each end of a DNA fragment (R1 and R2) and leaves the middle unread.
        Below, two identical repeat blocks sit between unique flanking DNA. A short read inside a repeat matches both
        copies equally, whereas a long read reaches into the unique DNA on both sides so the aligner can place it.
        Lengths are schematic: PacBio HiFi reads are typically 10–25 kb, and Oxford Nanopore reads can run for tens of
        kilobases or more.
      </desc>
      <text x="18" y="27" class="dg-heading">Paired-end: two ends of one fragment</text>
      <path d="M25 70 L335 70" class="dg-dashed"></path>
      <rect x="25" y="59" width="83" height="22" rx="5" class="dg-series-a"></rect>
      <rect x="252" y="59" width="83" height="22" rx="5" class="dg-series-a"></rect>
      <text x="67" y="105" class="dg-center">R1 · 150 bp</text>
      <text x="293" y="105" class="dg-center">R2 · 150 bp</text>
      <text x="180" y="132" class="dg-center dg-muted">Middle not read</text>
      <text x="18" y="181" class="dg-heading">Repeated DNA can hide the location</text>
      <rect x="18" y="201" width="66" height="27" rx="5" class="dg-panel"></rect>
      <rect x="87" y="201" width="91" height="27" rx="5" class="dg-repeat"></rect>
      <rect x="181" y="201" width="91" height="27" rx="5" class="dg-repeat"></rect>
      <rect x="275" y="201" width="67" height="27" rx="5" class="dg-panel"></rect>
      <text x="51" y="220" class="dg-center">Unique</text>
      <text x="132" y="220" class="dg-center">Repeat</text>
      <text x="226" y="220" class="dg-center">Repeat</text>
      <text x="308" y="220" class="dg-center">Unique</text>
      <rect x="147" y="255" width="47" height="13" rx="5" class="dg-series-a"></rect>
      <path d="M158 250 L132 234 M183 250 L226 234" class="dg-dashed"></path>
      <text x="180" y="291" class="dg-center">Short read: which copy?</text>
      <rect x="26" y="313" width="308" height="14" rx="5" class="dg-series-c"></rect>
      <text x="180" y="349" class="dg-center">Long read: spans both unique flanks</text>
      <text x="18" y="378" class="dg-muted">HiFi: often 10–25 kb; ONT: tens of kb+</text>
      <text x="18" y="397" class="dg-muted">Schematic; lengths are not to scale.</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> Paired-end reads leave the middle of the fragment shown unread. Long reads can span a
      repeat and reach unique DNA on both sides.
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="depth" tabindex="-1">
  <SectionHeading anchor="depth" title="Depth and coverage" />
  <p>
    <a class="v2-term" href="#learn/glossary/depth">Depth</a> is the number of usable reads overlapping one base. A “30×”
    run averages 30 reads per site, but local depth varies across each chromosome: once duplicates and multi-mapped reads
    are set aside, easy stretches sit around 25–40× and dense repeats can drop to zero.
  </p>
  <p>
    “Coverage” can mean either average depth (38.2× on Gordon’s file) or the share of bases reaching a threshold such as
    10×. Copy count shows up directly in those numbers: Reginald’s paired autosomes average ~31×, and his single X and Y
    sit near 14–16×.
  </p>
  <figure data-diagram="read-pileup" class="v2-diagram">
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
      <title id="v2-diagram-3-title">Depth varies from position to position</title>
      <desc id="v2-diagram-3-desc">
        Eight short reads align beneath a twelve-base reference sequence. At the shaded sixth base, the reference has A
        while four reads show A and four show G, which supports a heterozygous A/G call alongside base and mapping
        quality. Shading also marks the final T and A bases, where only a single read covers the sequence. Arrows link
        both shaded columns to their depth and genotype notes. The diagram shows eight reads for clarity; even a 30×
        average across a genome still leaves thin spots.
      </desc>
      <text x="18" y="27" class="dg-heading">A small window into aligned reads</text>
      <text x="18" y="52" class="dg-muted">8 reads shown · an illustrative window</text>
      <rect x="146" y="75" width="24" height="278" rx="5" class="dg-highlight"></rect>
      <rect x="276" y="75" width="50" height="278" rx="5" class="dg-highlight"></rect>
      <text x="18" y="74" class="dg-muted">Reference</text>
      <text x="28" y="101" class="dg-center dg-base">A</text>
      <text x="54" y="101" class="dg-center dg-base">C</text>
      <text x="80" y="101" class="dg-center dg-base">T</text>
      <text x="106" y="101" class="dg-center dg-base">G</text>
      <text x="132" y="101" class="dg-center dg-base">C</text>
      <text x="158" y="101" class="dg-center dg-base">A</text>
      <text x="184" y="101" class="dg-center dg-base">A</text>
      <text x="210" y="101" class="dg-center dg-base">T</text>
      <text x="236" y="101" class="dg-center dg-base">C</text>
      <text x="262" y="101" class="dg-center dg-base">G</text>
      <text x="288" y="101" class="dg-center dg-base">T</text>
      <text x="314" y="101" class="dg-center dg-base">A</text>
      <text x="18" y="131" class="dg-muted">Reads</text>
      <rect x="17" y="142" width="257" height="23" rx="5" class="dg-read"></rect>
      <text x="28" y="159" class="dg-center dg-base">A</text>
      <text x="54" y="159" class="dg-center dg-base">C</text>
      <text x="80" y="159" class="dg-center dg-base">T</text>
      <text x="106" y="159" class="dg-center dg-base">G</text>
      <text x="132" y="159" class="dg-center dg-base">C</text>
      <text x="158" y="159" class="dg-center dg-base dg-alt">G</text>
      <text x="184" y="159" class="dg-center dg-base">A</text>
      <text x="210" y="159" class="dg-center dg-base">T</text>
      <text x="236" y="159" class="dg-center dg-base">C</text>
      <text x="262" y="159" class="dg-center dg-base">G</text>
      <rect x="43" y="168" width="283" height="23" rx="5" class="dg-read"></rect>
      <text x="54" y="185" class="dg-center dg-base">C</text>
      <text x="80" y="185" class="dg-center dg-base">T</text>
      <text x="106" y="185" class="dg-center dg-base">G</text>
      <text x="132" y="185" class="dg-center dg-base">C</text>
      <text x="158" y="185" class="dg-center dg-base">A</text>
      <text x="184" y="185" class="dg-center dg-base">A</text>
      <text x="210" y="185" class="dg-center dg-base">T</text>
      <text x="236" y="185" class="dg-center dg-base">C</text>
      <text x="262" y="185" class="dg-center dg-base">G</text>
      <text x="288" y="185" class="dg-center dg-base">T</text>
      <text x="314" y="185" class="dg-center dg-base">A</text>
      <rect x="17" y="194" width="205" height="23" rx="5" class="dg-read"></rect>
      <text x="28" y="211" class="dg-center dg-base">A</text>
      <text x="54" y="211" class="dg-center dg-base">C</text>
      <text x="80" y="211" class="dg-center dg-base">T</text>
      <text x="106" y="211" class="dg-center dg-base">G</text>
      <text x="132" y="211" class="dg-center dg-base">C</text>
      <text x="158" y="211" class="dg-center dg-base dg-alt">G</text>
      <text x="184" y="211" class="dg-center dg-base">A</text>
      <text x="210" y="211" class="dg-center dg-base">T</text>
      <rect x="69" y="220" width="179" height="23" rx="5" class="dg-read"></rect>
      <text x="80" y="237" class="dg-center dg-base">T</text>
      <text x="106" y="237" class="dg-center dg-base">G</text>
      <text x="132" y="237" class="dg-center dg-base">C</text>
      <text x="158" y="237" class="dg-center dg-base">A</text>
      <text x="184" y="237" class="dg-center dg-base">A</text>
      <text x="210" y="237" class="dg-center dg-base">T</text>
      <text x="236" y="237" class="dg-center dg-base">C</text>
      <rect x="43" y="246" width="231" height="23" rx="5" class="dg-read"></rect>
      <text x="54" y="263" class="dg-center dg-base">C</text>
      <text x="80" y="263" class="dg-center dg-base">T</text>
      <text x="106" y="263" class="dg-center dg-base">G</text>
      <text x="132" y="263" class="dg-center dg-base">C</text>
      <text x="158" y="263" class="dg-center dg-base dg-alt">G</text>
      <text x="184" y="263" class="dg-center dg-base">A</text>
      <text x="210" y="263" class="dg-center dg-base">T</text>
      <text x="236" y="263" class="dg-center dg-base">C</text>
      <text x="262" y="263" class="dg-center dg-base">G</text>
      <rect x="95" y="272" width="127" height="23" rx="5" class="dg-read"></rect>
      <text x="106" y="289" class="dg-center dg-base">G</text>
      <text x="132" y="289" class="dg-center dg-base">C</text>
      <text x="158" y="289" class="dg-center dg-base">A</text>
      <text x="184" y="289" class="dg-center dg-base">A</text>
      <text x="210" y="289" class="dg-center dg-base">T</text>
      <rect x="69" y="298" width="205" height="23" rx="5" class="dg-read"></rect>
      <text x="80" y="315" class="dg-center dg-base">T</text>
      <text x="106" y="315" class="dg-center dg-base">G</text>
      <text x="132" y="315" class="dg-center dg-base">C</text>
      <text x="158" y="315" class="dg-center dg-base dg-alt">G</text>
      <text x="184" y="315" class="dg-center dg-base">A</text>
      <text x="210" y="315" class="dg-center dg-base">T</text>
      <text x="236" y="315" class="dg-center dg-base">C</text>
      <text x="262" y="315" class="dg-center dg-base">G</text>
      <rect x="17" y="324" width="231" height="23" rx="5" class="dg-read"></rect>
      <text x="28" y="341" class="dg-center dg-base">A</text>
      <text x="54" y="341" class="dg-center dg-base">C</text>
      <text x="80" y="341" class="dg-center dg-base">T</text>
      <text x="106" y="341" class="dg-center dg-base">G</text>
      <text x="132" y="341" class="dg-center dg-base">C</text>
      <text x="158" y="341" class="dg-center dg-base">A</text>
      <text x="184" y="341" class="dg-center dg-base">A</text>
      <text x="210" y="341" class="dg-center dg-base">T</text>
      <text x="236" y="341" class="dg-center dg-base">C</text>
      <path d="M301 358 L301 374" class="dg-line"></path>
      <path d="M297 369 L301 374 L305 369" class="dg-line"></path>
      <path d="M158 358 L158 434" class="dg-line"></path>
      <path d="M154 429 L158 434 L162 429" class="dg-line"></path>
      <text x="340" y="395" class="dg-end">Only 1 read covers here</text>
      <text x="340" y="414" class="dg-end">→ low depth</text>
      <text x="180" y="455" class="dg-center dg-heading">About half the reads say G</text>
      <text x="180" y="474" class="dg-center dg-heading">→ evidence for heterozygous A/G</text>
      <text x="18" y="500" class="dg-muted">30× mean depth can still contain gaps.</text>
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
      <title id="v2-diagram-4-title">Depth varies from position to position</title>
      <desc id="v2-diagram-4-desc">
        Eight short reads align beneath a twelve-base reference sequence. At the shaded sixth base, the reference has A
        while four reads show A and four show G, which supports a heterozygous A/G call alongside base and mapping
        quality. Shading also marks the final T and A bases, where only a single read covers the sequence. Arrows link
        both shaded columns to their depth and genotype notes. The diagram shows eight reads for clarity; even a 30×
        average across a genome still leaves thin spots.
      </desc>
      <text x="18" y="27" class="dg-heading">A small window into aligned reads</text>
      <text x="18" y="52" class="dg-muted">8 reads shown · an illustrative window</text>
      <rect x="312" y="75" width="24" height="278" rx="5" class="dg-highlight"></rect>
      <rect x="572" y="75" width="76" height="278" rx="5" class="dg-highlight"></rect>
      <text x="18" y="74" class="dg-muted">Reference</text>
      <text x="64" y="101" class="dg-center dg-base">A</text>
      <text x="116" y="101" class="dg-center dg-base">C</text>
      <text x="168" y="101" class="dg-center dg-base">T</text>
      <text x="220" y="101" class="dg-center dg-base">G</text>
      <text x="272" y="101" class="dg-center dg-base">C</text>
      <text x="324" y="101" class="dg-center dg-base">A</text>
      <text x="376" y="101" class="dg-center dg-base">A</text>
      <text x="428" y="101" class="dg-center dg-base">T</text>
      <text x="480" y="101" class="dg-center dg-base">C</text>
      <text x="532" y="101" class="dg-center dg-base">G</text>
      <text x="584" y="101" class="dg-center dg-base">T</text>
      <text x="636" y="101" class="dg-center dg-base">A</text>
      <text x="18" y="131" class="dg-muted">Reads</text>
      <rect x="53" y="142" width="517" height="23" rx="5" class="dg-read"></rect>
      <text x="64" y="159" class="dg-center dg-base">A</text>
      <text x="116" y="159" class="dg-center dg-base">C</text>
      <text x="168" y="159" class="dg-center dg-base">T</text>
      <text x="220" y="159" class="dg-center dg-base">G</text>
      <text x="272" y="159" class="dg-center dg-base">C</text>
      <text x="324" y="159" class="dg-center dg-base dg-alt">G</text>
      <text x="376" y="159" class="dg-center dg-base">A</text>
      <text x="428" y="159" class="dg-center dg-base">T</text>
      <text x="480" y="159" class="dg-center dg-base">C</text>
      <text x="532" y="159" class="dg-center dg-base">G</text>
      <rect x="105" y="168" width="569" height="23" rx="5" class="dg-read"></rect>
      <text x="116" y="185" class="dg-center dg-base">C</text>
      <text x="168" y="185" class="dg-center dg-base">T</text>
      <text x="220" y="185" class="dg-center dg-base">G</text>
      <text x="272" y="185" class="dg-center dg-base">C</text>
      <text x="324" y="185" class="dg-center dg-base">A</text>
      <text x="376" y="185" class="dg-center dg-base">A</text>
      <text x="428" y="185" class="dg-center dg-base">T</text>
      <text x="480" y="185" class="dg-center dg-base">C</text>
      <text x="532" y="185" class="dg-center dg-base">G</text>
      <text x="584" y="185" class="dg-center dg-base">T</text>
      <text x="636" y="185" class="dg-center dg-base">A</text>
      <rect x="53" y="194" width="413" height="23" rx="5" class="dg-read"></rect>
      <text x="64" y="211" class="dg-center dg-base">A</text>
      <text x="116" y="211" class="dg-center dg-base">C</text>
      <text x="168" y="211" class="dg-center dg-base">T</text>
      <text x="220" y="211" class="dg-center dg-base">G</text>
      <text x="272" y="211" class="dg-center dg-base">C</text>
      <text x="324" y="211" class="dg-center dg-base dg-alt">G</text>
      <text x="376" y="211" class="dg-center dg-base">A</text>
      <text x="428" y="211" class="dg-center dg-base">T</text>
      <rect x="157" y="220" width="361" height="23" rx="5" class="dg-read"></rect>
      <text x="168" y="237" class="dg-center dg-base">T</text>
      <text x="220" y="237" class="dg-center dg-base">G</text>
      <text x="272" y="237" class="dg-center dg-base">C</text>
      <text x="324" y="237" class="dg-center dg-base">A</text>
      <text x="376" y="237" class="dg-center dg-base">A</text>
      <text x="428" y="237" class="dg-center dg-base">T</text>
      <text x="480" y="237" class="dg-center dg-base">C</text>
      <rect x="105" y="246" width="465" height="23" rx="5" class="dg-read"></rect>
      <text x="116" y="263" class="dg-center dg-base">C</text>
      <text x="168" y="263" class="dg-center dg-base">T</text>
      <text x="220" y="263" class="dg-center dg-base">G</text>
      <text x="272" y="263" class="dg-center dg-base">C</text>
      <text x="324" y="263" class="dg-center dg-base dg-alt">G</text>
      <text x="376" y="263" class="dg-center dg-base">A</text>
      <text x="428" y="263" class="dg-center dg-base">T</text>
      <text x="480" y="263" class="dg-center dg-base">C</text>
      <text x="532" y="263" class="dg-center dg-base">G</text>
      <rect x="209" y="272" width="257" height="23" rx="5" class="dg-read"></rect>
      <text x="220" y="289" class="dg-center dg-base">G</text>
      <text x="272" y="289" class="dg-center dg-base">C</text>
      <text x="324" y="289" class="dg-center dg-base">A</text>
      <text x="376" y="289" class="dg-center dg-base">A</text>
      <text x="428" y="289" class="dg-center dg-base">T</text>
      <rect x="157" y="298" width="413" height="23" rx="5" class="dg-read"></rect>
      <text x="168" y="315" class="dg-center dg-base">T</text>
      <text x="220" y="315" class="dg-center dg-base">G</text>
      <text x="272" y="315" class="dg-center dg-base">C</text>
      <text x="324" y="315" class="dg-center dg-base dg-alt">G</text>
      <text x="376" y="315" class="dg-center dg-base">A</text>
      <text x="428" y="315" class="dg-center dg-base">T</text>
      <text x="480" y="315" class="dg-center dg-base">C</text>
      <text x="532" y="315" class="dg-center dg-base">G</text>
      <rect x="53" y="324" width="465" height="23" rx="5" class="dg-read"></rect>
      <text x="64" y="341" class="dg-center dg-base">A</text>
      <text x="116" y="341" class="dg-center dg-base">C</text>
      <text x="168" y="341" class="dg-center dg-base">T</text>
      <text x="220" y="341" class="dg-center dg-base">G</text>
      <text x="272" y="341" class="dg-center dg-base">C</text>
      <text x="324" y="341" class="dg-center dg-base">A</text>
      <text x="376" y="341" class="dg-center dg-base">A</text>
      <text x="428" y="341" class="dg-center dg-base">T</text>
      <text x="480" y="341" class="dg-center dg-base">C</text>
      <path d="M610 358 L610 374" class="dg-line"></path>
      <path d="M606 369 L610 374 L614 369" class="dg-line"></path>
      <path d="M324 358 L324 374" class="dg-line"></path>
      <path d="M320 369 L324 374 L328 369" class="dg-line"></path>
      <text x="610" y="395" class="dg-center">Only 1 read covers here</text>
      <text x="610" y="414" class="dg-center">→ low depth</text>
      <text x="324" y="395" class="dg-center dg-heading">About half the reads say G</text>
      <text x="324" y="414" class="dg-center dg-heading">→ evidence for heterozygous A/G</text>
      <text x="18" y="447" class="dg-muted">30× mean depth can still contain gaps.</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> Half the reads here support G where the reference has A. Real calls also depend on base
      quality, mapping quality and other evidence.
    </figcaption>
  </figure>
  <p>
    <strong>Try it:</strong> Open <a class="v2-link" href="#tools/coverage">Detailed Coverage</a> and choose an aligned file
    to check for low-depth regions.
  </p>
</section>
<section class="v2-section" id="quality" tabindex="-1">
  <SectionHeading anchor="quality" title="Base, mapping and genotype quality" />
  <ul>
    <li>
      <a class="v2-term" href="#learn/glossary/phred">Base quality</a> uses the logarithmic Phred scale per read letter: Q20
      estimates a 1-in-100 error rate and Q30 estimates 1 in 1,000.
    </li>
    <li>
      Mapping quality (<a class="v2-term" href="#learn/glossary/mapq">MAPQ</a>) scores confidence in where the whole
      read landed, dropping near zero inside duplicated sequence.
    </li>
    <li>
      Genotype quality (<a class="v2-term" href="#learn/glossary/gq">GQ</a>) scores how strongly stacked reads favor the
      called genotype over the runner-up.
    </li>
  </ul>
  <p>
    High scores do not rule out systematic alignment bias or sample <a
      class="v2-term"
      href="#learn/glossary/contamination"
    >
      contamination
    </a> from another person’s DNA. Roughly 1% of reads also remain unmapped, usually noisy read ends, sequence absent from
    the reference or harmless mouth bacteria from saliva.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    Open <a class="v2-link" href="#tools/read-quality">Read quality</a> for FASTQ inputs or
    <a class="v2-link" href="#tools/coverage">Detailed Coverage</a> for aligned files.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/reads">Read</a><a class="v2-link" href="#learn/glossary/depth">Depth</a><a
      class="v2-link"
      href="#learn/glossary/phred"
    >
      Phred
    </a><a class="v2-link" href="#learn/glossary/mapq">MAPQ</a>
  </div>
  <h2>Further reading</h2>
  <p>
    The H600 wiki describes the three <ExternalLink href="https://h600.org/wiki/Waves">
      waves of DNA testing
    </ExternalLink> and keeps a list of <ExternalLink href="https://wiki.h600.org/WGS+Test+Companies">
      whole-genome sequencing companies
    </ExternalLink>, including ones that have closed.
  </p>
</aside>
