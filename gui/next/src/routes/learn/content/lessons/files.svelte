<script lang="ts">
  import ExternalLink from "../../ExternalLink.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
  import TermLink from "../../TermLink.svelte";
</script>

<figure data-diagram="file-journey" class="v2-section v2-diagram">
  <svg
    viewBox="0 0 360 620"
    width="360"
    height="620"
    class="dg-narrow"
    role="img"
    aria-labelledby="v2-diagram-5-title"
    aria-describedby="v2-diagram-5-desc"
    focusable="false"
  >
    <title id="v2-diagram-5-title">From reads to an interpreted report</title>
    <desc id="v2-diagram-5-desc">
      Compressed FASTQ files (~30–100 GB for a 30× short-read human genome) store read sequences and base qualities
      before alignment. Alignment writes a BAM (~60–100 GB) or CRAM (tens of GB) that keeps the reads and adds reference
      positions; decoding a CRAM later requires the exact reference it was built against. Variant calling writes a
      compressed VCF (hundreds of MB) of called genotypes and quality scores without the underlying reads, and
      annotation summarises selected findings in a report. File sizes vary with depth and compression.
    </desc>
    <text x="18" y="27" class="dg-heading">30× short-read human genome</text>
    <rect x="18" y="48" width="324" height="96" rx="5" class="dg-panel"></rect>
    <text x="30" y="72" class="dg-heading">FASTQ · compressed</text>
    <text x="30" y="94" class="dg-muted">~30–100 GB</text>
    <text x="30" y="113" class="dg-muted">Read sequences + base qualities</text>
    <text x="30" y="132" class="dg-muted">No reference positions</text>
    <path d="M47 152 L47 186" class="dg-line"></path>
    <path d="M43 181 L47 186 L51 181" class="dg-line"></path>
    <text x="59" y="174" class="dg-muted">Align: add placements</text>
    <rect x="18" y="195" width="324" height="115" rx="5" class="dg-panel"></rect>
    <text x="30" y="219" class="dg-heading">BAM / CRAM</text>
    <text x="30" y="241" class="dg-muted">BAM ~60–100 GB; CRAM tens of GB</text>
    <text x="30" y="260" class="dg-muted">Reads + qualities + placements</text>
    <text x="30" y="279" class="dg-muted">CRAM: keep the exact reference</text>
    <text x="30" y="298" class="dg-muted">Some pipelines reduce quality detail</text>
    <path d="M47 318 L47 352" class="dg-line"></path>
    <path d="M43 347 L47 352 L51 347" class="dg-line"></path>
    <text x="59" y="340" class="dg-muted">Call: infer alleles</text>
    <rect x="18" y="361" width="324" height="96" rx="5" class="dg-panel"></rect>
    <text x="30" y="385" class="dg-heading">VCF · compressed</text>
    <text x="30" y="407" class="dg-muted">Hundreds of MB</text>
    <text x="30" y="426" class="dg-muted">Called genotypes + quality</text>
    <text x="30" y="445" class="dg-muted">Original reads not retained here</text>
    <path d="M47 465 L47 499" class="dg-line"></path>
    <path d="M43 494 L47 499 L51 494" class="dg-line"></path>
    <text x="59" y="487" class="dg-muted">Annotate: add context</text>
    <rect x="18" y="508" width="324" height="96" rx="5" class="dg-panel"></rect>
    <text x="30" y="532" class="dg-heading">Report</text>
    <text x="30" y="554" class="dg-muted">Selected findings + interpretation</text>
    <text x="30" y="573" class="dg-muted">Not the full evidence</text>
    <text x="30" y="592" class="dg-muted">Keep inputs, versions and settings</text>
  </svg>
  <svg
    viewBox="0 0 720 340"
    width="720"
    height="340"
    class="dg-wide"
    role="img"
    aria-labelledby="v2-diagram-6-title"
    aria-describedby="v2-diagram-6-desc"
    focusable="false"
  >
    <title id="v2-diagram-6-title">From reads to an interpreted report</title>
    <desc id="v2-diagram-6-desc">
      Compressed FASTQ files (~30–100 GB for a 30× short-read human genome) store read sequences and base qualities
      before alignment. Alignment writes a BAM (~60–100 GB) or CRAM (tens of GB) that keeps the reads and adds reference
      positions; decoding a CRAM later requires the exact reference it was built against. Variant calling writes a
      compressed VCF (hundreds of MB) of called genotypes and quality scores without the underlying reads, and
      annotation summarises selected findings in a report. File sizes vary with depth and compression.
    </desc>
    <text x="18" y="30" class="dg-heading">30× short-read human genome</text>
    <rect x="18" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="93" y="103" class="dg-center dg-heading">FASTQ</text>
    <text x="18" y="147" class="">~30–100 GB</text>
    <text x="18" y="166" class="">compressed</text>
    <path d="M18 184 L168 184" class="dg-line"></path>
    <text x="18" y="212" class="dg-muted">Read sequences</text>
    <text x="18" y="231" class="dg-muted">+ base qualities</text>
    <text x="18" y="250" class="dg-muted">No placements</text>
    <path d="M172 98 L192 98" class="dg-line"></path>
    <path d="M186 94 L192 98 L186 102" class="dg-line"></path>
    <text x="182" y="64" class="dg-center dg-muted">Align</text>
    <rect x="196" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="271" y="103" class="dg-center dg-heading">BAM / CRAM</text>
    <text x="196" y="147" class="">BAM ~60–100 GB</text>
    <text x="196" y="166" class="">CRAM tens of GB</text>
    <path d="M196 184 L346 184" class="dg-line"></path>
    <text x="196" y="212" class="dg-muted">Reads + qualities</text>
    <text x="196" y="231" class="dg-muted">+ placements</text>
    <text x="196" y="250" class="dg-muted">CRAM needs the</text>
    <text x="196" y="269" class="dg-muted">exact reference</text>
    <path d="M350 98 L370 98" class="dg-line"></path>
    <path d="M364 94 L370 98 L364 102" class="dg-line"></path>
    <text x="360" y="64" class="dg-center dg-muted">Call</text>
    <rect x="374" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="449" y="103" class="dg-center dg-heading">VCF</text>
    <text x="374" y="147" class="">Hundreds of MB</text>
    <text x="374" y="166" class="">compressed</text>
    <path d="M374 184 L524 184" class="dg-line"></path>
    <text x="374" y="212" class="dg-muted">Called genotypes</text>
    <text x="374" y="231" class="dg-muted">+ quality</text>
    <text x="374" y="250" class="dg-muted">Reads stay in</text>
    <text x="374" y="269" class="dg-muted">your input files</text>
    <path d="M528 98 L548 98" class="dg-line"></path>
    <path d="M542 94 L548 98 L542 102" class="dg-line"></path>
    <text x="538" y="64" class="dg-center dg-muted">Annotate</text>
    <rect x="552" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="627" y="103" class="dg-center dg-heading">Report</text>
    <text x="552" y="147" class="">Selected findings</text>
    <text x="552" y="166" class="">+ interpretation</text>
    <path d="M552 184 L702 184" class="dg-line"></path>
    <text x="552" y="212" class="dg-muted">Context and limits</text>
    <text x="552" y="231" class="dg-muted">Keep inputs and</text>
    <text x="552" y="250" class="dg-muted">tool settings for</text>
    <text x="552" y="269" class="dg-muted">later reanalysis</text>
    <text x="18" y="311" class="dg-muted">Keep read evidence: some pipelines reduce quality detail.</text>
    <text x="18" y="332" class="dg-muted">Use the same reference build throughout.</text>
  </svg>
  <figcaption>
    <strong>Illustration.</strong> Original reads hold the full evidence if you reanalyse later; keep them when storage allows.
  </figcaption>
