<script lang="ts">
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import { desktopLocation } from "../desktop-location.ts";
  import { message } from "../locale.ts";
  import { libraryLimitMessage } from "../library-limit.ts";
  const catalog = useLibraryCatalog();
  const { remote } = desktopLocation();
  const notice = $derived(libraryLimitMessage(catalog.truncated(), catalog.people(), catalog.unassigned()));
</script>

{#if notice}
  <aside class="notice library-notice">
    <div role="status"><strong>{message("next.library.limit.title")}</strong> {remote() ? "" : notice}</div>
    <p>
      {#if remote()}{message("next.library.limit.remote")}
      {:else if catalog.accessOnly()}{message("next.library.limit.accessOnly")}
      {:else if catalog.accessOnly() === false}
        {message("next.library.limit.local")}
        <a href="/next/settings#allowed-roots" onclick={(event) => event.currentTarget.closest("dialog")?.close()}>
          “{message("next.settings.roots")}”
        </a>.
      {/if}
    </p>
  </aside>
{/if}
