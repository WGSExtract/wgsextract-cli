<script lang="ts">
  import ExternalLink from "../../ExternalLink.svelte";
  import ExamplePanel from "../../ExamplePanel.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="lineage" tabindex="-1">
  <SectionHeading anchor="lineage" title="Y-DNA and mtDNA haplogroups" />
  <p>
    A <a class="v2-term" href="#learn/glossary/haplogroup">haplogroup</a> names a migration-tree branch defined by
    shared mutations. Y-chromosome DNA (<a class="v2-term" href="#learn/glossary/ydna">Y-DNA</a>) passes from father to
    son, so Reginald carries Gordon’s <code>J-ZS241</code>; Helen has no Y chromosome and would need a file from a male
    relative on her father’s side to read that line. Mitochondrial DNA (<a class="v2-term" href="#learn/glossary/mtdna">
      mtDNA
    </a>) passes from mother to child through the egg, so Reginald carries Helen’s <code>K1a1b1a</code> and Gordon’s
    <code>H1c</code> stops with Gordon.
  </p>
  <p>
    Ten generations back you have 1,024 ancestor slots, and Y-DNA and mtDNA trace just two of them. Surname projects
    also compare faster-mutating Y-chromosome short tandem repeats (<a class="v2-term" href="#learn/glossary/ystr">
      Y-STRs
    </a>), where short reads size long repeats less cleanly than dedicated panels. In mitochondria, cells can also carry
    a benign mixture of mtDNA sequences called <a class="v2-term" href="#learn/glossary/heteroplasmy">heteroplasmy</a>.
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
      <title id="v2-diagram-13-title">Three ways DNA reaches Reginald</title>
      <desc id="v2-diagram-13-desc">
        Gordon McDonald, Reginald’s father, passes a Y chromosome along the direct paternal line (cyan), while Helen
        McDonald, Reginald’s mother, passes mitochondrial DNA along the direct maternal line (magenta). Mothers usually
        pass mitochondrial DNA to all children, and fathers usually pass their Y chromosome to sons. Below, two
        autosomal copies show Reginald receiving one copy from each parent; each copy mixes segments from earlier
        ancestors, so the two direct lines trace only a small fraction of his ancestry.
      </desc>
      <text x="18" y="27" class="dg-heading">The McDonald family</text>
      <rect x="18" y="48" width="150" height="69" rx="5" class="dg-panel"></rect>
      <rect x="192" y="48" width="150" height="69" rx="5" class="dg-panel"></rect>
      <text x="30" y="75" class="">Gordon</text>
      <text x="30" y="94" class="">Father</text>
      <text x="204" y="75" class="">Helen</text>
      <text x="204" y="94" class="">Mother</text>
      <path d="M91 123 L91 211" class="dg-paternal-line"></path>
      <path d="M267 123 L267 211" class="dg-maternal-line"></path>
      <text x="102" y="150" class="dg-paternal">Y</text>
      <text x="102" y="169" class="dg-paternal">to sons</text>
      <text x="255" y="150" class="dg-maternal dg-end">mtDNA</text>
      <text x="255" y="169" class="dg-maternal dg-end">to all children</text>
      <path d="M87 204 L91 211 L95 204" class="dg-paternal-line"></path>
      <path d="M263 204 L267 211 L271 204" class="dg-maternal-line"></path>
      <rect x="18" y="220" width="324" height="58" rx="5" class="dg-panel"></rect>
      <text x="180" y="245" class="dg-center dg-heading">Reginald · their son</text>
      <text x="180" y="266" class="dg-center">Y from Gordon · mtDNA from Helen</text>
      <text x="18" y="313" class="dg-heading">Autosomes: one copy from each parent</text>
      <text x="18" y="342" class="">From Gordon</text>
      <text x="18" y="372" class="">From Helen</text>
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
      <text x="18" y="402" class="dg-muted">Each copy mixes earlier ancestors.</text>
      <text x="18" y="421" class="dg-muted">The coloured blocks are illustrative.</text>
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
      <title id="v2-diagram-14-title">Three ways DNA reaches Reginald</title>
      <desc id="v2-diagram-14-desc">
        Gordon McDonald, Reginald’s father, passes a Y chromosome along the direct paternal line (cyan), while Helen
        McDonald, Reginald’s mother, passes mitochondrial DNA along the direct maternal line (magenta). Mothers usually
        pass mitochondrial DNA to all children, and fathers usually pass their Y chromosome to sons. Below, two
        autosomal copies show Reginald receiving one copy from each parent; each copy mixes segments from earlier
        ancestors, so the two direct lines trace only a small fraction of his ancestry.
      </desc>
      <text x="18" y="30" class="dg-heading">The McDonald family</text>
      <rect x="18" y="57" width="170" height="66" rx="5" class="dg-panel"></rect>
      <text x="103" y="84" class="dg-center dg-heading">Gordon</text>
      <text x="103" y="103" class="dg-center dg-heading">Father</text>
      <rect x="275" y="57" width="170" height="66" rx="5" class="dg-panel"></rect>
      <text x="360" y="84" class="dg-center dg-heading">Reginald</text>
      <text x="360" y="103" class="dg-center dg-heading">Their son</text>
      <rect x="532" y="57" width="170" height="66" rx="5" class="dg-panel"></rect>
      <text x="617" y="84" class="dg-center dg-heading">Helen</text>
      <text x="617" y="103" class="dg-center dg-heading">Mother</text>
      <path d="M199 103 L264 103" class="dg-paternal-line"></path>
      <path d="M258 99 L264 103 L258 107" class="dg-paternal-line"></path>
      <path d="M521 103 L456 103" class="dg-maternal-line"></path>
      <path d="M462 99 L456 103 L462 107" class="dg-maternal-line"></path>
      <text x="232" y="82" class="dg-center dg-paternal">Y</text>
      <text x="489" y="82" class="dg-center dg-maternal">mtDNA</text>
      <text x="18" y="151" class="dg-muted">Y: father to son. mtDNA: mother to all children.</text>
      <text x="18" y="191" class="dg-heading">Autosomes from both parents</text>
      <text x="18" y="224" class="">From Gordon</text>
      <text x="360" y="224" class="dg-center">Reginald’s two copies</text>
      <text x="702" y="260" class="dg-end">From Helen</text>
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
        Each transmitted copy mixes earlier ancestors; the coloured blocks are illustrative.
      </text>
    </svg>
    <figcaption>
      <strong>Fictional family.</strong> Reginald inherits autosomes from both parents, Y from Gordon, and mtDNA from Helen.
      A Y or mtDNA haplogroup follows just one ancestral line.
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="autosomal" tabindex="-1">
  <SectionHeading anchor="autosomal" title="Autosomal ancestry percentages" />
  <p>
    <a class="v2-term" href="#learn/glossary/admixture">Ancestry proportions</a> compare shuffled markers across
    chromosomes 1–22 against <a class="v2-term" href="#learn/glossary/refpop">reference populations</a> from cohorts
    like the Human Genome Diversity Project (<a class="v2-term" href="#learn/glossary/hgdp">HGDP</a>) and
    <a class="v2-term" href="#learn/glossary/kg1000">1000 Genomes</a> (2,504–3,202 donors).
  </p>
  <ExamplePanel
    id="reference-panel-example"
    title="Example: reading an ancestry interval"
    note="In this fictional example, a model estimates 52% for its European component (47–57% resampling interval). That describes a match to this reference panel, not an ethnicity."
    disclosure="Compare two reference panels"
  >
    <dl>
      <dt>Within this panel</dt>
      <dd>The range describes how the estimate varies when the model resamples the same genome in blocks.</dd>
      <dt>With a different panel</dt>
      <dd>
        A panel with different donors might give 44%. The original range did not account for that change or for ancestry
        the first panel did not represent.
      </dd>
    </dl>
  </ExamplePanel>