</figure>
<section class="v2-section" id="fastq" tabindex="-1">
  <SectionHeading anchor="fastq" title="FASTQ: unplaced reads straight from the sequencer" />
  <p>
    <a class="v2-term" href="#learn/glossary/fastq">FASTQ</a> (FASTA with Quality scores) holds raw DNA (deoxyribonucleic
    acid) reads before chromosome positions are assigned, storing each read’s name, bases and per-base quality string. Paired-end
    runs arrive as compressed R1 and R2 files (~30–100 GB total at 30×; a fictional set might contain two 38.5 GB files).
  </p>
</section>
<section class="v2-section" id="alignment" tabindex="-1">
  <SectionHeading anchor="alignment" title="Alignment: placing every read on a reference map" />
  <p>
    <a class="v2-term" href="#learn/glossary/align">Alignment</a> maps reads onto a reference genome using Burrows-Wheeler
    Aligner tools (bwa, bwa-mem2 or bwa-mem3) for short reads or minimap2 for long reads. Realigning Gordon’s 38× genome onto
    GRCh38 (build 38) takes hours and heavy scratch space, and reads inside near-identical repeats still keep low mapping
    confidence.
  </p>
</section>
<section class="v2-section" id="bam" tabindex="-1">
  <SectionHeading anchor="bam" title="BAM & CRAM: aligned reads ready to inspect" />
  <p>
    <a class="v2-term" href="#learn/glossary/bam">BAM</a> (Binary Alignment Map) stores every read with its chromosome
    coordinate and qualities, taking 60–100 GB at 30–38× (71.2 GB for Alex; 92.4 GB for Gordon).
    <a class="v2-term" href="#learn/glossary/cram">CRAM</a> (Compressed Reference-oriented Alignment Map) shrinks the same
    alignments to 16.8 GB on Reginald’s 31× genome by storing differences against the reference, so decoding a CRAM later
    requires that exact reference file.
  </p>
  <p>
    Converting BAM to CRAM is lossless unless you turn on quality binning, which permanently coarsens per-base quality
    scores. Verify and back up a new CRAM before deleting a source BAM.
  </p>
