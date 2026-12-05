<script lang="ts">
  import ExternalLink from "../../ExternalLink.svelte";
  import ExamplePanel from "../../ExamplePanel.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<aside class="v2-sheet v2-sheet__pad v2-section">
  <strong>Before acting on anything health-related</strong>
  <p>
    WGS Extract runs research tools on personal files; its outputs are not clinical diagnoses and cannot rule a
    condition out. Do not change medications or screening based on results here. Bring any concerning finding to a
    physician or genetic counsellor, who can arrange accredited clinical testing.
  </p>
</aside>
<section class="v2-section" id="annotation" tabindex="-1">
  <SectionHeading anchor="annotation" title="How annotation labels a raw variant" />
  <p>
    <a class="v2-term" href="#learn/glossary/annotation">Annotation</a> tools such as Ensembl’s Variant Effect Predictor
    (<a class="v2-term" href="#learn/glossary/vep">VEP</a>) compare each variant in a VCF (Variant Call Format) file
    against known gene transcripts, estimating how the DNA (deoxyribonucleic acid) change affects RNA (ribonucleic acid)
    or protein sequence and attaching population frequencies and clinical records. A
    <a class="v2-term" href="#learn/glossary/missense">missense</a> variant swaps one amino acid in a protein; many are benign,
    and the same variant can receive different labels on alternate transcripts of one gene.
  </p>
