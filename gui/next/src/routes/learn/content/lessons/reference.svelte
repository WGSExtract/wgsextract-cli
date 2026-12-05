<script lang="ts">
  import ExternalLink from "../../ExternalLink.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="reference" tabindex="-1">
  <SectionHeading anchor="reference" title="A shared coordinate grid for human DNA" />
  <p>
    A <a class="v2-term" href="#learn/glossary/reference">reference genome</a> stores standard chromosome sequences in a FASTA
    (FAST-All) file so labs and databases share one DNA (deoxyribonucleic acid) coordinate grid. Because it is stitched together
    from a small group of volunteer donors, reads from personal insertions or hyper-variable immune regions may have nowhere
    clean to map.
  </p>
</section>
<section class="v2-section" id="builds" tabindex="-1">
  <SectionHeading anchor="builds" title="Major human assemblies: GRCh37, GRCh38 and T2T-CHM13" />
  <ul>
    <li>
      <a class="v2-term" href="#learn/glossary/grch37">GRCh37</a> (Genome Reference Consortium human build 37, 2009) is
      used by consumer kits like Alex’s 23andMe file and older alignments like Gordon’s BAM (Binary Alignment Map). The
      University of California, Santa Cruz (UCSC) <code>hg19</code> build uses the same autosomal coordinates, but adds
      <code>chr</code> prefixes and uses a different mitochondrial sequence.
    </li>
    <li>
      <a class="v2-term" href="#learn/glossary/grch38">GRCh38</a> (build 38, 2013) closed hundreds of gaps, added alternate
      versions of variable regions and backs current clinical tools; Reginald’s CRAM (Compressed Reference-oriented Alignment
      Map) and Helen’s VCF (Variant Call Format) both use GRCh38.
    </li>
    <li>
      <a class="v2-term" href="#learn/glossary/t2t">T2T-CHM13</a> (Telomere-to-Telomere CHM13, 2022) finished centromeres
      and long repeats end to end; because CHM13 carried two X chromosomes, complete bundles add donor HG002’s Y chromosome.
    </li>
  </ul>
  <p>
    Choose the assembly that matches the callers and databases you plan to use. Renaming chromosome <code>1</code> to
    <code>chr1</code> only changes contig names; it never converts coordinates between builds.
  </p>
