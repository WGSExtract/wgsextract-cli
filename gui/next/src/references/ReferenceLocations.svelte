<script lang="ts">
  import { referenceText as t } from "./strings.ts";
  let { data, genomes }: { data: string; genomes?: string } = $props();
</script>

<details class="utility-disclosure">
  <summary>{t.locations}</summary>
  <dl>
    <dt>{t.dataRoot}</dt>
    <dd>{data}</dd>
    {#if genomes}<dt>{t.genomeRoot}</dt>
      <dd>{genomes}</dd>{/if}
  </dl>
  <a class="ui-button" data-size="small" href="#settings">{t.chooseFolder}</a>
</details>

<style>
  dl {
    overflow-wrap: anywhere;
  }
  dd {
    margin: 0 0 6px;
    color: var(--c-text-2);
  }
</style>