</section>
<section class="v2-section" id="clinvar" tabindex="-1">
  <SectionHeading anchor="clinvar" title="Reading ClinVar entries and review stars" />
  <p>
    <a class="v2-term" href="#learn/glossary/clinvar">ClinVar</a> (Clinical Variation database) gathers lab
    interpretations. Review status ranges from zero to four stars and reflects the review process, not the strength of
    the reads in your file. Check the disorder, stars, dates and inheritance together: one copy of a recessive
    disease-associated allele (<code>0/1</code>) usually indicates carrier status, and many dominant variants show
    incomplete penetrance, meaning not everyone with the variant develops the condition.
  </p>
  <p>
    Sparse or divided evidence earns a variant of uncertain significance (<a class="v2-term" href="#learn/glossary/vus">
      VUS
    </a>) label, which guidelines treat as unactionable alone. Reports also cite the American College of Medical
    Genetics and Genomics (<a class="v2-term" href="#learn/glossary/acmg">ACMG</a>) in two ways: the ACMG Secondary
    Findings list of actionable genes, and the joint ACMG and Association for Molecular Pathology (<a
      class="v2-term"
      href="#learn/glossary/amp"
    >
      AMP
    </a>) evidence rules labs use to classify variants.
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
      <title id="v2-diagram-11-title">Five clinical variant classifications</title>
      <desc id="v2-diagram-11-desc">
        Five equal-size boxes list the ACMG/AMP classification terms: benign, likely benign, variant of uncertain
        significance, likely pathogenic and pathogenic. Benign and likely benign support a non-disease-causing
        interpretation; a VUS has insufficient or conflicting evidence; likely pathogenic and pathogenic support a
        disease-causing interpretation in the relevant condition and inheritance context. These are categories, not a
        numerical score or a patient's chance of disease. Clinical confirmation and a clinician's assessment are needed
        before health decisions.
      </desc>
      <text x="18" y="27" class="dg-heading">ACMG / AMP classification</text>
      <text x="18" y="51" class="dg-muted">Evidence categories, not a risk score</text>
      <rect x="18" y="72" width="324" height="42" rx="5" class="dg-ramp dg-ramp-0"></rect>
      <text x="32" y="99" class="dg-heading">Benign</text>
      <rect x="18" y="125" width="324" height="42" rx="5" class="dg-ramp dg-ramp-1"></rect>
      <text x="32" y="152" class="dg-heading">Likely benign</text>
      <rect x="18" y="178" width="324" height="42" rx="5" class="dg-ramp dg-ramp-2 dg-vus"></rect>
      <text x="32" y="205" class="dg-heading">VUS · uncertain significance</text>
      <rect x="18" y="231" width="324" height="42" rx="5" class="dg-ramp dg-ramp-3"></rect>
      <text x="32" y="258" class="dg-heading">Likely pathogenic</text>
      <rect x="18" y="284" width="324" height="42" rx="5" class="dg-ramp dg-ramp-4"></rect>
      <text x="32" y="311" class="dg-heading">Pathogenic</text>
      <text x="18" y="365" class="dg-muted">Condition and inheritance matter.</text>
      <text x="18" y="384" class="dg-muted">Pathogenic does not mean you are ill.</text>
      <path d="M18 403 L342 403" class="dg-line"></path>
      <text x="18" y="432" class="dg-heading">Confirm clinically before acting</text>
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
      <title id="v2-diagram-12-title">Five clinical variant classifications</title>
      <desc id="v2-diagram-12-desc">
        Five equal-size boxes list the ACMG/AMP classification terms: benign, likely benign, variant of uncertain
        significance, likely pathogenic and pathogenic. Benign and likely benign support a non-disease-causing
        interpretation; a VUS has insufficient or conflicting evidence; likely pathogenic and pathogenic support a
        disease-causing interpretation in the relevant condition and inheritance context. These are categories, not a
        numerical score or a patient's chance of disease. Clinical confirmation and a clinician's assessment are needed
        before health decisions.
      </desc>
      <text x="18" y="30" class="dg-heading">ACMG / AMP classification</text>
      <rect x="18" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-0"></rect>
      <text x="82" y="126" class="dg-center">Benign</text>
      <rect x="157" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-1"></rect>
      <text x="221" y="108" class="dg-center">Likely</text>
      <text x="221" y="127" class="dg-center">benign</text>
      <rect x="296" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-2 dg-vus"></rect>
      <text x="360" y="108" class="dg-center">VUS</text>
      <text x="360" y="127" class="dg-center">Uncertain</text>
      <text x="360" y="146" class="dg-center">significance</text>
      <rect x="435" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-3"></rect>
      <text x="499" y="108" class="dg-center">Likely</text>
      <text x="499" y="127" class="dg-center">pathogenic</text>
      <rect x="574" y="65" width="128" height="110" rx="5" class="dg-ramp dg-ramp-4"></rect>
      <text x="638" y="126" class="dg-center">Pathogenic</text>
      <text x="18" y="211" class="dg-muted">Condition and inheritance matter; these categories describe evidence.</text>
      <path d="M18 237 L702 237" class="dg-line"></path>
      <text x="18" y="268" class="dg-heading">Confirm clinically before acting</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> Classification describes a variant in a clinical context. A qualified clinician can assess
      the evidence alongside your history before decisions about care.
    </figcaption>
  </figure>
  <ExamplePanel
    id="review-stars-example"
    title="Example: review stars and read support"
    note="These records are fictional. Review stars describe how a classification was reviewed, not whether a variant is present in your reads."
    disclosure="Compare review stars and evidence"
  >
    <dl>
      <dt>Pathogenic · three stars · Condition A</dt>
      <dd>
        An expert panel reviewed the association with that condition. This does not confirm that your file contains the
        variant or that you have the condition.
      </dd>
      <dt>Conflicting classifications · one star · Condition B</dt>
      <dd>
        Submitters supplied criteria but disagreed. Check which condition and evidence each submission addressed before
        treating them as comparable.
      </dd>
      <dt>Alternate allele seen in 2 of 35 reads</dt>
      <dd>
        This is evidence about how the variant was called. ClinVar stars cannot resolve a sequencing or mapping
        artifact.
      </dd>
    </dl>
    {#snippet actions()}
      <p>
        Compare the <a class="v2-link" href="#learn/variants/read-support-example">read support</a> examples before interpreting
        a call.
      </p>
    {/snippet}
  </ExamplePanel>
</section>
<section class="v2-section" id="frequency" tabindex="-1">
  <SectionHeading anchor="frequency" title="Checking how common a variant is in gnomAD" />
  <p>
    The Genome Aggregation Database (<a class="v2-term" href="#learn/glossary/gnomad">gnomAD</a>) reports
    <a class="v2-term" href="#learn/glossary/af">allele frequency (AF)</a> across hundreds of thousands of people, counting
    chromosome copies (AF 0.01 = 1% of measured copies). High frequency rules out a solo cause of a rare Mendelian disorder,
    whereas absence from gnomAD is ordinary for benign private variants or under-sampled ancestries.
  </p>
</section>
<section class="v2-section" id="scores" tabindex="-1">
  <SectionHeading anchor="scores" title="Computational scores rank candidates" />
  <ul>
    <li>
      Combined Annotation Dependent Depletion (<a class="v2-term" href="#learn/glossary/cadd">CADD</a>) scores
      genome-wide changes; a scaled score of 20 sits in the top 1% of predicted-damaging substitutions, without stating
      a probability of disease.
    </li>
    <li>
      Rare Exome Variant Ensemble Learner (<a class="v2-term" href="#learn/glossary/revel">REVEL</a>) scores missense
      changes from 0 to 1; protein-structure predictors such as AlphaMissense use the same 0-to-1 scale.
    </li>
    <li>
      <a class="v2-term" href="#learn/glossary/spliceai">SpliceAI</a>, a deep-learning model from Illumina, scores from
      0 to 1 how likely a variant is to change how RNA is spliced.
    </li>
  </ul>
  <p>
    Because many predictors draw on the same evolutionary conservation data, matching high scores often reflect one
    shared signal and routinely flag benign variants.
  </p>
</section>
<section class="v2-section" id="medicines" tabindex="-1">
  <SectionHeading anchor="medicines" title="Genes that influence how medicines work" />
  <p>
    <a class="v2-term" href="#learn/glossary/pgx">Pharmacogenomics (PGx)</a> studies genes affecting drug metabolism;
    the Pharmacogenomics Clinical Annotation Tool (<a class="v2-term" href="#learn/glossary/pharmcat">PharmCAT</a>)
    links genotypes to Clinical Pharmacogenetics Implementation Consortium (CPIC) guidance using named
    <a class="v2-term" href="#learn/glossary/staralleles">star alleles</a>
    like <code>CYP2C19*2</code>.
  </p>
  <p>
    Unread sites in a variant-only file like Helen’s VCF leave star-allele blind spots, and structurally complex genes
    such as <a class="v2-term" href="#learn/glossary/cyp2d6">CYP2D6</a> (cytochrome P450 2D6) and human leukocyte
    antigen (<a class="v2-term" href="#learn/glossary/hla">HLA</a>) loci require specialized callers and clinical
    typing. Even an accurate genotype is only one piece of drug response, which also depends on organ function and
    interacting drugs.
  </p>
</section>
<section class="v2-section" id="polygenic" tabindex="-1">
  <SectionHeading anchor="polygenic" title="Polygenic scores and population percentiles" />
  <p>
    A <a class="v2-term" href="#learn/glossary/pgs">polygenic score (PGS)</a>, called a
    <a class="v2-term" href="#learn/glossary/prs">polygenic risk score (PRS)</a> when applied to disease, sums small weights
    across thousands of common alleles. Landing in the 80th percentile means scoring higher than 80% of a comparison group,
    not having an 80% chance of illness; actual risk depends on baseline prevalence, clinical factors and how closely your
    ancestry matches the study cohort.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    Open <a class="v2-link" href="#tools/clinvar">ClinVar lookup</a> to compare a local VCF with clinical records, or
    <a class="v2-link" href="#tools/report">Personal report</a>
    to see the inputs for a research report. Check <a class="v2-link" href="#references">Reference data</a> for installed
    ClinVar releases.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/annotation">Annotation</a><a class="v2-link" href="#learn/glossary/vus">
      VUS
    </a><a class="v2-link" href="#learn/glossary/gnomad">gnomAD</a><a class="v2-link" href="#learn/glossary/acmg">
      ACMG
    </a><a class="v2-link" href="#learn/glossary/pgs">PGS</a>
  </div>
  <h2>Further reading</h2>
  <p>
    <ExternalLink
      href="https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#clinvar-review-evidence-is-not-sequencing-confidence"
    >
      ClinVar review evidence and sequencing confidence
    </ExternalLink>
  </p>
</aside>