</section>
<section class="v2-section" id="coordinates" tabindex="-1">
  <SectionHeading anchor="coordinates" title="Coordinate shifts and 0-based vs 1-based files" />
  <p>
    Closing gaps between GRCh37 and GRCh38 shifted millions of downstream coordinates, so comparing Gordon’s GRCh37 file
    directly against Reginald’s GRCh38 file by position number lands on different DNA.
  </p>
  <p>
    Formats also count differently inside one build: VCF starts at 1, whereas Browser Extensible Data (<a
      class="v2-term"
      href="#learn/glossary/bed"
    >
      BED
    </a>) starts at 0 and stops before the end number (BED <code>0 100</code> equals VCF bases 1–100).
  </p>
  <figure data-diagram="reference-builds" class="v2-diagram">
    <svg
      viewBox="0 0 360 440"
      width="360"
      height="440"
      class="dg-narrow"
      role="img"
      aria-labelledby="v2-diagram-9-title"
      aria-describedby="v2-diagram-9-desc"
      focusable="false"
    >
      <title id="v2-diagram-9-title">The same sequence can have a new address</title>
      <desc id="v2-diagram-9-desc">
        Two reference tracks show the same example gene at position 1000 in GRCh37 and 1200 in GRCh38; added or
        corrected sequence shifts positions, and these numbers are invented examples, not a fixed offset. Below, a
        second pair of tracks shows a gap in an older assembly that T2T-CHM13 fills with resolved sequence. Variant
        calls and annotation files must use the same reference build, and CHM13 itself carries no Y chromosome.
      </desc>
      <text x="18" y="27" class="dg-heading">Same gene, different map address</text>
      <text x="18" y="54" class="dg-muted">Example positions, not a real gene</text>
      <text x="18" y="89" class="dg-heading">GRCh37</text>
      <path d="M18 114 L119 114" class="dg-line"></path>
      <path d="M191 114 L342 114" class="dg-line"></path>
      <rect x="119" y="101" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="155" y="120" class="dg-center">Gene</text>
      <text x="155" y="147" class="dg-center">position 1,000</text>
      <text x="18" y="179" class="dg-heading">GRCh38</text>
      <path d="M18 204 L168 204" class="dg-line"></path>
      <path d="M240 204 L342 204" class="dg-line"></path>
      <rect x="168" y="191" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="204" y="210" class="dg-center">Gene</text>
      <text x="204" y="237" class="dg-center">position 1,200</text>
      <text x="18" y="273" class="dg-heading">T2T resolves previously missing DNA</text>
      <text x="18" y="304" class="">Older map</text>
      <path d="M124 299 L190 299" class="dg-helix"></path>
      <path d="M190 299 L270 299" class="dg-dashed"></path>
      <path d="M270 299 L342 299" class="dg-helix"></path>
      <text x="230" y="322" class="dg-center dg-muted">gap</text>
      <text x="18" y="352" class="">T2T-CHM13</text>
      <path d="M124 347 L342 347" class="dg-helix"></path>
      <rect x="190" y="339" width="80" height="16" rx="5" class="dg-series-c"></rect>
      <text x="18" y="394" class="dg-muted">Match the build of calls and annotations.</text>
      <text x="18" y="413" class="dg-muted">v2.0 adds a Y from another donor.</text>
    </svg>
    <svg
      viewBox="0 0 720 330"
      width="720"
      height="330"
      class="dg-wide"
      role="img"
      aria-labelledby="v2-diagram-10-title"
      aria-describedby="v2-diagram-10-desc"
      focusable="false"
    >
      <title id="v2-diagram-10-title">The same sequence can have a new address</title>
      <desc id="v2-diagram-10-desc">
        Two reference tracks show the same example gene at position 1000 in GRCh37 and 1200 in GRCh38; added or
        corrected sequence shifts positions, and these numbers are invented examples, not a fixed offset. Below, a
        second pair of tracks shows a gap in an older assembly that T2T-CHM13 fills with resolved sequence. Variant
        calls and annotation files must use the same reference build, and CHM13 itself carries no Y chromosome.
      </desc>
      <text x="18" y="30" class="dg-heading">One gene, two map addresses</text>
      <text x="386" y="30" class="dg-heading">T2T fills a gap</text>
      <text x="18" y="73" class="dg-heading">GRCh37</text>
      <path d="M18 105 L119 105" class="dg-line"></path>
      <path d="M191 105 L338 105" class="dg-line"></path>
      <rect x="119" y="92" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="155" y="111" class="dg-center">Gene</text>
      <text x="155" y="134" class="dg-center">position 1,000</text>
      <text x="386" y="73" class="dg-heading">Older assembly</text>
      <path d="M386 105 L468 105" class="dg-helix"></path>
      <path d="M554 105 L702 105" class="dg-helix"></path>
      <path d="M468 105 L554 105" class="dg-dashed"></path>
      <text x="511" y="134" class="dg-center dg-muted">gap</text>
      <text x="18" y="174" class="dg-heading">GRCh38</text>
      <path d="M18 206 L168 206" class="dg-line"></path>
      <path d="M240 206 L338 206" class="dg-line"></path>
      <rect x="168" y="193" width="72" height="26" rx="5" class="dg-gene"></rect>
      <text x="204" y="212" class="dg-center">Gene</text>
      <text x="204" y="235" class="dg-center">position 1,200</text>
      <text x="386" y="174" class="dg-heading">T2T-CHM13</text>
      <path d="M386 206 L468 206" class="dg-helix"></path>
      <path d="M554 206 L702 206" class="dg-helix"></path>
      <rect x="468" y="198" width="86" height="16" rx="5" class="dg-series-c"></rect>
      <text x="18" y="283" class="dg-muted">Illustrative coordinates.</text>
      <text x="18" y="302" class="dg-muted">Real mappings vary with the sequence.</text>
      <text x="386" y="283" class="dg-muted">Match the build of calls and annotations.</text>
      <text x="386" y="302" class="dg-muted">v2.0 adds a Y from another donor.</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> Every coordinate belongs to a specific reference build. Moving positions between builds
      requires mapping the surrounding sequence, because offsets vary along each chromosome.
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="liftover" tabindex="-1">
  <SectionHeading anchor="liftover" title="Coordinate liftover versus realigning the reads" />
  <p>
    <a class="v2-term" href="#learn/glossary/liftover">Liftover</a> translates VCF or chip coordinates between builds in
    minutes using a directional <a class="v2-term" href="#learn/glossary/chain">chain file</a>, but sites in reworked
    patches can fail to map or flip strands. Realigning the original reads (the job running on Gordon’s BAM) takes hours
    and places reads onto new sequence and decoys directly.
  </p>
  <p>
    <strong>Try it:</strong> Open <a class="v2-link" href="#tools/realign">Realign</a> to see which target builds you can
    choose for an aligned file.
  </p>
</section>
<section class="v2-section" id="cram" tabindex="-1">
  <SectionHeading anchor="cram" title="Why CRAM needs the exact reference bundle" />
  <p>
    <a class="v2-term" href="#learn/glossary/cram">CRAM</a> omits bases matching the reference and checks an MD5 (Message-Digest
    Algorithm 5) checksum per chromosome before decoding, halting immediately if handed the wrong FASTA.
  </p>
  <p>
    Several distinct bundles share the “GRCh38” name, including <a class="v2-term" href="#learn/glossary/hs38">hs38</a>,
    <code>hs38d1</code>
    (needed by Alex’s BAM) and <code>hs38DH</code>, just as GRCh37 pipelines use
    <a class="v2-term" href="#learn/glossary/hs37d5">hs37d5</a>
    (Gordon’s BAM). Each bundle adds its own <a class="v2-term" href="#learn/glossary/decoy">decoy</a> contigs to catch stray
    reads. Record the exact bundle name or checksum with any CRAM, and check the file header when a filename is vague.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    Browse <a class="v2-link" href="#references?genome=hs38">Reference data</a> to compare <code>hs37d5</code>,
    <code>hs38</code>
    and <code>hs38d1</code>, or see what is needed to <a class="v2-link" href="#tools/align">align FASTQ reads</a>.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/build">Build</a><a class="v2-link" href="#learn/glossary/t2t">T2T</a><a
      class="v2-link"
      href="#learn/glossary/liftover"
    >
      Liftover
    </a><a class="v2-link" href="#learn/glossary/chain">Chain file</a>
  </div>
  <h2>Further reading</h2>
  <p>
    The H600 wiki’s <ExternalLink href="https://h600.org/wiki/Genome+Build">Genome Build</ExternalLink> page lists which build
    each testing company has used over the years.
  </p>
</aside>
