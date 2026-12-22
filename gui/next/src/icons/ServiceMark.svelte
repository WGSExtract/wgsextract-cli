<script lang="ts">
  import type { LineageExternalLinkId } from "../../../app/shared/lineage-links.ts";
  import yfull from "./brands/yfull.png";
  import yseq from "./brands/yseq.png";
  import ftdna from "./brands/ftdna.png";

  let { service }: { service: LineageExternalLinkId } = $props();
  const marks: Readonly<Partial<Record<LineageExternalLinkId, string>>> = { yfull, hras: yseq, ftdna };
</script>

{#if marks[service]}
  <img
    class="service-mark"
    data-service-mark={service}
    src={marks[service]}
    alt=""
    aria-hidden="true"
    width="16"
    height="16"
  />
{/if}

<style>
  .service-mark {
    display: block;
    flex: none;
    object-fit: contain;
    border-radius: 2px;
    background: #fff;
  }
</style>