</section>
<section class="v2-section" id="calling" tabindex="-1">
  <SectionHeading anchor="calling" title="Variant calling: inferring genotypes from stacked reads" />
  <p>
    <a class="v2-term" href="#learn/glossary/calling">Variant callers</a> (bcftools, Genome Analysis Toolkit / GATK, DeepVariant)
    weigh stacked reads to infer alleles, using models matched to your sequencing platform and the copy count of X, Y and
    mtDNA (mitochondrial DNA). Standard callers target single-base changes and short indels; structural changes and repeat
    expansions need specialized callers.
  </p>
</section>
<section class="v2-section" id="vcf" tabindex="-1">
  <SectionHeading anchor="vcf" title="VCF & gVCF: compact variant tables" />
  <p>
    <a class="v2-term" href="#learn/glossary/vcf">VCF</a> (Variant Call Format) drops the reads and stores only
    coordinates, genotypes and quality scores. Helen’s 4.9 million DeepVariant calls fit in 148 MB, at the cost of no
    longer having reads to realign onto newer builds. A genomic VCF (<a class="v2-term" href="#learn/glossary/gvcf">
      gVCF
    </a>) adds confidence blocks across non-variant stretches.
  </p>
  <p>
    <strong>Treat any position missing from a variant-only VCF as unknown, never as reference (0/0).</strong> That site
    may match the reference, lack read coverage or have failed filtering.
    <a class="v2-link" href="#learn/variants/missing">See Helen’s example in the next lesson</a>.
  </p>
</section>
<section class="v2-section" id="indexes" tabindex="-1">
  <SectionHeading anchor="indexes" title="Sidecar index files" />
  <p>
    An <a class="v2-term" href="#learn/glossary/index">index</a> (<code>.bai</code>/<code>.csi</code> for BAM,
    <code>.crai</code>
    for CRAM, <code>.tbi</code>/<code>.csi</code> for compressed VCF, <code>.fai</code> for FASTA) maps coordinates to file
    offsets so tools can jump straight to a gene without scanning the whole file. Keep each index beside its data file (Alex’s
    BAM is waiting on a missing index) and rebuild it if the file changes. Multi-gigabyte aligner indexes live separately
    in the reference library.
  </p>
