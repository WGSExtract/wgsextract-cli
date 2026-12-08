<script lang="ts">
  import { onDestroy } from "svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import { text } from "../strings.ts";
  import { desktop } from "./api.ts";
  import SetupLog from "./SetupLog.svelte";
  import { settingsText as t } from "./strings.ts";

  let { retry }: { retry: () => void } = $props();
  let log = $state<string[]>([]);
  let ready = $state(false);
  let loading = $state(false);
  const scope = new AbortController();
  function readLog() {
    if (loading) return;
    loading = true;
    void desktop<{ log: string[] }>("next/setup/job-server", {}, scope.signal)
      .then((result) => {
        log = result.log.flatMap((entry) => t.serverEvents[entry] ?? []);
      })
      .catch(() => {})
      .finally(() => {
        ready = true;
        loading = false;
      });
  }
  onDestroy(() => scope.abort());
</script>

<StateNotice kind="failed" title={t.serverUnavailable} announce="status">
  {#snippet description()}
    <p>{t.serverUnavailableHelp}</p>
  {/snippet}
  {#snippet actions()}
    <button type="button" class="ui-button" onclick={retry}>{text.retry}</button>
    <a class="ui-button" href="/next/setup">{t.setupLink}</a>
    {#if !ready}<button class="ui-button" type="button" disabled={loading} onclick={readLog}>{t.serverLog}</button>{/if}
  {/snippet}
</StateNotice>
{#if ready}<SetupLog title={t.serverLog} log={log.join("\n") || t.serverNoLog} initiallyOpen />{/if}
