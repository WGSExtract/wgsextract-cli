<script lang="ts">
  import ExternalLink from "../../ExternalLink.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="local" tabindex="-1">
  <SectionHeading anchor="local" title="Analysis runs on the computer holding your files" />
  <p>
    WGS Extract processes BAM (Binary Alignment Map), CRAM (Compressed Reference-oriented Alignment Map) and VCF
    (Variant Call Format) files on the computer hosting its local server. Phone pairing is not available in Next yet.
    Connecting a client to another server means trusting that machine with your files.
  </p>
  <p>
    The family and genome files used as examples in these lessons are fictional. Never share real genotypes or medical
    details in public reports or support requests.
  </p>
</section>
<section class="v2-section" id="downloads" tabindex="-1">
  <SectionHeading anchor="downloads" title="Fetching public reference files versus sending sample data" />
  <p>
    Downloading public references, ClinVar releases or containers (such as the 0.9 GB <code>hs38d1</code> reference for Alex’s
    BAM) makes a normal web connection from your IP (Internet Protocol) address and sends none of your sample DNA.
  </p>
  <p>
    Default analyses never upload sample positions or genotypes; any remote lookup that sends sample data requires an
    explicit opt-in naming what goes where. External reference links open public sites in your browser, and Learn links
    stay inside the app.
  </p>
  <figure data-diagram="what-leaves" class="v2-diagram">
    <svg
      viewBox="0 0 360 490"
      width="360"
      height="490"
      class="dg-narrow"
      role="img"
      aria-labelledby="v2-diagram-15-title"
      aria-describedby="v2-diagram-15-desc"
      focusable="false"
    >
      <title id="v2-diagram-15-title">Local analysis and explicit network choices</title>
      <desc id="v2-diagram-15-desc">
        Genome files, processing and results stay on your computer or chosen server behind a network boundary. When you
        start a reference download, the computer requests public files and the provider sees standard connection details
        such as your IP address, never your genotypes or variant positions. A dashed box notes that sending any
        sample-derived data to an external service requires a separate opt-in naming what is sent and where. Controlling
        a server from a phone leaves the files and computation on that server.
      </desc>
      <text x="18" y="27" class="dg-heading">Your computer / chosen server</text>
      <rect x="18" y="47" width="324" height="112" rx="5" class="dg-panel"></rect>
      <rect x="32" y="65" width="92" height="48" rx="5" class="dg-emphasis"></rect>
      <text x="78" y="84" class="dg-center">Genome</text>
      <text x="78" y="103" class="dg-center">files</text>
      <rect x="134" y="65" width="92" height="48" rx="5" class="dg-emphasis"></rect>
      <text x="180" y="84" class="dg-center">Local</text>
      <text x="180" y="103" class="dg-center">processing</text>
      <rect x="236" y="65" width="92" height="48" rx="5" class="dg-emphasis"></rect>
      <text x="282" y="94" class="dg-center">Results</text>
      <text x="180" y="139" class="dg-center">Your genome stays here by default</text>
      <path d="M18 191 L342 191" class="dg-dashed"></path>
      <text x="180" y="183" class="dg-center dg-muted">Network boundary</text>
      <text x="180" y="214" class="dg-center dg-muted">Only if you choose a download</text>
      <path d="M40 229 L40 267" class="dg-line"></path>
      <path d="M36 262 L40 267 L44 262" class="dg-line"></path>
      <path d="M320 267 L320 229" class="dg-line"></path>
      <path d="M316 234 L320 229 L324 234" class="dg-line"></path>
      <text x="52" y="253" class="dg-muted">Request public data</text>
      <text x="308" y="253" class="dg-end dg-muted">Data back</text>
      <rect x="18" y="284" width="324" height="70" rx="5" class="dg-panel"></rect>
      <text x="180" y="309" class="dg-center dg-heading">Public reference provider</text>
      <text x="180" y="332" class="dg-center dg-muted">Sees connection details, such as IP</text>
      <rect x="18" y="378" width="324" height="94" rx="5" class="dg-uncertain"></rect>
      <text x="32" y="402" class="">Sharing variants or genome files?</text>
      <text x="32" y="421" class="">Separate opt-in required.</text>
      <text x="32" y="440" class="">Check what is sent and to whom.</text>
      <text x="32" y="459" class="">No silent sample-data upload.</text>
    </svg>
    <svg
      viewBox="0 0 720 370"
      width="720"
      height="370"
      class="dg-wide"
      role="img"
      aria-labelledby="v2-diagram-16-title"
      aria-describedby="v2-diagram-16-desc"
      focusable="false"
    >
      <title id="v2-diagram-16-title">Local analysis and explicit network choices</title>
      <desc id="v2-diagram-16-desc">
        Genome files, processing and results stay on your computer or chosen server behind a network boundary. When you
        start a reference download, the computer requests public files and the provider sees standard connection details
        such as your IP address, never your genotypes or variant positions. A dashed box notes that sending any
        sample-derived data to an external service requires a separate opt-in naming what is sent and where. Controlling
        a server from a phone leaves the files and computation on that server.
      </desc>
      <text x="18" y="30" class="dg-heading">Your computer / chosen server</text>
      <text x="592" y="30" class="dg-center dg-heading">Public-data provider</text>
      <rect x="18" y="64" width="220" height="159" rx="5" class="dg-panel"></rect>
      <text x="36" y="98" class="">Genome files</text>
      <text x="36" y="117" class="">Local processing</text>
      <text x="36" y="136" class="">Results</text>
      <text x="36" y="191" class="dg-heading">Stay here by default</text>
      <rect x="482" y="64" width="220" height="159" rx="5" class="dg-panel"></rect>
      <text x="500" y="98" class="">Public references</text>
      <text x="500" y="117" class="">and databases</text>
      <text x="500" y="172" class="dg-muted">Sees your IP and</text>
      <text x="500" y="191" class="dg-muted">connection details</text>
      <text x="360" y="58" class="dg-center dg-muted">Network</text>
      <text x="360" y="104" class="dg-center">Request public data</text>
      <path d="M252 122 L468 122" class="dg-line"></path>
      <path d="M462 118 L468 122 L462 126" class="dg-line"></path>
      <path d="M468 178 L252 178" class="dg-line"></path>
      <path d="M258 174 L252 178 L258 182" class="dg-line"></path>
      <text x="360" y="207" class="dg-center">Reference data back</text>
      <text x="360" y="257" class="dg-center dg-muted">Only when you choose a download</text>
      <rect x="18" y="286" width="684" height="68" rx="5" class="dg-uncertain"></rect>
      <text x="36" y="312" class="">Sharing your variants or files takes a separate opt-in.</text>
      <text x="36" y="331" class="">Check what is sent and to whom before you agree.</text>
    </svg>
    <figcaption>
      <strong>Illustration.</strong> Public-data downloads tell a provider which reference you requested. Sharing genome-derived
      information is a separate, explicit choice.
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="sharing" tabindex="-1">
  <SectionHeading anchor="sharing" title="Sharing the smallest slice that answers the question" />
  <ul>
    <li>
      A single-gene region extract or filtered variant table exposes far less than a 90 GB BAM, even though any slice of
      personal DNA remains sensitive.
    </li>
    <li>
      Stripping your name never anonymizes DNA: internal headers keep sample tags, and a few dozen markers identify
      people via relative databases.
    </li>
    <li>
      Before uploading a kit to a matching site, read its rules on law-enforcement queries, research opt-ins, retention
      and backup deletion.
    </li>
    <li>
      Store backups on encrypted drives, use access-controlled transfers and never post sample slices on public issue
      trackers.
    </li>
  </ul>
  <p>
    Ask permission before analyzing or uploading a relative’s file. Reginald shares half his autosomal DNA and his Y-DNA
    with Gordon, and the other half plus his mtDNA with Helen, so uploading one person’s file reveals data about family
    members who never chose to test.
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title="Try it" />
  <p>
    Review the network preferences in <a class="v2-link" href="#settings">Settings</a>. Use
    <a class="v2-link" href="#tools/region">Region or gene</a>
    to make a smaller local file, then review what it contains before sharing it. The
    <a class="v2-link" href="#phone">Phone access</a> page explains the planned safeguards; pairing is not available yet.
  </p>
  <h2>Key terms</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="#learn/glossary/genome">Genome</a><a class="v2-link" href="#learn/glossary/kit">
      DNA-test file
    </a><a class="v2-link" href="#learn/glossary/reference">Reference genome</a>
  </div>
  <h2>Further reading</h2>
  <p>
    <ExternalLink href="https://wgse.bio/wgsextract-cli/app/docs/privacy.html">WGS Extract privacy guide</ExternalLink>
  </p>
</aside>
