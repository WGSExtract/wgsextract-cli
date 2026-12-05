<script lang="ts">
  import ExternalLink from "../../ExternalLink.svelte";
  import ExamplePanel from "../../ExamplePanel.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="types" tabindex="-1">
  <SectionHeading anchor="types" title="From single-letter swaps to large rearrangements" />
  <ul>
    <li>
      Single-nucleotide variants (<a class="v2-term" href="#learn/glossary/snv">SNVs</a>) swap one DNA (deoxyribonucleic
      acid) base for another (4.1 million in Helen’s VCF); common population SNVs are called single-nucleotide
      polymorphisms (<a class="v2-term" href="#learn/glossary/snp">SNPs</a>).
    </li>
    <li>
      Insertions and deletions (<a class="v2-term" href="#learn/glossary/indel">indels</a>) add or remove short
      stretches under ~50 bases (~800,000 in Helen’s file).
    </li>
    <li>
      Structural variants (<a class="v2-term" href="#learn/glossary/sv">SVs</a>) rearrange 50+ bases via deletions,
      duplications, inversions or translocations.
    </li>
    <li>
      Copy-number variants (<a class="v2-term" href="#learn/glossary/cnv">CNVs</a>) delete or duplicate whole segments,
      altering copy count.
    </li>
    <li>
      Short tandem repeats (<a class="v2-term" href="#learn/glossary/str">STRs</a>) repeat motifs like <code>CAG</code>;
      long expansions outgrow short reads and need specialist callers or lab assays.
    </li>
  </ul>
  <p>
    Catalogued sites have a Reference SNP cluster identifier (<a class="v2-term" href="#learn/glossary/rsid">rsID</a>)
    such as <code>rs429358</code> from dbSNP (Single Nucleotide Polymorphism Database). An rsID only means the position has
    been catalogued: millions of harmless common variants have one, and rare personal changes often do not.
  </p>
