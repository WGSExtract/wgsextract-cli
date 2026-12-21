<script lang="ts">
  import type { Snippet } from "svelte";

  // ExternalLink on the website: scripts/build-learn-site.mjs substitutes this component for ExternalLink.svelte,
  // so the website pages and their scripts get a plain link and no desktop client or link policy.
  // ExternalLink's other props (description, onOpenSettings, sampleDerived) only serve the desktop's link button.
  let {
    href,
    button = false,
    title,
    children,
  }: {
    href: string;
    button?: boolean;
    title?: string;
    children: Snippet;
  } = $props();
</script>

<a class={button ? "ui-button" : "v2-link"} {href} rel="external noopener" {title}>
  {@render children()}
</a>
