<script lang="ts">
  import { taskHref, toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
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
    <title id="v2-diagram-5-title">{message("next.ui.routes.files.from-reads-to-an-interpreted-report")}</title>
    <desc id="v2-diagram-5-desc">
      {message("next.ui.routes.files.compressed-fastq-files-gb-for-a")}
    </desc>
    <text x="18" y="27" class="dg-heading">{message("next.ui.routes.files.short-read-human-genome")}</text>
    <rect x="18" y="48" width="324" height="96" rx="5" class="dg-panel"></rect>
    <text x="30" y="72" class="dg-heading">{message("next.ui.routes.files.fastq-compressed")}</text>
    <text x="30" y="94" class="dg-muted">{message("next.ui.routes.files.gb")}</text>
    <text x="30" y="113" class="dg-muted">{message("next.ui.routes.files.read-sequences-base-qualities")}</text>
    <text x="30" y="132" class="dg-muted">{message("next.ui.routes.files.no-reference-positions")}</text>
    <path d="M47 152 L47 186" class="dg-line"></path>
    <path d="M43 181 L47 186 L51 181" class="dg-line"></path>
    <text x="59" y="174" class="dg-muted">{message("next.ui.routes.files.align-add-placements")}</text>
    <rect x="18" y="195" width="324" height="115" rx="5" class="dg-panel"></rect>
    <text x="30" y="219" class="dg-heading">{message("next.ui.routes.files.bam-cram")}</text>
    <text x="30" y="241" class="dg-muted">{message("next.ui.routes.files.bam-gb-cram-tens-of-gb")}</text>
    <text x="30" y="260" class="dg-muted">{message("next.ui.routes.files.reads-qualities-placements")}</text>
    <text x="30" y="279" class="dg-muted">{message("next.ui.routes.files.cram-keep-the-exact-reference")}</text>
    <text x="30" y="298" class="dg-muted">{message("next.ui.routes.files.some-pipelines-reduce-quality-detail")}</text>
    <path d="M47 318 L47 352" class="dg-line"></path>
    <path d="M43 347 L47 352 L51 347" class="dg-line"></path>
    <text x="59" y="340" class="dg-muted">{message("next.ui.routes.files.call-infer-alleles")}</text>
    <rect x="18" y="361" width="324" height="96" rx="5" class="dg-panel"></rect>
    <text x="30" y="385" class="dg-heading">{message("next.ui.routes.files.vcf-compressed")}</text>
    <text x="30" y="407" class="dg-muted">{message("next.ui.routes.files.hundreds-of-mb")}</text>
    <text x="30" y="426" class="dg-muted">{message("next.ui.routes.files.called-genotypes-quality")}</text>
    <text x="30" y="445" class="dg-muted">{message("next.ui.routes.files.original-reads-not-retained-here")}</text>
    <path d="M47 465 L47 499" class="dg-line"></path>
    <path d="M43 494 L47 499 L51 494" class="dg-line"></path>
    <text x="59" y="487" class="dg-muted">{message("next.ui.routes.files.annotate-add-context")}</text>
    <rect x="18" y="508" width="324" height="96" rx="5" class="dg-panel"></rect>
    <text x="30" y="532" class="dg-heading">{message("next.ui.routes.files.report")}</text>
    <text x="30" y="554" class="dg-muted">{message("next.ui.routes.files.selected-findings-interpretation")}</text>
    <text x="30" y="573" class="dg-muted">{message("next.ui.routes.files.not-the-full-evidence")}</text>
    <text x="30" y="592" class="dg-muted">{message("next.ui.routes.files.keep-inputs-versions-and-settings")}</text>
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
    <title id="v2-diagram-6-title">{message("next.ui.routes.files.from-reads-to-an-interpreted-report")}</title>
    <desc id="v2-diagram-6-desc">
      {message("next.ui.routes.files.compressed-fastq-files-gb-for-a")}
    </desc>
    <text x="18" y="30" class="dg-heading">{message("next.ui.routes.files.short-read-human-genome")}</text>
    <rect x="18" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="93" y="103" class="dg-center dg-heading">{message("next.ui.routes.files.fastq")}</text>
    <text x="18" y="147" class="">{message("next.ui.routes.files.gb")}</text>
    <text x="18" y="166" class="">{message("next.ui.routes.files.compressed")}</text>
    <path d="M18 184 L168 184" class="dg-line"></path>
    <text x="18" y="212" class="dg-muted">{message("next.ui.routes.files.read-sequences")}</text>
    <text x="18" y="231" class="dg-muted">{message("next.ui.routes.files.base-qualities")}</text>
    <text x="18" y="250" class="dg-muted">{message("next.ui.routes.files.no-placements")}</text>
    <path d="M172 98 L192 98" class="dg-line"></path>
    <path d="M186 94 L192 98 L186 102" class="dg-line"></path>
    <text x="182" y="64" class="dg-center dg-muted">{message("next.ui.routes.files.align")}</text>
    <rect x="196" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="271" y="103" class="dg-center dg-heading">{message("next.ui.routes.files.bam-cram")}</text>
    <text x="196" y="147" class="">{message("next.ui.routes.files.bam-gb")}</text>
    <text x="196" y="166" class="">{message("next.ui.routes.files.cram-tens-of-gb")}</text>
    <path d="M196 184 L346 184" class="dg-line"></path>
    <text x="196" y="212" class="dg-muted">{message("next.ui.routes.files.reads-qualities")}</text>
    <text x="196" y="231" class="dg-muted">{message("next.ui.routes.files.placements")}</text>
    <text x="196" y="250" class="dg-muted">{message("next.ui.routes.files.cram-needs-the")}</text>
    <text x="196" y="269" class="dg-muted">{message("next.ui.routes.files.exact-reference")}</text>
    <path d="M350 98 L370 98" class="dg-line"></path>
    <path d="M364 94 L370 98 L364 102" class="dg-line"></path>
    <text x="360" y="64" class="dg-center dg-muted">{message("next.ui.routes.files.call")}</text>
    <rect x="374" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="449" y="103" class="dg-center dg-heading">VCF</text>
    <text x="374" y="147" class="">{message("next.ui.routes.files.hundreds-of-mb")}</text>
    <text x="374" y="166" class="">{message("next.ui.routes.files.compressed")}</text>
    <path d="M374 184 L524 184" class="dg-line"></path>
    <text x="374" y="212" class="dg-muted">{message("next.ui.routes.files.called-genotypes")}</text>
    <text x="374" y="231" class="dg-muted">{message("next.ui.routes.files.quality")}</text>
    <text x="374" y="250" class="dg-muted">{message("next.ui.routes.files.reads-stay-in")}</text>
    <text x="374" y="269" class="dg-muted">{message("next.ui.routes.files.your-input-files")}</text>
    <path d="M528 98 L548 98" class="dg-line"></path>
    <path d="M542 94 L548 98 L542 102" class="dg-line"></path>
    <text x="538" y="64" class="dg-center dg-muted">{message("next.ui.routes.files.annotate")}</text>
    <rect x="552" y="76" width="150" height="43" rx="5" class="dg-emphasis"></rect>
    <text x="627" y="103" class="dg-center dg-heading">{message("next.ui.routes.files.report")}</text>
    <text x="552" y="147" class="">{message("next.ui.routes.files.selected-findings")}</text>
    <text x="552" y="166" class="">{message("next.ui.routes.files.interpretation")}</text>
    <path d="M552 184 L702 184" class="dg-line"></path>
    <text x="552" y="212" class="dg-muted">{message("next.ui.routes.files.context-and-limits")}</text>
    <text x="552" y="231" class="dg-muted">{message("next.ui.routes.files.keep-inputs-and")}</text>
    <text x="552" y="250" class="dg-muted">{message("next.ui.routes.files.tool-settings-for")}</text>
    <text x="552" y="269" class="dg-muted">{message("next.ui.routes.files.later-reanalysis")}</text>
    <text x="18" y="311" class="dg-muted">
      {message("next.ui.routes.files.keep-read-evidence-some-pipelines-reduce")}
    </text>
    <text x="18" y="332" class="dg-muted">
      {message("next.ui.routes.files.use-the-same-reference-build-throughout")}
    </text>
  </svg>
  <figcaption>
    <strong>{message("next.ui.routes.files.illustration")}</strong>
    {message("next.ui.routes.files.original-reads-hold-the-full-evidence")}
  </figcaption>
</figure>
<section class="v2-section" id="fastq" tabindex="-1">
  <SectionHeading anchor="fastq" title={message("next.ui.routes.files.fastq-unplaced-reads-straight-from-the")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/fastq">{message("next.ui.routes.files.fastq")}</a>
    {message("next.ui.routes.files.fasta-with-quality-scores-holds-raw")}
  </p>
</section>
<section class="v2-section" id="alignment" tabindex="-1">
  <SectionHeading anchor="alignment" title={message("next.ui.routes.files.alignment-placing-every-read-on-a")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/align">{message("next.ui.routes.files.alignment")}</a>
    {message("next.ui.routes.files.maps-reads-onto-a-reference-genome")}
  </p>
</section>
<section class="v2-section" id="bam" tabindex="-1">
  <SectionHeading anchor="bam" title={message("next.ui.routes.files.bam-cram-aligned-reads-ready-to")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/bam">{message("next.ui.routes.files.bam")}</a>
    {message("next.ui.routes.files.binary-alignment-map-stores-every-read")}
    <a class="v2-term" href="/next/learn/glossary/cram">{message("next.ui.routes.files.cram")}</a>
    {message("next.ui.routes.files.compressed-reference-oriented-alignment-map-shrinks")}
  </p>
  <p>
    {message("next.ui.routes.files.converting-bam-to-cram-is-lossless")}
  </p>
</section>
<section class="v2-section" id="calling" tabindex="-1">
  <SectionHeading
    anchor="calling"
    title={message("next.ui.routes.files.variant-calling-inferring-genotypes-from-stacked")}
  />
  <p>
    <a class="v2-term" href="/next/learn/glossary/calling">{message("next.ui.routes.files.variant-callers")}</a>
    {message("next.ui.routes.files.bcftools-genome-analysis-toolkit-gatk-deepvariant")}
  </p>
</section>
<section class="v2-section" id="vcf" tabindex="-1">
  <SectionHeading anchor="vcf" title={message("next.ui.routes.files.vcf-gvcf-compact-variant-tables")} />
  <p>
    <a class="v2-term" href="/next/learn/glossary/vcf">VCF</a>
    {message("next.ui.routes.files.variant-call-format-drops-the-reads")}<a
      class="v2-term"
      href="/next/learn/glossary/gvcf"
    >
      {message("next.ui.routes.files.gvcf")}
    </a>{message("next.ui.routes.files.adds-confidence-blocks-across-non-variant")}
  </p>
  <p>
    <strong>{message("next.ui.routes.files.treat-any-position-missing-from-a")}</strong>
    {message("next.ui.routes.files.that-site-may-match-the-reference")}
    <a class="v2-link" href="/next/learn/variants/missing">
      {message("next.ui.routes.files.see-helen-s-example-in-the")}
    </a>.
  </p>
</section>
<section class="v2-section" id="indexes" tabindex="-1">
  <SectionHeading anchor="indexes" title={message("next.ui.routes.files.sidecar-index-files")} />
  <p>
    {message("next.ui.routes.files.an")}
    <a class="v2-term" href="/next/learn/glossary/index">{message("next.ui.routes.files.index")}</a>
    (<code>.bai</code>/<code>.csi</code>
    {message("next.ui.routes.files.for-bam")}
    <code>.crai</code>
    {message("next.ui.routes.files.for-cram")} <code>.tbi</code>/<code>.csi</code>
    {message("next.ui.routes.files.for-compressed-vcf")} <code>.fai</code>
    {message("next.ui.routes.files.for-fasta-maps-coordinates-to-file")}
  </p>
</section>
<section class="v2-section" id="reference" tabindex="-1">
  <SectionHeading anchor="reference" title={message("next.ui.routes.files.what-to-archive")} />
  <ul>
    <li>{message("next.ui.routes.files.your-bam-cram-or-fastq-if")}</li>
    <li>
      {message("next.ui.routes.files.the-exact")}
      <a class="v2-term" href="/next/learn/glossary/fasta">{message("next.ui.routes.files.fasta")}</a>
      {message("next.ui.routes.files.fast-all-bundle-name-and-checksum")}
    </li>
    <li>{message("next.ui.routes.files.your-vcf-or-gvcf-its-index")}</li>
  </ul>
  <p>
    {message("next.ui.routes.files.sorting-or-realigning-a-gb-genome")}
  </p>
</section>
<section class="v2-section" id="kits" tabindex="-1">
  <SectionHeading anchor="kits" title={message("next.ui.routes.files.exporting-consumer-dna-test-files")} />
  <p>
    {message("next.ui.routes.files.a-consumer")}
    <a class="v2-term" href="/next/learn/glossary/kit">{message("next.ui.routes.files.dna-test-file")}</a>
    {message("next.ui.routes.files.mb-lists-genotypes-at-fixed-chip")}
    <a class="v2-link" href="/next/learn/privacy/sharing">{message("next.ui.routes.files.privacy-sharing")}</a>{message(
      "next.ui.routes.files.since-upload-rules-vary-by-service"
    )}
  </p>
</section>
<section class="v2-section" id="computing" tabindex="-1">
  <SectionHeading anchor="computing" title={message("next.ui.routes.files.hardware-and-software-dependencies")} />
  <p>
    {message("next.ui.routes.files.heavy-runs-lean-on")}
    <a class="v2-term" href="/next/learn/glossary/cpu">{message("next.ui.routes.files.cpu")}</a>
    {message("next.ui.routes.files.central-processing-unit-threads-fast-disk")}
    <a class="v2-term" href="/next/learn/glossary/ram">{message("next.ui.routes.files.ram")}</a>
    {message("next.ui.routes.files.random-access-memory-a")}
    <a class="v2-term" href="/next/learn/glossary/gpu">{message("next.ui.routes.files.gpu")}</a>
    {message("next.ui.routes.files.graphics-processing-unit-helps-only-tools")}
    <code>--no-prefer-native-gpu</code>
    {message("next.ui.routes.files.or")} <code>prefer_native_gpu = false</code>
    {message("next.ui.routes.files.in")} <code>config.toml</code>{message(
      "next.ui.routes.files.to-force-cpu-parabricks-is-a"
    )}
  </p>
  <p>
    {message("next.ui.routes.files.wgs-extract-checks-for-tools-before")}
    <a class="v2-link" href="/classic/">{message("next.ui.routes.files.open-classic")}</a>
    {message("next.ui.routes.files.to-see-what-s-installed-and")}
    <a class="v2-term" href="/next/learn/glossary/pixi">{message("next.ui.routes.files.pixi-environments")}</a>.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.files.try-it")} />
  <p>
    <a class="v2-link" href="/next/add">{message("next.ui.routes.files.add-files")}</a>
    {message("next.ui.routes.files.from-your-lab-or-choose-an")}
    <a class="v2-link" href={taskHref("convert")}>{message("next.ui.routes.files.convert")}</a>
    {message("next.ui.routes.files.to-compare-bam-and")}
    <TermLink term="cram" />{message("next.ui.routes.files.open")}
    <a class="v2-link" href={toolTaskHref("call-variants")}>{message("next.ui.routes.files.variant-calling")}</a>
    {message("next.ui.routes.files.to-inspect-caller-inputs")}
  </p>
  <h2>{message("next.ui.routes.files.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="/next/learn/glossary/fastq">{message("next.ui.routes.files.fastq")}</a><a
      class="v2-link"
      href="/next/learn/glossary/bam"
    >
      {message("next.ui.routes.files.bam")}
    </a><a class="v2-link" href="/next/learn/glossary/cram">
      {message("next.ui.routes.files.cram")}
    </a><a class="v2-link" href="/next/learn/glossary/vcf">VCF</a><a class="v2-link" href="/next/learn/glossary/index">
      {message("next.ui.routes.files.index-2")}
    </a>
  </div>
  <h2>{message("next.ui.routes.files.further-reading")}</h2>
  <p>
    {message("next.ui.routes.files.the-h600-wiki-explains-each-format")}
    <ExternalLink href="https://h600.org/wiki/Sequencing+File+Formats">
      {message("next.ui.routes.files.sequencing-file-formats")}
    </ExternalLink>
    {message("next.ui.routes.files.page-and-lists-chip-test-companies")}
    <ExternalLink href="https://h600.org/wiki/Microarray+Test+Companies">
      {message("next.ui.routes.files.microarray-test-companies")}
    </ExternalLink>.
  </p>
</aside>
