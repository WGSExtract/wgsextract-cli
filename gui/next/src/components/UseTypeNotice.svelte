<script lang="ts">
  import { message } from "../locale.ts";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { distinctLicenseName, restrictionHeadline, type UseTypeRestrictionInfo } from "../use-type.ts";

  let {
    restrictions,
    compact = false,
    showSettingsLink = !compact,
  }: {
    restrictions: readonly UseTypeRestrictionInfo[];
    compact?: boolean;
    showSettingsLink?: boolean;
  } = $props();

  const first = $derived(restrictions[0]);
  const headline = $derived(first ? restrictionHeadline(first) : "");
  const disallowed = $derived(restrictions.filter((item) => item.status === "disallowed"));
</script>

{#if first}
  {#if compact}
    <div class="use-type-compact" role={first.status === "error" ? "alert" : "note"}>
      <strong class="use-type-headline">{headline}</strong>
      {#each disallowed as item (item.id)}
        {@const name = distinctLicenseName(item)}
        <span class="use-type-detail">
          {#if name}<strong>{name}:</strong>
          {/if}{item.summary}
          {#if item.licenseUrl}
            <span class="use-type-terms">
              {message("next.policy.licenseTerms")}
              <ExternalLink href={item.licenseUrl}>{item.licenseUrl}</ExternalLink>
            </span>
          {/if}
        </span>
      {/each}
    </div>
  {:else}
    <aside class="notice use-type-banner" role={first.status === "error" ? "alert" : "status"}>
      <div class="use-type-banner-body">
        <strong>{headline}</strong>
        {#each disallowed as item (item.id)}
          {@const name = distinctLicenseName(item)}
          <p>
            {#if name}<strong>{name}:</strong>
            {/if}{item.summary}
            {#if item.licenseUrl}
              <span class="use-type-terms">
                {message("next.policy.licenseTerms")}
                <ExternalLink href={item.licenseUrl}>{item.licenseUrl}</ExternalLink>
              </span>
            {/if}
          </p>
        {/each}
      </div>
      {#if showSettingsLink && first.status !== "loading"}
        <a class="ui-button" data-size="small" href="/next/settings">{message("next.policy.changeUseType")}</a>
      {/if}
    </aside>
  {/if}
{/if}

<style>
  .use-type-compact {
    display: grid;
    gap: 2px;
    margin-block-start: 4px;
    font-size: var(--fs-xs);
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
  .use-type-headline {
    color: var(--c-text);
    font-weight: 600;
  }
  .use-type-terms {
    display: inline;
  }
  .use-type-banner {
    display: flex;
    flex-wrap: wrap;
    align-items: start;
    justify-content: space-between;
    gap: var(--sp-3);
    margin-block: var(--sp-3);
  }
  .use-type-banner-body {
    flex: 1 1 260px;
    min-width: 0;
  }
  .use-type-banner-body p {
    margin: 4px 0 0;
    font-size: var(--fs-sm);
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
</style>
