<script lang="ts">
  import { referenceText as t } from "./strings.ts";
</script>

<details class="utility-disclosure">
  <summary id="offline-viewer-data">{t.offlineViewerData}</summary>
  <div class="viewer-data" role="region" aria-labelledby="offline-viewer-data">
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
  </div>
</details>

<style>
  .viewer-data {
    margin-top: 8px;
  }
  p {
    margin: 0 0 8px;
    font-size: var(--fs-sm);
    overflow-wrap: anywhere;
  }
</style>
