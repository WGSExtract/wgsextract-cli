<script lang="ts">
  import { resolveWorkspaceDisplayPath } from "../../../app/shared/workspace-paths.ts";
  import { tick } from "svelte";
  import { scrollIntoScrollParent } from "../scroll-into-view.ts";
  import {
    bytesPerMiB,
    desktop,
    DesktopResponseError,
    saveUIPreference,
    type DesktopSettings,
    type Theme,
  } from "./api.ts";
  import AboutContent from "../AboutContent.svelte";
  import ThemeControl from "../components/ThemeControl.svelte";
  import JobHistory from "./JobHistory.svelte";
  import LanguageControl from "./LanguageControl.svelte";
  import LinkNamesControl from "./LinkNamesControl.svelte";
  import Network from "./Network.svelte";
  import RemoteAccess from "./RemoteAccess.svelte";
  import { parityText } from "./parity-text.ts";
  import StorageFolders from "./StorageFolders.svelte";
  import { settingsText as t } from "./strings.ts";
  import { text } from "../strings.ts";
  import ToolCheck from "./ToolCheck.svelte";
  import type { UpdateResult } from "./updates.ts";
  import UseTypeControl from "./UseTypeControl.svelte";
  import WorkingCopies from "./WorkingCopies.svelte";
  let {
    settings,
    changed,
    theme,
    changeTheme,
    linkNames,
    changeLinkNames,
    update,
    checkUpdate,
    focusNetwork,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    theme: Theme;
    changeTheme: (theme: Theme) => void;
    linkNames: boolean;
    changeLinkNames: (next: boolean) => void;
    update?: UpdateResult;
    checkUpdate?: () => void;
    focusNetwork?: boolean;
  } = $props();
  $effect(() => {
    const hashNetwork = typeof location !== "undefined" && location.hash === "#network";
    if (focusNetwork || hashNetwork) {
      void tick().then(() => {
        const section = document.getElementById("network");
        scrollIntoScrollParent(section, { block: "start" });
        document.getElementById("network-title")?.focus({ preventScroll: true });
      });
    }
  });
  let saving = $state(false);
  let saved = $state(false);
  let restartAfterSave = $state(false);
  let error = $state<string>();
  let uiBusy = $state(false);
  let uiError = $state<string>();
  let movePending = $state(false);
  let removingCopies = $state(false);
  const labels = $derived(parityText(settings.parityLabels));
  const roots = $derived({ users: settings.workspace, bundle: settings.bundleWorkspace });
  const configDisplayPath = $derived(resolveWorkspaceDisplayPath(settings.displayPath ?? "", roots));
  const savedAtomic = $derived(settings.values.atomic_outputs);
  const savedAwake = $derived(settings.values.keep_awake);
  const savedMaximum = $derived(settings.values.server_max_jobs);
  const savedHistoryJobs = $derived(settings.values.server_job_history_min_jobs);
  const savedHistoryBytes = $derived(settings.values.server_job_history_max_bytes);
  const savedCopyPolicy = $derived(settings.values.working_copies);
  const savedCopyFolder = $derived(resolveWorkspaceDisplayPath(settings.values.working_copy_dir ?? "", roots));
  const savedCopyCap = $derived(settings.values.working_copy_max_size);
  const savedCopyIdle = $derived(settings.values.working_copy_idle_hours);
  let copyPolicy = $derived(savedCopyPolicy);
  let copyFolder = $derived(savedCopyFolder);
  let copyCap = $derived(savedCopyCap);
  let copyIdle = $derived(savedCopyIdle);
  const storagePatch = $derived({
    ...(copyPolicy !== undefined && copyPolicy !== savedCopyPolicy && { working_copies: copyPolicy }),
    ...(copyFolder !== savedCopyFolder && { working_copy_dir: copyFolder }),
    ...(copyCap !== undefined && copyCap !== savedCopyCap && { working_copy_max_size: copyCap }),
    ...(copyIdle !== undefined && copyIdle !== savedCopyIdle && { working_copy_idle_hours: copyIdle }),
  });
  let atomic = $derived(savedAtomic);
  let awake = $derived(savedAwake);
  let maximum = $derived(savedMaximum);
  let historyJobs = $derived(savedHistoryJobs);
  let historyMib = $derived(savedHistoryBytes === undefined ? undefined : savedHistoryBytes / bytesPerMiB);
  const historyBytes = $derived(historyMib === undefined ? undefined : Math.round(historyMib * bytesPerMiB));
  const patch = $derived({
    ...(atomic !== savedAtomic && { atomic_outputs: atomic }),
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
    saved = false;
    error = undefined;
    const requiresRestart = Object.keys(patch).some((key) => !Object.hasOwn(storagePatch, key));
    try {
      const { values: persisted } = await desktop<Pick<DesktopSettings, "values">>(
        "next/settings/save",
        { path: settings.path, target: settings.target, values: patch },
        undefined,
        settings.workspaceRevision
      );
      changed({ values: persisted });
      atomic = persisted.atomic_outputs;
      awake = persisted.keep_awake;
      maximum = persisted.server_max_jobs;
      historyJobs = persisted.server_job_history_min_jobs;
      historyMib =
        persisted.server_job_history_max_bytes === undefined
          ? undefined
          : persisted.server_job_history_max_bytes / bytesPerMiB;
      copyPolicy = persisted.working_copies;
      copyFolder = resolveWorkspaceDisplayPath(persisted.working_copy_dir ?? "", roots);
      copyCap = persisted.working_copy_max_size;
      copyIdle = persisted.working_copy_idle_hours;
      restartAfterSave = requiresRestart;
      saved = true;
    } catch (err) {
      error = err instanceof DesktopResponseError ? `${t.saveError} (${err.message})` : t.saveError;
    } finally {
      saving = false;
    }
  }

  async function saveUI(ui: "classic" | "next") {
    uiBusy = true;
    uiError = undefined;
    try {
      await saveUIPreference(ui);
      changed({ ui });
    } catch (err) {
      uiError = err instanceof DesktopResponseError ? `${t.saveError} (${err.message})` : t.saveError;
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
        {#if configDisplayPath}<code>{configDisplayPath}</code>{/if}
      </p>
    </div>
  </div>
  <section class="utility-section" aria-labelledby="analysis-tools-title">
    <h2 id="analysis-tools-title">{t.analysisTools}</h2>
    <div class="settings-rows">
      <ToolCheck revision={settings.workspaceRevision}>
        <a class="ui-button" data-size="small" data-kind="primary" href="/next/programs">{t.reviewTools}</a>
      </ToolCheck>
    </div>
  </section>
  <form onsubmit={save}>
    <StorageFolders
      {settings}
      {changed}
      disabled={saving || dirty || removingCopies}
      onPending={(pending: boolean) => {
        movePending = pending;
      }}
    >
      {#snippet workingCopies()}
        {#if settings.workingCopyLabels && settings.values.working_copies !== undefined}
          {@const labels = settings.workingCopyLabels}
          <details
            class="utility-disclosure"
            oninvalidcapture={(event) => {
              event.currentTarget.open = true;
            }}
          >
            <summary id="storage-title">{labels.policy}</summary>
            {@render workingCopySettings(labels)}
          </details>
        {/if}
      {/snippet}
    </StorageFolders>
    <section class="utility-section" aria-labelledby="jobs-title">
      <h2 id="jobs-title">{t.jobs}</h2>
      <div class="settings-rows">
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
        {#if savedAtomic !== undefined}
          <label class="utility-field" for="desktop-atomic">
            <span>{labels.atomic}<small>{labels.atomicHelp}</small></span>
            <input
              class="ui-switch"
              id="desktop-atomic"
              type="checkbox"
              bind:checked={atomic}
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
      </div>
    </section>
    {#snippet workingCopySettings(labels: NonNullable<DesktopSettings["workingCopyLabels"]>)}
      <fieldset
        class="utility-advanced"
        disabled={saving || movePending || removingCopies}
        aria-labelledby="storage-title"
      >
        <label class="utility-field" for="storage-policy">
          <span>
            <span id="storage-policy-label" class="visually-hidden">{labels.policy}</span><small
              id="storage-policy-help"
            >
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
    {/snippet}
    <div class="utility-actions settings-save">
      <button class="primary" type="submit" disabled={saving || movePending || removingCopies || !dirty}>
        {t.save}
      </button>
      {#if saved && !dirty}<span role="status">{t.saved}{restartAfterSave ? ` ${t.restartSettings}` : ""}</span>{/if}
      {#if error}<span role="alert">{error}</span>{/if}
    </div>

    <style>
      .utility-field input.storage-number {
        width: 11ch;
      }
    </style>
  </form>

  <section class="utility-section" aria-labelledby="display-title">
    <h2 id="display-title">{t.display}</h2>
    <div class="settings-rows">
      <ThemeControl {theme} change={changeTheme} />
      <LanguageControl />
      <LinkNamesControl enabled={linkNames} change={changeLinkNames} />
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
      {#if uiError}<p role="alert">{uiError}</p>{/if}
    </div>
  </section>
  <UseTypeControl {settings} {changed} />
  <Network network={settings.network} changed={(network: DesktopSettings["network"]) => changed({ network })} />
  {#if !settings.remote}
    <RemoteAccess />
  {/if}
  <section class="utility-section" aria-labelledby="diagnostics-title">
    <h2 id="diagnostics-title">{t.diagnostics}</h2>
    <div class="settings-rows">
      <div class="utility-actions">
        {#if !settings.remote}
          <a class="ui-button" data-size="small" href="/next/report-issue">{text.reportIssue}</a>
        {/if}
        <a class="ui-button" data-size="small" href="/next/setup">{t.setupLink}</a>
      </div>
    </div>
  </section>
  <section class="utility-section" aria-labelledby="settings-about">
    <h2 id="settings-about">{t.about}</h2>
    <div class="settings-rows">
      <AboutContent {settings} {update} {checkUpdate} inline />
    </div>
  </section>
</div>
