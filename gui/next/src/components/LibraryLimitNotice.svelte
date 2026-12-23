<script lang="ts">
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import { libraryLimitMessage } from "../library-limit.ts";
  const catalog = useLibraryCatalog();
  const notice = $derived(libraryLimitMessage(catalog.truncated(), catalog.people(), catalog.unassigned()));
</script>

{#if notice}
  <aside class="notice library-notice" role="status">{notice}</aside>
{/if}
