<script lang="ts">
  import { onMount } from "svelte";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { desktop, type Inventory } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  let { demo, docsAllowed }: { demo: boolean; docsAllowed: boolean } = $props();
  let inventory = $state<Inventory>();
  let checking = $state(false);
  const controller = new AbortController();
  async function check() {
    checking = true;
    inventory = undefined;
    try {
      inventory = await desktop<Inventory>("next/tools", {}, controller.signal);
    } catch { if (!controller.signal.aborted) inventory = { status: "check_failed" }; }
    finally { checking = false; }
  }
  onMount(() => {
    if (!demo) void check();
    return () => controller.abort();
  });
</script>

<div class="utility-page">
  <a class="back" href="#settings">{t.settings}</a>
  <div class="heading">
    <div><h1>{t.tools}</h1><p>{t.toolsHelp}</p></div>
    {#if !demo}<button type="button" class="utility-button" disabled={checking} onclick={check}>{t.check}</button>{/if}
  </div>
  {#if demo}<p>{t.demo}</p>{/if}
  {#if checking}<p role="status">{t.checking}</p>{/if}
  {#if inventory?.status === "ok"}
    {#if inventory.cliVersion}<p>{t.cliVersion(inventory.cliVersion)}</p>{/if}
    {#each ["mandatory", "optional"] as group (group)}
      <section class="utility-section"><h2>{group === "mandatory" ? t.mandatory : t.optional}</h2>
        <ul class="utility-sheet utility-list">
          {#each inventory.tools.filter((tool) => tool.group === group) as tool (tool.name)}
            <li><strong>{tool.name}</strong><span>{t.toolStatuses[tool.status]}{tool.version ? ` · ${tool.version}` : ""}</span></li>
          {/each}
        </ul>
      </section>
    {/each}
  {:else if inventory}
    <p role="alert">{t.checkFailures[inventory.status]}</p><a href="#setup">{t.setupLink}</a>
  {/if}
  {#if docsAllowed}
    <p><ExternalLink href="https://wgsextract.github.io/wgsextract-cli/installation.html">{t.installHelp}</ExternalLink></p>
  {/if}
</div>