</section>
<section class="v2-section" id="reference" tabindex="-1">
  <SectionHeading anchor="reference" title="What to archive" />
  <ul>
    <li>Your BAM, CRAM or FASTQ if storage allows, since newer callers and lineage updates go back to the reads.</li>
    <li>
      The exact <a class="v2-term" href="#learn/glossary/fasta">FASTA</a> (FAST-All) bundle name and checksum (~3 GB uncompressed)
      needed to decode any CRAM.
    </li>
    <li>Your VCF or gVCF, its index and the run manifest recording which tool versions produced it.</li>
  </ul>
  <p>
    Sorting or realigning a 70–90 GB genome also needs generous temporary space on an SSD (solid-state drive) while the
    job runs.
  </p>
</section>
<section class="v2-section" id="kits" tabindex="-1">
  <SectionHeading anchor="kits" title="Exporting consumer DNA-test files" />
  <p>
    A consumer <a class="v2-term" href="#learn/glossary/kit">DNA-test file</a> (~25 MB) lists genotypes at ~600,000
    fixed chip markers. WGS Extract can export compatible 23andMe, AncestryDNA, MyHeritage and FamilyTreeDNA files from
    sequencing data, leaving uncovered sites blank. Conversion only goes one way: you cannot reconstruct whole-genome
    reads from a chip file. Before uploading an export to a matching site, read
    <a class="v2-link" href="#learn/privacy/sharing">Privacy &amp; sharing</a>, since upload rules vary by service.
  </p>
</section>
<section class="v2-section" id="computing" tabindex="-1">
  <SectionHeading anchor="computing" title="Hardware and software dependencies" />
  <p>
    Heavy runs lean on <a class="v2-term" href="#learn/glossary/cpu">CPU</a> (central processing unit) threads, fast
    disk and 16–32+ GB of <a class="v2-term" href="#learn/glossary/ram">RAM</a> (random-access memory). A
    <a class="v2-term" href="#learn/glossary/gpu">GPU</a>
    (graphics processing unit) helps only tools built for it. The default Windows x86-64 Pixi environment includes wgse-bwa.
    It uses NVIDIA CUDA automatically if the driver, RAM and Windows commit checks pass; otherwise it runs on CPU. Use
    <code>--no-prefer-native-gpu</code>
    (or <code>prefer_native_gpu = false</code> in <code>config.toml</code>) to force CPU. Parabricks is a separate
    Linux/Docker option.
  </p>
  <p>
    WGS Extract checks for tools before starting. <a class="v2-link" href="/classic/">Open Classic</a> to see what’s
    installed and manage optional <a class="v2-term" href="#learn/glossary/pixi">Pixi environments</a>.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    <a class="v2-link" href="#add">Add files</a> from your lab, or choose an existing file in
    <a class="v2-link" href="#convert">Convert</a>
    to compare BAM and <TermLink term="cram" />. Open <a class="v2-link" href="#tools/call-variants">Variant calling</a> to
    inspect caller inputs.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/fastq">FASTQ</a><a class="v2-link" href="#learn/glossary/bam">BAM</a><a
      class="v2-link"
      href="#learn/glossary/cram"
    >
      CRAM
    </a><a class="v2-link" href="#learn/glossary/vcf">VCF</a><a class="v2-link" href="#learn/glossary/index">Index</a>
  </div>
  <h2>Further reading</h2>
  <p>
    The H600 wiki explains each format in more depth on its <ExternalLink
      href="https://h600.org/wiki/Sequencing+File+Formats"
    >
      Sequencing File Formats
    </ExternalLink> page, and lists chip-test companies and what their files contain on <ExternalLink
      href="https://h600.org/wiki/Microarray+Test+Companies"
    >
      Microarray Test Companies
    </ExternalLink>.
  </p>
</aside>
