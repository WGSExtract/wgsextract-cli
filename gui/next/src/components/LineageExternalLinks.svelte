<script lang="ts">
  import { ExternalLink as ExternalIcon } from "@lucide/svelte";
  import {
    lineageKindForOp,
    resultLineageLinks,
    resultLinkHaplogroup,
    type LineageExternalLinkId,
  } from "../../../app/shared/lineage-links.ts";
  import { message } from "../locale.ts";
  import ServiceMark from "../icons/ServiceMark.svelte";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";

  let { op, metrics, details }: { op?: string; metrics?: Record<string, unknown>; details?: Record<string, unknown> } =
    $props();

  const kind = $derived(lineageKindForOp(op));
  const haplogroup = $derived(resultLinkHaplogroup(op, metrics, details));
  const links = $derived(resultLineageLinks(op, metrics, details));

  function linkLabel(id: LineageExternalLinkId) {
    if (id === "yfull") return message("next.lineage.links.yfull");
    if (id === "ftdna") return message("next.lineage.links.ftdna");
    if (id === "theytree") return message("next.lineage.links.theytree");
    if (id === "phylotree") return "PhyloTree";
    if (id === "mitoleaf") return "mitoLEAF";
    if (id === "isogg") return "ISOGG";
    return message("next.lineage.links.hras");
  }

  function linkDescription(id: LineageExternalLinkId, value: string) {
    if (id === "hras") return message("next.lineage.links.hrasTitle", { haplogroup: value });
    if (id === "phylotree") return `PhyloTree Build 17 (${value})`;
    if (id === "mitoleaf") return `mitoLEAF (${value})`;
    if (id === "isogg") return `ISOGG Y-DNA Tree (${value})`;
    if (id === "ftdna") {
      return kind === "mt"
        ? message("next.lineage.links.ftdnaMtTitle", { haplogroup: value })
        : message("next.lineage.links.ftdnaYTitle", { haplogroup: value });
    }
    if (id === "theytree") {
      return kind === "mt"
        ? message("next.lineage.links.theytreeMtTitle", { haplogroup: value })
        : message("next.lineage.links.theytreeYTitle", { haplogroup: value });
    }
    return kind === "mt"
      ? message("next.lineage.links.yfullMtTitle", { haplogroup: value })
      : message("next.lineage.links.yfullYTitle", { haplogroup: value });
  }
</script>

{#if links.length}
  {@const groupHaplogroup = haplogroup ?? links[0]?.haplogroup ?? ""}
  <div
    class="lineage-external-links"
    role="group"
    aria-label={message("next.lineage.links.group", { haplogroup: groupHaplogroup })}
  >
    {#each links as link (`${link.id}:${link.href}`)}
      {@const disclosure = linkDescription(link.id, link.haplogroup)}
      <ExternalLink href={link.href} button sampleDerived title={disclosure} description={disclosure}>
        <ServiceMark service={link.id} />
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
    gap: 3px;
    margin-block-start: var(--sp-1);
  }
  .lineage-external-links :global(.ui-button) {
    gap: 2px;
    min-height: 26px;
    padding: 3px 3px;
    border: 1px solid var(--c-border);
    border-radius: var(--r-pill);
    background: var(--c-surface-2);
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-weight: 550;
    line-height: 1.2;
    white-space: nowrap;
    transition:
      background var(--dur-fast) var(--ease),
      border-color var(--dur-fast) var(--ease),
      color var(--dur-fast) var(--ease);
  }
  .lineage-external-links :global(.ui-button:not(:disabled, [aria-disabled="true"]):hover) {
    border-color: var(--c-border-strong);
    background: var(--c-surface-3);
    color: var(--c-text);
  }
  @media (max-width: 800px), (pointer: coarse) {
    .lineage-external-links :global(.ui-button) {
      min-height: var(--touch-target);
      min-block-size: var(--touch-target);
      padding: 6px 10px;
    }
  }
</style>
