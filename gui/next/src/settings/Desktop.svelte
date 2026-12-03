<script lang="ts">
  import { desktop, type DesktopSettings } from "./api.ts";
  import Network from "./Network.svelte";
  import { settingsText as t } from "./strings.ts";
  let { settings, changed, installing }: {
    settings: DesktopSettings; changed: (patch: Partial<DesktopSettings>) => void; installing: boolean;
  } = $props();
  let saving = $state(false);
  let saved = $state(false);
  let error = $state(false);
  let uiBusy = $state(false);
  let uiError = $state(false);
  const savedOutput = $derived(settings.values.output_directory);
  const savedTemp = $derived(settings.values.temp_directory);
  const savedAwake = $derived(settings.values.keep_awake);
  let output = $derived(savedOutput);
  let temp = $derived(savedTemp);
  let awake = $derived(savedAwake);
  const patch = $derived({
    ...(output !== savedOutput && { output_directory: output }),
    ...(temp !== savedTemp && { temp_directory: temp }),
    ...(awake !== savedAwake && { keep_awake: awake }),
  });
  const dirty = $derived(Object.keys(patch).length > 0);

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!dirty || saving) return;
    saving = true;
    saved = error = false;
    try {
      const { values: persisted } = await desktop<Pick<DesktopSettings, "values">>(
        "next/settings/save", { path: settings.path, target: settings.target, values: patch }, undefined, settings.workspaceRevision,
      );
      changed({ values: persisted });
      output = persisted.output_directory;
      temp = persisted.temp_directory;
      awake = persisted.keep_awake;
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
        {#if installing}<p>{t.classicAfterSetup}</p>{:else}<a href="/classic/">{t.editClassic}</a>{/if}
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
      <button class="primary" type="submit" disabled={saving || !dirty}>{t.save}</button>
      {#if saved && !dirty}<span role="status">{t.saved}</span>{/if}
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
