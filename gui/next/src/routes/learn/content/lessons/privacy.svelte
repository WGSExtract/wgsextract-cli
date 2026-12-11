<script lang="ts">
  import { toolTaskHref } from "../../../../tasks/routes.ts";
  import { message } from "../../../../locale.ts";
  import ExternalLink from "../../ExternalLink.svelte";
  import SectionHeading from "../../SectionHeading.svelte";
</script>

<section class="v2-section" id="local" tabindex="-1">
  <SectionHeading anchor="local" title={message("next.ui.routes.privacy.analysis-runs-on-the-computer-holding")} />
  <p>
    {message("next.ui.routes.privacy.wgs-extract-processes-bam-binary-alignment")}
  </p>
  <p>
    {message("next.ui.routes.privacy.the-family-and-genome-files-used")}
  </p>
</section>
<section class="v2-section" id="downloads" tabindex="-1">
  <SectionHeading
    anchor="downloads"
    title={message("next.ui.routes.privacy.fetching-public-reference-files-versus-sending")}
  />
  <p>
    {message("next.ui.routes.privacy.downloading-public-references-clinvar-releases-or")} <code>hs38d1</code>
    {message("next.ui.routes.privacy.reference-for-alex-s-bam-makes")}
  </p>
  <p>
    {message("next.ui.routes.privacy.default-analyses-never-upload-sample-positions")}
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
      <title id="v2-diagram-15-title">
        {message("next.ui.routes.privacy.local-analysis-and-explicit-network-choices")}
      </title>
      <desc id="v2-diagram-15-desc">
        {message("next.ui.routes.privacy.genome-files-processing-and-results-stay")}
      </desc>
      <text x="18" y="27" class="dg-heading">{message("next.ui.routes.privacy.your-computer-chosen-server")}</text>
      <rect x="18" y="47" width="324" height="112" rx="5" class="dg-panel"></rect>
      <rect x="32" y="65" width="92" height="48" rx="5" class="dg-emphasis"></rect>
      <text x="78" y="84" class="dg-center">{message("next.ui.routes.privacy.genome")}</text>
      <text x="78" y="103" class="dg-center">{message("next.ui.routes.privacy.files")}</text>
      <rect x="134" y="65" width="92" height="48" rx="5" class="dg-emphasis"></rect>
      <text x="180" y="84" class="dg-center">{message("next.ui.routes.privacy.local")}</text>
      <text x="180" y="103" class="dg-center">{message("next.ui.routes.privacy.processing")}</text>
      <rect x="236" y="65" width="92" height="48" rx="5" class="dg-emphasis"></rect>
      <text x="282" y="94" class="dg-center">{message("next.ui.routes.privacy.results")}</text>
      <text x="180" y="139" class="dg-center">
        {message("next.ui.routes.privacy.your-genome-stays-here-by-default")}
      </text>
      <path d="M18 191 L342 191" class="dg-dashed"></path>
      <text x="180" y="183" class="dg-center dg-muted">{message("next.ui.routes.privacy.network-boundary")}</text>
      <text x="180" y="214" class="dg-center dg-muted">
        {message("next.ui.routes.privacy.only-if-you-choose-a-download")}
      </text>
      <path d="M40 229 L40 267" class="dg-line"></path>
      <path d="M36 262 L40 267 L44 262" class="dg-line"></path>
      <path d="M320 267 L320 229" class="dg-line"></path>
      <path d="M316 234 L320 229 L324 234" class="dg-line"></path>
      <text x="52" y="253" class="dg-muted">{message("next.ui.routes.privacy.request-public-data")}</text>
      <text x="308" y="253" class="dg-end dg-muted">{message("next.ui.routes.privacy.data-back")}</text>
      <rect x="18" y="284" width="324" height="70" rx="5" class="dg-panel"></rect>
      <text x="180" y="309" class="dg-center dg-heading">
        {message("next.ui.routes.privacy.public-reference-provider")}
      </text>
      <text x="180" y="332" class="dg-center dg-muted">
        {message("next.ui.routes.privacy.sees-connection-details-such-as-ip")}
      </text>
      <rect x="18" y="378" width="324" height="94" rx="5" class="dg-uncertain"></rect>
      <text x="32" y="402" class="">{message("next.ui.routes.privacy.sharing-variants-or-genome-files")}</text>
      <text x="32" y="421" class="">{message("next.ui.routes.privacy.separate-opt-in-required")}</text>
      <text x="32" y="440" class="">{message("next.ui.routes.privacy.check-what-is-sent-and-to")}</text>
      <text x="32" y="459" class="">{message("next.ui.routes.privacy.no-silent-sample-data-upload")}</text>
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
      <title id="v2-diagram-16-title">
        {message("next.ui.routes.privacy.local-analysis-and-explicit-network-choices")}
      </title>
      <desc id="v2-diagram-16-desc">
        {message("next.ui.routes.privacy.genome-files-processing-and-results-stay")}
      </desc>
      <text x="18" y="30" class="dg-heading">{message("next.ui.routes.privacy.your-computer-chosen-server")}</text>
      <text x="592" y="30" class="dg-center dg-heading">{message("next.ui.routes.privacy.public-data-provider")}</text>
      <rect x="18" y="64" width="220" height="159" rx="5" class="dg-panel"></rect>
      <text x="36" y="98" class="">{message("next.ui.routes.privacy.genome-files")}</text>
      <text x="36" y="117" class="">{message("next.ui.routes.privacy.local-processing")}</text>
      <text x="36" y="136" class="">{message("next.ui.routes.privacy.results")}</text>
      <text x="36" y="191" class="dg-heading">{message("next.ui.routes.privacy.stay-here-by-default")}</text>
      <rect x="482" y="64" width="220" height="159" rx="5" class="dg-panel"></rect>
      <text x="500" y="98" class="">{message("next.ui.routes.privacy.public-references")}</text>
      <text x="500" y="117" class="">{message("next.ui.routes.privacy.and-databases")}</text>
      <text x="500" y="172" class="dg-muted">{message("next.ui.routes.privacy.sees-your-ip-and")}</text>
      <text x="500" y="191" class="dg-muted">{message("next.ui.routes.privacy.connection-details")}</text>
      <text x="360" y="58" class="dg-center dg-muted">{message("next.ui.routes.privacy.network")}</text>
      <text x="360" y="104" class="dg-center">{message("next.ui.routes.privacy.request-public-data")}</text>
      <path d="M252 122 L468 122" class="dg-line"></path>
      <path d="M462 118 L468 122 L462 126" class="dg-line"></path>
      <path d="M468 178 L252 178" class="dg-line"></path>
      <path d="M258 174 L252 178 L258 182" class="dg-line"></path>
      <text x="360" y="207" class="dg-center">{message("next.ui.routes.privacy.reference-data-back")}</text>
      <text x="360" y="257" class="dg-center dg-muted">
        {message("next.ui.routes.privacy.only-when-you-choose-a-download")}
      </text>
      <rect x="18" y="286" width="684" height="68" rx="5" class="dg-uncertain"></rect>
      <text x="36" y="312" class="">{message("next.ui.routes.privacy.sharing-your-variants-or-files-takes")}</text>
      <text x="36" y="331" class="">{message("next.ui.routes.privacy.check-what-is-sent-and-to-2")}</text>
    </svg>
    <figcaption>
      <strong>{message("next.ui.routes.privacy.illustration")}</strong>
      {message("next.ui.routes.privacy.public-data-downloads-tell-a-provider")}
    </figcaption>
  </figure>
