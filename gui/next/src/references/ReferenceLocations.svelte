<script lang="ts">
  import { referenceText as t } from "./strings.ts";
  let { data, genomes }: { data: string; genomes?: string } = $props();
</script>

<dl>
  <dt>{t.dataRoot}</dt>
  <dd>{data}</dd>
  {#if genomes}<dt>{t.genomeRoot}</dt>
    <dd>{genomes}</dd>{/if}
</dl>
<a href="#settings">{t.chooseFolder}</a>

<style>
  dl {
    overflow-wrap: anywhere;
  }
  dd {
    margin: 0 0 6px;
    color: var(--c-text-2);
  }
</style>
