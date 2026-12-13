<script lang="ts">
  import type { Snippet } from "svelte";
  import { safePublicHttpsUrl } from "../../../../app/shared/learn-doc-links.ts";
  import { desktopLocation } from "../../desktop-location.ts";
  import { desktopToken } from "../../settings/api.ts";
  import { text } from "./text.ts";

  let {
    href,
    onOpenSettings,
    button = false,
    sampleDerived = false,
    title,
    description,
    children,
  }: {
    href: string;
    onOpenSettings?: () => void;
    button?: boolean;
    /** True when the URL carries sample-derived data (e.g. a haplogroup) that requires server consent. */
    sampleDerived?: boolean;
    title?: string;
    description?: string;
    children: Snippet;
  } = $props();
  const descriptionId = $props.id();
  const { remote } = desktopLocation();
  const safeHref = $derived(safePublicHttpsUrl(href)?.href);
  let failure = $state<"blocked" | "open" | "preview" | undefined>();
  let pending = $state(false);

  async function openDesktopLink(event: MouseEvent) {
    if (!safeHref) {
      event.preventDefault();
      failure = "open";
      return;
    }
    const token = desktopToken();
    const isRemote = remote();
    // Static docs/repo links in browser preview or remote sessions open natively via the <a> tag.
    if (!sampleDerived && (!token || isRemote)) return;
    event.preventDefault();
    if (!event.isTrusted || pending) return;
    if (sampleDerived && !token && !isRemote) {
      failure = "preview";
      return;
    }
    failure = undefined;
    pending = true;
    const tab = isRemote ? window.open("about:blank", "_blank") : null;
    if (isRemote && !tab) {
      pending = false;
      failure = "open";
      return;
    }
    if (tab) tab.opener = null;
    try {
      const response = await fetch(tab ? "/api/next/docs/link" : "/api/docs/open", {
        method: "POST",
        redirect: "error",
        headers: {
          "content-type": "application/json",
          ...(token ? { "x-gfc-token": token } : {}),
        },
        body: JSON.stringify({ url: safeHref }),
      });
      if (!response.ok) {
        tab?.close();
        failure = response.status === 403 ? "blocked" : "open";
      } else if (tab) {
        const target = (await response.json()) as { href: string };
        tab.location.replace(target.href);
      }
    } catch {
      tab?.close();
      failure = "open";
    } finally {
      pending = false;
    }
  }
</script>

{#if sampleDerived}
  <button
    class={button ? "ui-button" : "v2-link learn-external"}
    data-kind={button ? "quiet" : undefined}
    data-size={button ? "small" : undefined}
    type="button"
    {title}
    aria-describedby={description ? descriptionId : undefined}
    aria-busy={pending}
    onclick={openDesktopLink}
  >
    {@render children()}
  </button>
{:else}
  <a
    class={button ? "ui-button" : "v2-link learn-external"}
    data-kind={button ? "quiet" : undefined}
    data-size={button ? "small" : undefined}
    href={safeHref}
    target="_blank"
    rel="noopener noreferrer"
    {title}
    aria-describedby={description ? descriptionId : undefined}
    aria-busy={pending}
    onclick={openDesktopLink}
  >
    {@render children()}
  </a>
{/if}{#if description}<span id={descriptionId} class="visually-hidden">{description}</span>{/if}{#if failure}
  <small class="learn-link-error" role="status">
    {#if failure === "blocked"}
      {text.linkBlocked} <a class="v2-link" href="/next/settings" onclick={onOpenSettings}>{text.openSettings}</a>
    {:else if failure === "preview"}
      {text.previewDocs}
    {:else}
      {text.linkFailed}
    {/if}
  </small>
{/if}

<style>
  .learn-external {
    display: inline;
    padding: 0;
    border: none;
    background: none;
    color: var(--c-primary);
    font: inherit;
    text-align: start;
    cursor: pointer;
    text-decoration: underline;
    text-underline-offset: 0.18em;
    overflow-wrap: anywhere;
  }
  .learn-external:hover {
    color: var(--c-primary-hover);
  }
  .learn-link-error {
    display: block;
    flex-basis: 100%;
    margin-top: var(--sp-1);
    color: var(--c-warn);
  }
  .learn-link-error a {
    color: var(--c-primary);
  }
</style>
