<script lang="ts">
  import { ExternalLink as ExternalIcon } from "@lucide/svelte";
  import {
    lineageKindForOp,
    resultLineageLinks,
    resultLinkHaplogroup,
    type LineageExternalLinkId,
  } from "../../../app/shared/lineage-links.ts";
  import { message } from "../locale.ts";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";

  let { op, metrics }: { op?: string; metrics?: Record<string, unknown> } = $props();

  const kind = $derived(lineageKindForOp(op));
  const haplogroup = $derived(resultLinkHaplogroup(op, metrics));
  const links = $derived(resultLineageLinks(op, metrics));

  function linkLabel(id: LineageExternalLinkId) {
    if (id === "yfull") return message("next.lineage.links.yfull");
    if (id === "ftdna") return message("next.lineage.links.ftdna");
    return message("next.lineage.links.hras");
  }

  function linkDescription(id: LineageExternalLinkId, value: string) {
    if (id === "hras") return message("next.lineage.links.hrasTitle", { haplogroup: value });
    if (id === "ftdna") {
      return kind === "mt"
        ? message("next.lineage.links.ftdnaMtTitle", { haplogroup: value })
        : message("next.lineage.links.ftdnaYTitle", { haplogroup: value });
    }
    return kind === "mt"
      ? message("next.lineage.links.yfullMtTitle", { haplogroup: value })
      : message("next.lineage.links.yfullYTitle", { haplogroup: value });
  }
</script>

{#if links.length && haplogroup}
  <div class="lineage-external-links" role="group" aria-label={message("next.lineage.links.group", { haplogroup })}>
    {#each links as link (link.id)}
      {@const disclosure = linkDescription(link.id, haplogroup)}
      <ExternalLink href={link.href} button sampleDerived title={disclosure} description={disclosure}>
        {linkLabel(link.id)}
        <ExternalIcon size={16} aria-hidden="true" />
      </ExternalLink>
    {/each}
  </div>
{/if}

<style>
  .lineage-external-links {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-2);
    margin-block-start: var(--sp-2);
  }
</style>
