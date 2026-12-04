<script lang="ts">
  import type { Snippet } from "svelte";
  import SectionHeading from "./SectionHeading.svelte";

  let { id, title, children }: { id: string; title: string; children: Snippet } = $props();
</script>

<section class="v2-sheet v2-sheet__pad learn-example" {id} tabindex="-1">
  <SectionHeading anchor={id} {title} level={3} />
  {@render children()}
</section>
