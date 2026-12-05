<script lang="ts">
  import { referenceText as t } from "./strings.ts";
</script>

<section aria-labelledby="offline-viewer-data">
  <h2 id="offline-viewer-data">{t.offlineViewerData}</h2>
  <p>{t.viewerDataIntro}</p>
  <p>
    <strong>{t.geneSpans}</strong> <code>downloads/genes_hg19.tsv</code>
    {t.or} <code>downloads/genes_hg38.tsv</code>.
    {t.downloadWith} <code>wgsextract ref gene-map</code>.
  </p>
  <p>
    <strong>{t.cytobands}</strong> <code>downloads/cytobands_hg19.tsv</code>
    {t.or} <code>downloads/cytobands_hg38.tsv</code>.
    {t.downloadWith} <code>wgsextract ref cytobands --build hg38 --download</code>. {t.cytobandBuild}
  </p>
  <p>{t.viewerDataPrivacy}</p>
</section>

<style>
  section {
    margin-block: var(--section-gap);
  }
  h2 {
    margin: 0 0 var(--section-heading-gap);
  }
  p {
    margin: 0 0 8px;
    font-size: var(--fs-sm);
    overflow-wrap: anywhere;
  }
</style>
