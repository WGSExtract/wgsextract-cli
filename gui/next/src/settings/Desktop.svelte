<script lang="ts">
  import { bytesPerMiB, desktop, type DesktopSettings, type Theme } from "./api.ts";
  import ThemeControl from "../components/ThemeControl.svelte";
  import AllowedRoots from "./AllowedRoots.svelte";
  import JobHistory from "./JobHistory.svelte";
  import Network from "./Network.svelte";
  import ProblemReport from "./ProblemReport.svelte";
  import { settingsText as t } from "./strings.ts";
  import WorkspaceMove from "./WorkspaceMove.svelte";
  import WorkingCopies from "./WorkingCopies.svelte";
  let {
    settings,
    changed,
    theme,
    changeTheme,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    theme: Theme;
    changeTheme: (theme: Theme) => void;
  } = $props();
  let saving = $state(false);
  let saved = $state(false);
  let restartAfterSave = $state(false);
  let error = $state(false);
  let uiBusy = $state(false);
  let uiError = $state(false);
  let opening = $state(false);
  let openError = $state(false);
  let movePending = $state(false);
  let removingCopies = $state(false);
  const savedOutput = $derived(settings.values.output_directory);
  const savedTemp = $derived(settings.values.temp_directory);
  const savedAwake = $derived(settings.values.keep_awake);
  const savedMaximum = $derived(settings.values.server_max_jobs);
  const savedHistoryJobs = $derived(settings.values.server_job_history_min_jobs);
  const savedHistoryBytes = $derived(settings.values.server_job_history_max_bytes);
  let copyPolicy = $derived(settings.values.working_copies);
  let copyFolder = $derived(settings.values.working_copy_dir);
  let copyCap = $derived(settings.values.working_copy_max_size);
  let copyIdle = $derived(settings.values.working_copy_idle_hours);
  const storagePatch = $derived({
    ...(copyPolicy !== undefined && copyPolicy !== settings.values.working_copies && { working_copies: copyPolicy }),
    ...(copyFolder !== undefined &&
      copyFolder !== settings.values.working_copy_dir && { working_copy_dir: copyFolder }),
    ...(copyCap !== undefined &&
      copyCap !== settings.values.working_copy_max_size && { working_copy_max_size: copyCap }),
    ...(copyIdle !== undefined &&
      copyIdle !== settings.values.working_copy_idle_hours && { working_copy_idle_hours: copyIdle }),
  });
  let output = $derived(savedOutput);
  let temp = $derived(savedTemp);
  let awake = $derived(savedAwake);
  let maximum = $derived(savedMaximum);
  let historyJobs = $derived(savedHistoryJobs);
  let historyMib = $derived(savedHistoryBytes === undefined ? undefined : savedHistoryBytes / bytesPerMiB);
  const historyBytes = $derived(historyMib === undefined ? undefined : Math.round(historyMib * bytesPerMiB));
  const patch = $derived({
    ...(output !== savedOutput && { output_directory: output }),
    ...(temp !== savedTemp && { temp_directory: temp }),
    ...(awake !== savedAwake && { keep_awake: awake }),
    ...(maximum !== undefined && maximum !== savedMaximum && { server_max_jobs: maximum }),
    ...(historyJobs !== undefined && historyJobs !== savedHistoryJobs && { server_job_history_min_jobs: historyJobs }),
    ...(historyBytes !== undefined &&
      historyBytes !== savedHistoryBytes && { server_job_history_max_bytes: historyBytes }),
    ...storagePatch,
  });
  const dirty = $derived(Object.keys(patch).length > 0);

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!dirty || saving || movePending || removingCopies) return;
    saving = true;
    saved = error = false;
    const requiresRestart = Object.keys(patch).some((key) => !Object.hasOwn(storagePatch, key));
    try {
      const { values: persisted } = await desktop<Pick<DesktopSettings, "values">>(
        "next/settings/save",
        { path: settings.path, target: settings.target, values: patch },
        undefined,
        settings.workspaceRevision
      );
      changed({ values: persisted });
      output = persisted.output_directory;
      temp = persisted.temp_directory;
      awake = persisted.keep_awake;
      maximum = persisted.server_max_jobs;
      historyJobs = persisted.server_job_history_min_jobs;
      historyMib =
        persisted.server_job_history_max_bytes === undefined
          ? undefined
          : persisted.server_job_history_max_bytes / bytesPerMiB;
      copyPolicy = persisted.working_copies;
      copyFolder = persisted.working_copy_dir;
      copyCap = persisted.working_copy_max_size;
      copyIdle = persisted.working_copy_idle_hours;
      restartAfterSave = requiresRestart;
      saved = true;
    } catch {
      error = true;
    } finally {
      saving = false;
    }
  }

  async function openBundle() {
    opening = true;
    openError = false;
    try {
      await desktop("open-bundle-workspace", {}, undefined, settings.workspaceRevision);
    } catch {
      openError = true;
    } finally {
      opening = false;
    }
  }

  async function saveUI(ui: "classic" | "next") {
    uiBusy = true;
    uiError = false;
    try {
      await desktop("ui-preference", { ui });
      changed({ ui });
    } catch {
      uiError = true;
    } finally {
      uiBusy = false;
    }
  }