</section>
<section class="v2-section" id="sharing" tabindex="-1">
  <SectionHeading anchor="sharing" title={message("next.ui.routes.privacy.sharing-the-smallest-slice-that-answers")} />
  <ul>
    <li>
      {message("next.ui.routes.privacy.a-single-gene-region-extract-or")}
    </li>
    <li>
      {message("next.ui.routes.privacy.stripping-your-name-never-anonymizes-dna")}
    </li>
    <li>
      {message("next.ui.routes.privacy.before-uploading-a-kit-to-a")}
    </li>
    <li>
      {message("next.ui.routes.privacy.store-backups-on-encrypted-drives-use")}
    </li>
  </ul>
  <p>
    {message("next.ui.routes.privacy.ask-permission-before-analyzing-or-uploading")}
  </p>
</section>
<aside class="v2-sheet v2-sheet__pad v2-section" id="try-it" tabindex="-1">
  <SectionHeading anchor="try-it" title={message("next.ui.routes.privacy.try-it")} />
  <p>
    {message("next.ui.routes.privacy.review-the-network-preferences-in")}
    <a class="v2-link" href="/next/settings">{message("next.ui.routes.privacy.settings")}</a>{message(
      "next.ui.routes.privacy.use"
    )}
    <a class="v2-link" href={toolTaskHref("region")}>{message("next.ui.routes.privacy.region-or-gene")}</a>
    {message("next.ui.routes.privacy.to-make-a-smaller-local-file")}
    <a class="v2-link" href="/next/phone">{message("next.ui.routes.privacy.phone-access")}</a>
    {message("next.ui.routes.privacy.page-explains-the-planned-safeguards-pairing")}
  </p>
  <h2>{message("next.ui.routes.privacy.key-terms")}</h2>
  <div class="v2-lesson__terms">
    <a class="v2-link" href="/next/learn/glossary/genome">{message("next.ui.routes.privacy.genome")}</a><a
      class="v2-link"
      href="/next/learn/glossary/kit"
    >
      {message("next.ui.routes.privacy.dna-test-file")}
    </a><a class="v2-link" href="/next/learn/glossary/reference">
      {message("next.ui.routes.privacy.reference-genome")}
    </a>
  </div>
  <h2>{message("next.ui.routes.privacy.further-reading")}</h2>
  <p>
    <ExternalLink href="https://wgse.bio/wgsextract-cli/app/docs/privacy.html">
      {message("next.ui.routes.privacy.wgs-extract-privacy-guide")}
    </ExternalLink>
  </p>
</aside>
