<script lang="ts">
  import { desktop, type DesktopSettings } from "./api.ts";
  import Network from "./Network.svelte";
  import { settingsText as t } from "./strings.ts";
  let { settings, changed }: { settings: DesktopSettings; changed: (patch: Partial<DesktopSettings>) => void } = $props();
  let output = $state("");
  let temp = $state("");
  let awake = $state(false);
  let saving = $state(false);
  let saved = $state(false);
  let error = $state(false);
  let uiBusy = $state(false);
  let uiError = $state(false);
  const savedValues = $derived(settings.values);

  $effect(() => {
    output = savedValues.output_directory;
    temp = savedValues.temp_directory;
    awake = savedValues.keep_awake;
  });

  async function save(event: SubmitEvent) {
    event.preventDefault();
    saving = true;
    saved = error = false;
    const values = { output_directory: output.trim(), temp_directory: temp.trim(), keep_awake: awake };
    const patch = Object.fromEntries(Object.entries(values).filter(([key, value]) => value !== settings.values[key as keyof typeof values]));
    try {
      if (Object.keys(patch).length) await desktop("next/settings/save", { path: settings.path, values: patch }, undefined, settings.workspaceRevision);
      changed({ values });
      saved = true;
    } catch { error = true; }
    finally { saving = false; }
  }

  async function saveUI(ui: "classic" | "next") {
    uiBusy = true;
    uiError = false;
    try {
      await desktop("ui-preference", { ui });
      changed({ ui });
    } catch { uiError = true; }
    finally { uiBusy = false; }
  }
</script>

<div class="utility-page">
  <div class="heading"><div><h1>{t.settings}</h1><p>{t.settingsSub} <code>{settings.path}</code></p></div></div>
  <form onsubmit={save}>
    <section class="utility-section" aria-labelledby="folders-title">
      <h2 id="folders-title">{t.folders}</h2>
      <div class="utility-sheet utility-pad">
        <div class="utility-field"><span>{t.workspace}<small>{t.workspaceHelp}</small></span><code>{settings.workspace}</code></div>
        <div class="utility-field"><span>{t.bundle}<small>{t.bundleHelp}</small></span><code>{settings.bundleWorkspace}</code></div>
        <label class="utility-field" for="desktop-output"><span>{t.output}<small>{t.outputHelp}</small></span>
          <input id="desktop-output" bind:value={output} disabled={saving}></label>
        <label class="utility-field" for="desktop-temp"><span>{t.temp}<small>{t.tempHelp}</small></span>
          <input id="desktop-temp" bind:value={temp} disabled={saving}></label>
        <a href="/classic/">{t.editClassic}</a>
      </div>
    </section>
    <section class="utility-section" aria-labelledby="jobs-title">
      <h2 id="jobs-title">{t.jobs}</h2>
      <div class="utility-sheet utility-pad">
        <label class="utility-field" for="desktop-awake"><span>{t.awake}<small>{t.awakeHelp}</small></span>
          <input id="desktop-awake" type="checkbox" bind:checked={awake} disabled={saving}></label>
      </div>
    </section>
    <div class="utility-actions">
      <button class="primary" type="submit" disabled={saving}>{t.save}</button>
      {#if saved}<span role="status">{t.saved}</span>{/if}
      {#if error}<span role="alert">{t.saveError}</span>{/if}
    </div>
  </form>

  <section class="utility-section" aria-labelledby="display-title">
    <h2 id="display-title">{t.display}</h2>
    <div class="utility-sheet utility-pad">
      <label class="utility-field" for="startup-ui"><span>{t.startup}</span>
        <select id="startup-ui" value={settings.ui} disabled={uiBusy} onchange={(e) => {
          const value = e.currentTarget.value;
          e.currentTarget.value = settings.ui;
          if (value === "classic" || value === "next") void saveUI(value);
        }}><option value="classic">{t.classic}</option><option value="next">{t.next}</option></select>
      </label>
      {#if uiError}<p role="alert">{t.saveError}</p>{/if}
    </div>
  </section>
  <Network network={settings.network} changed={(network) => changed({ network })} />
  <section class="utility-section" aria-labelledby="diagnostics-title">
    <h2 id="diagnostics-title">{t.diagnostics}</h2>
    <div class="utility-sheet utility-pad"><div class="utility-actions">
      <a href="#install">{t.tools}</a><a href="#setup">{t.setupStatus}</a>
    </div></div>
  </section>
  {#if settings.appVersion}
    <section class="utility-section"><h2>{t.about}</h2><p>WGS Extract {settings.appVersion}</p></section>
  {/if}
</div>