</section>
<section class="v2-section" id="genotype" tabindex="-1">
  <SectionHeading anchor="genotype" title="Reading 0/0, 0/1 and 1/1 genotypes" />
  <p>
    A <a class="v2-term" href="#learn/glossary/genotype">genotype</a> codes the reference allele as <code>0</code> and
    alternate alleles as <code>1</code>, <code>2</code> and so on. With reference A and alternate G on an autosome:
  </p>
  <ul>
    <li><code>0/0</code> = A/A, homozygous reference.</li>
    <li><code>0/1</code> = A/G, heterozygous (one of each).</li>
    <li><code>1/1</code> = G/G, homozygous alternate.</li>
    <li><code>./.</code> = uncalled due to missing or weak reads.</li>
  </ul>
  <p>
    <a class="v2-term" href="#learn/glossary/zygosity">Zygosity</a> states whether two copies match or differ;
    <a class="v2-term" href="#learn/glossary/ploidy">ploidy</a>
    counts chromosome copies at that locus. Outside the shared X/Y pseudoautosomal tips, Reginald has one X and one Y, so
    calls there are haploid (written <code>1</code>, not <code>1/1</code>).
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
      <title id="v2-diagram-7-title">Two chromosome copies, one position</title>
      <desc id="v2-diagram-7-desc">
        At a two-copy site with reference A and first alternate G, the two illustrated chromosome copies carry A and A
        for genotype 0/0, A and G for 0/1, or G and G for 1/1. A slash does not identify which parent supplied an
        allele. A missing genotype, dot slash dot, is not A/A. Below, sequence examples compare reference ACT with an
        SNV AGT, an insertion ACGT, and a deletion AT; dashes show alignment gaps for teaching, not literal VCF allele
        notation.
      </desc>
      <text x="18" y="27" class="dg-heading">Two copies · REF = A · ALT = G</text>
      <text x="68" y="66" class="dg-center dg-heading">0/0</text>
      <path d="M32 112 L54 112" class="dg-chromosome-line"></path>
      <path d="M82 112 L104 112" class="dg-chromosome-line"></path>
      <rect x="55" y="99" width="26" height="26" rx="5" class="dg-panel"></rect>
      <text x="68" y="118" class="dg-center dg-base">A</text>
      <path d="M32 142 L54 142" class="dg-chromosome-line"></path>
      <path d="M82 142 L104 142" class="dg-chromosome-line"></path>
      <rect x="55" y="129" width="26" height="26" rx="5" class="dg-panel"></rect>
      <text x="68" y="148" class="dg-center dg-base">A</text>
      <text x="68" y="180" class="dg-center">A / A</text>
      <text x="180" y="66" class="dg-center dg-heading">0/1</text>
      <path d="M144 112 L166 112" class="dg-chromosome-line"></path>
      <path d="M194 112 L216 112" class="dg-chromosome-line"></path>
      <rect x="167" y="99" width="26" height="26" rx="5" class="dg-panel"></rect>
      <text x="180" y="118" class="dg-center dg-base">A</text>
      <path d="M144 142 L166 142" class="dg-chromosome-line"></path>
      <path d="M194 142 L216 142" class="dg-chromosome-line"></path>
      <rect x="167" y="129" width="26" height="26" rx="5" class="dg-highlight"></rect>
      <text x="180" y="148" class="dg-center dg-base">G</text>
      <text x="180" y="180" class="dg-center">A / G</text>
      <text x="292" y="66" class="dg-center dg-heading">1/1</text>
      <path d="M256 112 L278 112" class="dg-chromosome-line"></path>
      <path d="M306 112 L328 112" class="dg-chromosome-line"></path>
      <rect x="279" y="99" width="26" height="26" rx="5" class="dg-highlight"></rect>
      <text x="292" y="118" class="dg-center dg-base">G</text>
      <path d="M256 142 L278 142" class="dg-chromosome-line"></path>
      <path d="M306 142 L328 142" class="dg-chromosome-line"></path>
      <rect x="279" y="129" width="26" height="26" rx="5" class="dg-highlight"></rect>
      <text x="292" y="148" class="dg-center dg-base">G</text>
      <text x="292" y="180" class="dg-center">G / G</text>
      <text x="18" y="211" class="dg-muted">0/1: heterozygous (one of each allele).</text>
      <text x="18" y="230" class="dg-muted">./. means no complete call, not A/A.</text>
      <text x="18" y="275" class="dg-heading">Three small sequence changes</text>
      <text x="152" y="306" class="dg-center dg-muted">Reference</text>
      <text x="285" y="306" class="dg-center dg-muted">Changed</text>
      <text x="18" y="339" class="">SNV</text>
      <text x="152" y="339" class="dg-center dg-base">A C T</text>
      <text x="220" y="339" class="dg-center dg-muted">→</text>
      <text x="285" y="339" class="dg-center dg-base">A G T</text>
      <text x="18" y="382" class="">Insertion</text>
      <text x="152" y="382" class="dg-center dg-base">A C – T</text>
      <text x="220" y="382" class="dg-center dg-muted">→</text>
      <text x="285" y="382" class="dg-center dg-base">A C G T</text>
      <text x="18" y="425" class="">Deletion</text>
      <text x="152" y="425" class="dg-center dg-base">A C T</text>
      <text x="220" y="425" class="dg-center dg-muted">→</text>
      <text x="285" y="425" class="dg-center dg-base">A – T</text>
      <text x="18" y="466" class="dg-muted">Dashes show gaps in this alignment.</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> In a VCF genotype, 0 means REF and 1 means the first ALT. The sequence alignments show
      how each small change compares with the reference.
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="missing" tabindex="-1">
  <SectionHeading anchor="missing" title="Why an unlisted site in a plain VCF stays unknown" />
  <p>
    If position 100 is absent from Helen’s variant-only VCF, she might match the reference (<code>0/0</code>), have zero
    read coverage at that base or have had a noisy call filtered out. Without her BAM (Binary Alignment Map), CRAM
    (Compressed Reference-oriented Alignment Map) or a reference-block
    <a class="v2-term" href="#learn/glossary/gvcf">gVCF</a> (Genomic VCF), nothing in her 148 MB file tells a clean reference
    call apart from a blind spot.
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
      <title id="v2-diagram-8-title">A missing VCF row is not a reference call</title>
      <desc id="v2-diagram-8-desc">
        A simplified variant-only VCF has rows at positions 99 and 101, but no row at position 100. Three possible
        explanations follow: no usable reads, a call removed by filtering, or evidence that really supported the
        reference A/A. The missing row alone cannot choose among these possibilities. Position 100 is therefore unknown
        from this file, not automatically genotype 0/0; assessed gVCF blocks or suitable reads can provide additional
        evidence.
      </desc>
      <text x="18" y="27" class="dg-heading">A variant-only VCF</text>
      <rect x="18" y="48" width="324" height="136" rx="5" class="dg-panel"></rect>
      <text x="30" y="74" class="dg-muted">Position</text>
      <text x="150" y="74" class="dg-muted">REF</text>
      <text x="220" y="74" class="dg-muted">ALT</text>
      <text x="287" y="74" class="dg-muted">GT</text>
      <text x="30" y="104" class="dg-base">99</text>
      <text x="150" y="104" class="dg-base">C</text>
      <text x="220" y="104" class="dg-base">T</text>
      <text x="287" y="104" class="dg-base">0/1</text>
      <text x="30" y="163" class="dg-base">101</text>
      <text x="150" y="163" class="dg-base">G</text>
      <text x="220" y="163" class="dg-base">A</text>
      <text x="287" y="163" class="dg-base">1/1</text>
      <path d="M30 130 L330 130" class="dg-dashed"></path>
      <text x="180" y="212" class="dg-center dg-heading">Position 100 has no row</text>
      <path d="M180 222 L180 243" class="dg-line"></path>
      <path d="M176 238 L180 243 L184 238" class="dg-line"></path>
      <rect x="18" y="252" width="324" height="96" rx="5" class="dg-panel"></rect>
      <text x="30" y="277" class="">No usable reads?</text>
      <text x="30" y="296" class="">A call removed by filtering?</text>
      <text x="30" y="315" class="">Actually reference (A/A)?</text>
      <text x="180" y="382" class="dg-center dg-heading">From absence alone: unknown</text>
      <text x="180" y="403" class="dg-center dg-muted">Do not fill the gap with 0/0.</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> An absent VCF row has several possible explanations. Check suitable read evidence or
      assessed gVCF blocks before calling it reference.
    </figcaption>
  </figure>
  <p>
    <strong>Next:</strong> Compare the
    <a class="v2-link" href="#learn/variants/read-support-example">read support examples</a>. An empty lookup does not
    mean <code>0/0</code>.
  </p>
