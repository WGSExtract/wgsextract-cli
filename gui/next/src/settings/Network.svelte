<script lang="ts">
  import { desktopLocation } from "../desktop-location.ts";
  import { desktop, DesktopResponseError, type Mode, type Network } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  const { remote } = desktopLocation();
  let {
    network,
    changed,
    firstRun = false,
  }: { network: Network; changed: (value: Network) => void; firstRun?: boolean } = $props();
  let busy = $state(false);
  let error = $state<string>();
  async function save(change: Partial<Pick<Network, "consent" | "mode" | "allowUpdateChecks">>) {
    if (busy) return;
    busy = true;
    error = undefined;
    try {
      changed(await desktop<Network>("network-settings", change));
    } catch (err) {
      error = err instanceof DesktopResponseError ? `${t.networkError} (${err.message})` : t.networkError;
    } finally {
      busy = false;
    }
  }
  const modes: Mode[] = ["automatic", "full", "low", "off"];
</script>

<section id="network" class="utility-section" aria-labelledby="network-title">
  <h2 id="network-title" tabindex="-1">{t.network}</h2>
  <div class="settings-rows">
    {#if network.consent === "pending"}
      <div class="network-consent">
        <p>{t.consent}</p>
        <div class="utility-actions">
          <button
            class="primary"
            type="button"
            disabled={busy}
            onclick={() => save({ consent: "deferred", mode: "off" })}
          >
            {t.stayOffline}
          </button>
          <button
            class="utility-button"
            type="button"
            disabled={busy}
            onclick={() => save({ consent: "accepted", mode: "automatic" })}
          >
            {t.allowUpdates}
          </button>
        </div>
      </div>
    {:else}
      <label class="utility-field" for="network-mode">
        <span>{t.mode}<small>{network.mode === "automatic" ? t.detected(network.detectedCost) : ""}</small></span>
        <select
          id="network-mode"
          disabled={busy}
          value={network.mode}
          onchange={(e) => {
            const value = e.currentTarget.value;
            e.currentTarget.value = network.mode;
            const mode = modes.find((item) => item === value);
            if (mode) void save({ mode });
          }}
        >
          {#each modes as mode (mode)}<option value={mode}>{t.modes[mode]}</option>{/each}
        </select>
      </label>
      <label class="utility-field" for="allow-updates">
        <span>{t.allowUpdates}<small>{t.updateDestination}</small></span>
        <input
          class="ui-switch"
          id="allow-updates"
          type="checkbox"
          checked={network.allowUpdateChecks}
          disabled={busy}
          onchange={(e) => {
            const checked = e.currentTarget.checked;
            e.currentTarget.checked = network.allowUpdateChecks;
            void save({ allowUpdateChecks: checked });
          }}
        />
      </label>
    {/if}
    {#if !firstRun}
      <div class="network-summary">
        <p><strong>{t.offline}</strong> {t.publicDownloads}</p>
        <p>{t.sampleOptIn}</p>
        {#if !remote()}<div class="utility-field">
            <span>{t.remoteViewer}<small>{t.remoteViewerHelp}</small></span>
            <a class="ui-button" data-size="small" href="/next/viewer">{t.openViewer}</a>
          </div>{/if}
      </div>
    {/if}
    {#if error}<p role="alert">{error}</p>{/if}
  </div>
</section>

<style>
  #network {
    scroll-margin-block-start: var(--sp-4);
  }
  .network-consent p {
    margin-block: 0 var(--sp-2);
  }
</style>