</section>
<section class="v2-section" id="relatives" tabindex="-1">
  <SectionHeading anchor="relatives" title="Checking family ties across files on your disk" />
  <p>
    <a class="v2-term" href="#learn/glossary/relatedness">Relatedness</a> and kinship tools measure shared DNA between files
    in your library, confirming that Gordon and Reginald share ~50% across every autosome or catching an accidental sample
    swap. Relationships that share ~25% on average (grandparent, aunt or uncle, half-sibling) still need family context to
    separate. Local checks compare only loaded files; uploading an export to an outside matching database is a separate choice
    that can uncover unexpected relatives.
  </p>
</section>
<section class="v2-section" id="limits" tabindex="-1">
  <SectionHeading anchor="limits" title="Confidence ranges and reference gaps" />
  <p>
    A <a class="v2-term" href="#learn/glossary/interval">95% interval</a> measures how much a percentage shifts when chromosome
    blocks are resampled inside one model. It cannot flag ancestral groups missing from the reference panel altogether. Because
    these percentages measure marker similarity to modern donor cohorts, family records remain essential for tracing specific
    places and communities.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    Choose your file in <a class="v2-link" href="#ancestry">Ancestry &amp; lineage</a>, or open
    <a class="v2-link" href="#tools/relatedness">Relatedness</a> to compare local files.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/haplogroup">Haplogroup</a><a class="v2-link" href="#learn/glossary/ydna">
      Y-DNA
    </a><a class="v2-link" href="#learn/glossary/mtdna">mtDNA</a><a class="v2-link" href="#learn/glossary/relatedness">
      Kinship
    </a>
  </div>
  <h2>Further reading</h2>
  <p>
    The <ExternalLink href="https://h600.org/wiki/HomePage">H600 wiki</ExternalLink> covers genetic genealogy in depth, including
    how to <ExternalLink href="https://wiki.h600.org/STR+Extraction+from+BAM+files">
      pull Y-STR values from a BAM file
    </ExternalLink>.
  </p>
</aside>
