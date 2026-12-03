<script lang="ts">
  import type { Snippet } from "svelte";
  import { text } from "./text.ts";

  let { href, children }: { href: string; children: Snippet } = $props();
  let failure = $state<"blocked" | "open" | undefined>();
  let pending = $state(false);
  const demo = import.meta.env.DEV;

  async function open(event: MouseEvent) {
    if (!event.isTrusted || pending) return;
    failure = undefined;
    pending = true;
    const token = (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__
      ?? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content ?? "";
    try {
      const response = await fetch("/api/docs/open", {
        method: "POST",
        redirect: "error",
        headers: { "content-type": "application/json", "x-gfc-token": token },
        body: JSON.stringify({ url: href }),
      });
      if (!response.ok) failure = response.status === 403 ? "blocked" : "open";
    } catch {
      failure = "open";
    } finally {
      pending = false;
    }
  }
</script>

{#if demo}
  <a class="v2-link" {href} target="_blank" rel="noopener noreferrer">{@render children()}</a>
{:else}
  <button class="v2-link learn-external" type="button" aria-busy={pending} onclick={open}>{@render children()}</button>
  {#if failure}
    <small class="learn-link-error" role="status">
      {#if failure === "blocked"}
        {text.linkBlocked} <a class="v2-link" href="/classic/">{text.openClassic}</a>
      {:else}
        {text.linkFailed}
      {/if}
    </small>
  {/if}
{/if}
