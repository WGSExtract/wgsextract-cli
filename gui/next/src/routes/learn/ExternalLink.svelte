<script lang="ts">
  import type { Snippet } from "svelte";
  import { desktopToken } from "../../settings/api.ts";
  import { text } from "./text.ts";

  let { href, children }: { href: string; children: Snippet } = $props();
  let failure = $state<"blocked" | "open" | "preview" | undefined>();
  let pending = $state(false);
  async function open(event: MouseEvent) {
    if (!event.isTrusted || pending) return;
    const token = desktopToken();
    if (!token) {
      failure = "preview";
      return;
    }
    failure = undefined;
    pending = true;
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

<button class="v2-link learn-external" type="button" aria-busy={pending} onclick={open}>
  {@render children()}
</button>{#if failure}
  <small class="learn-link-error" role="status">
    {#if failure === "blocked"}
      {text.linkBlocked} <a class="v2-link" href="#settings">{text.openSettings}</a>
    {:else if failure === "preview"}
      {text.previewDocs}
    {:else}
      {text.linkFailed}
    {/if}
  </small>
{/if}
