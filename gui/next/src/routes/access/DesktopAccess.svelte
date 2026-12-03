<script lang="ts">
  import { ScanLine, Smartphone } from "@lucide/svelte";
  import { accessText, type DesktopAccessPage } from "./text.ts";

  let { page, demo }: { page: DesktopAccessPage; demo: boolean } = $props();
  const { viewer, phone } = accessText;
</script>

<div class="access-page">
  {#if page === "viewer"}
    <header class="heading">
      <div>
        <h1>{viewer.title}</h1>
        <p>{viewer.intro}</p>
      </div>
      {#if !demo}
        <a class="primary" href="/viewer?from=next"><ScanLine size={17} aria-hidden="true" />{viewer.open}</a>
      {/if}
    </header>
    <p>{demo ? viewer.demo : viewer.data}</p>
    <section class="sheet access-notes" aria-labelledby="viewer-read">
      <h2 id="viewer-read">{viewer.readTitle}</h2>
      <p>{viewer.read}</p>
      <p>{viewer.controls}</p>
    </section>
  {:else}
    <header class="heading">
      <div>
        <h1>{phone.title}</h1>
        <p>{phone.intro}</p>
      </div>
    </header>
    <aside class="notice">
      <Smartphone size={17} aria-hidden="true" />
      <div><strong>{phone.unavailable}</strong><span>{phone.explanation}</span></div>
    </aside>
    <section class="sheet access-notes" aria-labelledby="phone-safeguards">
      <h2 id="phone-safeguards">{phone.safeguards}</h2>
      <ul>
        <li>{phone.connection}</li>
        <li>{phone.approval}</li>
        <li>{phone.permissions}</li>
        <li>{phone.log}</li>
      </ul>
    </section>
  {/if}
</div>

<style>
  .access-page { max-width: 860px; }
  .heading { flex-wrap: wrap; }
  .access-notes { padding: 16px; margin-block: 24px; }
  h2 { margin: 0 0 8px; font-size: 19px; line-height: 1.3; }
  p, ul { line-height: 1.6; }
  .access-notes :is(p, ul) { margin: 0; max-width: 68ch; color: var(--c-text-2); }
  .access-notes p + p { margin-top: 8px; }
  ul { padding-inline-start: 20px; }
  li + li { margin-top: 8px; }
</style>