</script>

<div class="utility-page desktop-settings">
  <div class="heading">
    <div>
      <h1>{t.settings}</h1>
      <p>
        {t.settingsSub}
        {#if settings.displayPath}<code>{settings.displayPath}</code>{/if}
      </p>
    </div>
  </div>
  <form onsubmit={save}>
    <section class="utility-section" aria-labelledby="folders-title">
      <h2 id="folders-title">{t.folders}</h2>
      <div class="utility-sheet utility-pad">
        <div class="storage-fields">
          <div class="utility-field">
            <span>{t.workspace}<small>{t.workspaceHelp}</small></span>
            <WorkspaceMove
              workspace={settings.workspace}
              workspaceLabel={settings.workspaceLabel}
              freeBytes={settings.workspaceFreeBytes}
              revision={settings.workspaceRevision}
              disabled={saving || dirty || removingCopies}
              onPending={(pending: boolean) => {
                movePending = pending;
              }}
            />
          </div>
          <div class="utility-field">
            <span>{t.bundle}<small>{t.bundleHelp}</small></span>
            <div class="workspace-action">
              <button type="button" class="utility-button" disabled={opening} onclick={openBundle}>
                {t.openBundle}
              </button>
              {#if openError}<p role="alert">{t.openBundleError}</p>{/if}
            </div>
          </div>
          <fieldset class="utility-advanced" disabled={saving || movePending}>
            <label class="utility-field" for="desktop-output">
              <span>{t.output}<small>{t.outputHelp}</small></span>
              <input id="desktop-output" bind:value={output} placeholder="input-folder/wgse/" />
            </label>
            <label class="utility-field" for="desktop-temp">
              <span>{t.temp}<small>{t.tempHelp}</small></span>
              <input id="desktop-temp" bind:value={temp} placeholder={t.defaultTemp} />
            </label>
          </fieldset>
        </div>
        {#if settings.allowedRoots}
          <AllowedRoots {settings} {changed} disabled={saving || movePending} />
        {/if}
      </div>
    </section>
    <section class="utility-section" aria-labelledby="jobs-title">
      <h2 id="jobs-title">{t.jobs}</h2>
      <div class="utility-sheet utility-pad">
        {#if savedMaximum !== undefined}
          <label class="utility-field" for="desktop-concurrency">
            <span>{t.concurrency}<small>{t.concurrencyHelp}</small></span>
            <input
              id="desktop-concurrency"
              type="number"
              min="1"
              step="1"
              required
              bind:value={maximum}
              disabled={saving || movePending}
            />
          </label>
        {/if}
        {#if settings.jobHistoryLabels && savedHistoryJobs !== undefined && savedHistoryBytes !== undefined}
          <JobHistory
            labels={settings.jobHistoryLabels}
            bind:historyJobs
            bind:historyMib
            maxMib={Number.MAX_SAFE_INTEGER / bytesPerMiB}
            disabled={saving || movePending}
          />
        {/if}
        <label class="utility-field" for="desktop-awake">
          <span>{t.awake}<small>{t.awakeHelp}</small></span>
          <input
            class="ui-switch"
            id="desktop-awake"
            type="checkbox"
            bind:checked={awake}
            disabled={saving || movePending}
          />
        </label>
      </div>
    </section>
    {#if settings.workingCopyLabels && settings.values.working_copies !== undefined}
      {@const labels = settings.workingCopyLabels}
      <section class="utility-section" aria-labelledby="storage-title">
        <h2 id="storage-title">{labels.heading}</h2>
        <div class="utility-sheet utility-pad">
          <fieldset
            class="utility-advanced"
            disabled={saving || movePending || removingCopies}
            aria-labelledby="storage-title"
          >
            <label class="utility-field" for="storage-policy">
              <span>
                <span id="storage-policy-label">{labels.policy}</span><small id="storage-policy-help">
                  {labels.policyHelp}
                </small>
              </span>
              <select
                id="storage-policy"
                bind:value={copyPolicy}
                aria-labelledby="storage-policy-label"
                aria-describedby="storage-policy-help"
              >
                <option value="auto">{labels.auto}</option><option value="always">{labels.always}</option><option
                  value="never"
                >
                  {labels.never}
                </option>
              </select>
            </label>
            <label class="utility-field" for="storage-folder">
              <span>{labels.folder}<small>{labels.folderHelp}</small></span>
              <input id="storage-folder" bind:value={copyFolder} placeholder={labels.folderDefault} />
            </label>
            <label class="utility-field" for="storage-cap">
              <span>{labels.sizeCap}<small>{labels.sizeHelp}</small></span>
              <input
                class="storage-number"
                id="storage-cap"
                type="number"
                min="0"
                step="any"
                required
                bind:value={copyCap}
              />
            </label>
            <label class="utility-field" for="storage-idle">
              <span>{labels.idleHours}</span>
              <input
                class="storage-number"
                id="storage-idle"
                type="number"
                min="0"
                step="any"
                required
                bind:value={copyIdle}
              />
            </label>
          </fieldset>
          <WorkingCopies
            {labels}
            revision={settings.workspaceRevision}
            savedValues={settings.values}
            disabled={saving || movePending || Object.keys(storagePatch).length > 0}
            bind:removing={removingCopies}
          />
        </div>

        <style>
          .utility-field input.storage-number {
            width: 11ch;
          }
        </style>
      </section>
    {/if}
    <div class="utility-actions settings-save">
      <button class="primary" type="submit" disabled={saving || movePending || removingCopies || !dirty}>
        {t.save}
      </button>
      {#if saved && !dirty}<span role="status">{t.saved}{restartAfterSave ? ` ${t.restartSettings}` : ""}</span>{/if}
      {#if error}<span role="alert">{t.saveError}</span>{/if}
    </div>
  </form>

  <section class="utility-section" aria-labelledby="display-title">
    <h2 id="display-title">{t.display}</h2>
    <div class="utility-sheet utility-pad">
      <ThemeControl {theme} change={changeTheme} />
      <label class="utility-field" for="startup-ui">
        <span>{t.startup}</span>
        <select
          id="startup-ui"
          value={settings.ui}
          disabled={uiBusy}
          onchange={(e) => {
            const value = e.currentTarget.value;
            e.currentTarget.value = settings.ui;
            if (value === "classic" || value === "next") void saveUI(value);
          }}
        >
          <option value="classic">{t.classic}</option><option value="next">{t.next}</option>
        </select>
      </label>
      {#if uiError}<p role="alert">{t.saveError}</p>{/if}
    </div>
  </section>
  <Network network={settings.network} changed={(network: DesktopSettings["network"]) => changed({ network })} />
  <section class="utility-section" aria-labelledby="diagnostics-title">
    <h2 id="diagnostics-title">{t.diagnostics}</h2>
    <div class="utility-sheet utility-pad">
      <div class="utility-field">
        <span>{t.tools}<small>{t.toolsHelp}</small></span>
        <div class="utility-actions"><a href="#install">{t.reviewTools}</a><a href="#setup">{t.setupLink}</a></div>
      </div>
      <ProblemReport {settings} />
    </div>
  </section>
  {#if settings.appVersion || settings.hostName}
    <section class="utility-section" aria-labelledby="settings-about">
      <h2 id="settings-about">{t.about}</h2>
      {#if settings.appVersion}<p>WGS Extract {settings.appVersion}</p>{/if}
      {#if settings.hostName}
        <details>
          <summary>{t.computerName}</summary>
          <p>{settings.hostName}</p>
        </details>
      {/if}
    </section>
  {/if}
</div>
