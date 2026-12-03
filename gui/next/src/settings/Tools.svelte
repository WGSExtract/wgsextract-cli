<script lang="ts">
  import { onMount } from "svelte";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { desktop } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  let { demo, docsAllowed }: { demo: boolean; docsAllowed: boolean } = $props();
  type Tool = { name: string; version?: string; path?: string };
  type Inventory = { mandatory: Tool[]; optional: Tool[]; unavailable_on_platform: string[] };
  let inventory = $state<Inventory>();
  let checking = $state(false);
  let error = $state(false);
  const controller = new AbortController();
  async function check() {
    checking = true;
    error = false;
    try {
      const { details } = await desktop<{ details: Inventory }>("next/tools", {}, controller.signal);
      inventory = details;
    } catch { if (!controller.signal.aborted) error = true; }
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
  {#if error}<p role="alert">{t.toolsMissing}</p><a href="#setup">{t.setupStatus}</a>{/if}
  {#if inventory}
    {#each [{ label: t.mandatory, tools: inventory.mandatory }, { label: t.optional, tools: inventory.optional }] as group (group.label)}
      <section class="utility-section"><h2>{group.label}</h2>
        <ul class="utility-sheet utility-list">
          {#each group.tools as tool (tool.name)}
            <li><strong>{tool.name}</strong><span>{tool.version?.startsWith("Error:") ? t.blocked : tool.path ? t.installed : t.missing}</span></li>
          {/each}
        </ul>
      </section>
    {/each}
    {#if inventory.unavailable_on_platform.length}
      <section class="utility-section"><h2>{t.unavailable}</h2><p>{inventory.unavailable_on_platform.join(", ")}</p></section>
    {/if}
  {/if}
  {#if docsAllowed}
    <p><ExternalLink href="https://wgsextract.github.io/wgsextract-cli/installation.html">{t.installHelp}</ExternalLink></p>
  {/if}
</div>