</section>
<section class="v2-section" id="confidence" tabindex="-1">
  <SectionHeading anchor="confidence" title="Checking the reads behind a call" />
  <p>
    A <code>PASS</code> flag only means routine caller thresholds were met. Before trusting a surprising call, check its
    depth, mapping quality, genotype quality (GQ) and allele balance: genuine autosomal <code>0/1</code> calls usually split
    reads near 50/50, not 2 out of 35.
  </p>
  <p>
    Reads from repetitive DNA can misalign onto coordinates carrying serious <a
      class="v2-term"
      href="#learn/glossary/clinvar"
    >
      ClinVar
    </a>
    (Clinical Variation database) entries, because ClinVar stars rate the published literature on a variant, not whether your
    reads landed in the right place. Similarly, an apparent
    <a class="v2-term" href="#learn/glossary/denovo">de novo</a> variant in Reginald that neither Gordon nor Helen shows is
    most often a missed parent call or repeat artifact, with rare parental mosaicism as another possibility. Research files
    are not clinical diagnoses, so confirm any medically concerning call with a clinician or genetic counsellor.
  </p>
  <p>
    The <a class="v2-link" href="#viewer">Genome viewer</a> lays local reads out under the reference. The <ExternalLink
      href="https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#inspect-the-reads"
    >
      guide to inspecting reads
    </ExternalLink> explains these checks in more detail.
  </p>
  <ExamplePanel
    id="read-support-example"
    title="Example: three patterns in aligned reads"
    note="These invented read patterns illustrate what to inspect. They are not thresholds or results from the viewer."
    disclosure="Compare read patterns"
  >
    <dl>
      <dt>Only one strand</dt>
      <dd>
        The alternate base appears in 2 of 35 reads, both on the same strand near the read ends. Look for strand bias or
        a sequencing error before trusting the call.
      </dd>
      <dt>Two plausible placements</dt>
      <dd>
        Alternate reads cluster in a repeat and have low mapping quality. The signal may come from a similar sequence
        elsewhere.
      </dd>
      <dt>Possible new variant</dt>
      <dd>
        The child has 16 alternate reads of 34 on both strands. Both parents have usable coverage and only reference
        reads. That supports a candidate, but it does not prove a new variant.
      </dd>
    </dl>
    {#snippet actions()}
      <p>Use the <a class="v2-link" href="#viewer">Genome viewer</a> to inspect your own aligned reads.</p>
    {/snippet}
  </ExamplePanel>
</section>
<section class="v2-section" id="phasing" tabindex="-1">
  <SectionHeading anchor="phasing" title="Phasing and imputation" />
  <p>
    <a class="v2-term" href="#learn/glossary/phasing">Phasing</a> links variants onto individual parental chromosomes,
    writing <code>0|1</code> inside phase blocks built from long reads or trio comparisons across Gordon, Helen and Reginald.
  </p>
  <p>
    <a class="v2-term" href="#learn/glossary/imputation">Imputation</a> estimates untyped common markers on microarrays or
    low-pass runs from population reference panels. Because those genotypes are inferred statistically from shared haplotypes,
    imputation misses rare personal variants and can guess wrong at individual sites.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    Open <a class="v2-link" href="#tools/vcf-quality">VCF quality</a> for call statistics, or
    <a class="v2-link" href="#tools/variant-table">Variant table</a> to inspect the fields your VCF contains.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/genotype">Genotype</a><a class="v2-link" href="#learn/glossary/ploidy">
      Ploidy
    </a><a class="v2-link" href="#learn/glossary/gq">GQ</a><a class="v2-link" href="#learn/glossary/sv">SV</a><a
      class="v2-link"
      href="#learn/glossary/imputation"
    >
      Imputation
    </a>
  </div>
</aside>
